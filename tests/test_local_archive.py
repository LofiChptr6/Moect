import hashlib
import http.client
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from urllib.parse import urlencode

from core.local_archive import ArchiveAPI, LocalArchive


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.meta = {'application': 'Moect', 'session': 'test', 'name': '山'}
        self.messages = [dict(session='test', shard=i, local_id=1, create_time=123,
                              text=text, kind='text', sender='Lin', _private='excluded')
                         for i, text in enumerate(('one', '归档 two'))]

    def test_html_chunks_json_jsonl_and_equal_timestamps(self):
        folder = self.root / 'html'
        folder.mkdir()
        chunks = [{'file': 'c000001.js', 'count': 2}]
        (folder / 'index.html').write_text(
            'const manifest=' + json.dumps(dict(self.meta, chunks=chunks)) + ';\n', encoding='utf8')
        (folder / 'c000001.js').write_text(
            'window.__wxChunk=' + json.dumps(self.messages) + ';', encoding='utf8')
        source = self.root / 'archive.json'
        source.write_text(json.dumps({'metadata': self.meta, 'messages': self.messages}))
        for path in (source, folder, folder / 'index.html'):
            with self.subTest(path=path), closing(LocalArchive(path)) as archive:
                newest = archive.source.messages('test', limit=1)
                self.assertTrue(newest['more'])
                older = archive.source.messages('test', before=newest['cursor'])
                self.assertEqual(older['messages'][0]['text'], 'one')
                self.assertNotEqual(newest['messages'][0]['id'], older['messages'][0]['id'])
                self.assertEqual(len(archive.source.messages('test', query='归档')['messages']), 1)
                self.assertEqual(archive.source.messages('test', start=124)['messages'], [])
                target = self.root / 'export.jsonl'
                archive.export('test', '山', target)
                with closing(LocalArchive(target)) as reopened:
                    rows = reopened.source.messages('test')['messages']
                    self.assertEqual([row['text'] for row in rows], ['one', '归档 two'])
                    self.assertNotIn('_private', rows[0])
                    with self.assertRaises(ValueError):
                        reopened.export('test', '山', target)

    def test_chunk_path_escape_and_arbitrary_javascript_rejected(self):
        page = self.root / 'index.html'
        for name in ('../c000001.js', 'c000001.js'):
            meta = dict(self.meta, chunks=[{'file': name, 'count': 0}])
            page.write_text('const manifest=' + json.dumps(meta) + ';\n')
            (self.root / 'c000001.js').write_text('window.__wxChunk=[];alert(1);')
            with self.assertRaises(ValueError):
                LocalArchive(page)

    def test_plain_sqlite_backup(self):
        for directory in ('session', 'message'):
            (self.root / directory).mkdir()
        with closing(sqlite3.connect(self.root / 'session/session.db')) as db, db:
            db.execute('CREATE TABLE SessionTable(username TEXT)')
            db.execute("INSERT INTO SessionTable VALUES ('test')")
        table = 'Msg_' + hashlib.md5(b'test').hexdigest()
        with closing(sqlite3.connect(self.root / 'message/message_0.db')) as db, db:
            db.execute('CREATE TABLE Name2Id(user_name TEXT)')
            db.execute(f'CREATE TABLE {table}(local_id INTEGER, create_time INTEGER, '
                       'message_content TEXT, local_type INTEGER)')
            db.execute(f"INSERT INTO {table} VALUES (1,123,'hello',1)")
        with closing(LocalArchive(self.root)) as archive:
            self.assertEqual(archive.source.sessions()['sessions'][0]['username'], 'test')
            self.assertEqual(archive.source.messages('test')['messages'][0]['text'], 'hello')

    def test_archive_loopback_only_supports_authenticated_reads(self):
        with closing(LocalArchive()) as archive, closing(ArchiveAPI(archive, self.root)) as api:
            port = api.server.server_port
            descriptor = json.loads(api.descriptor.read_text())
            def call(method, path, authorized=True):
                with closing(http.client.HTTPConnection('127.0.0.1', port, timeout=3)) as client:
                    headers = {'Authorization': 'Bearer ' + descriptor['token']} if authorized else {}
                    client.request(method, path, headers=headers)
                    response = client.getresponse()
                    return response.status, json.load(response)
            self.assertEqual(call('GET', '/v1/status', False)[0], 401)
            self.assertEqual(call('GET', '/v1/status')[1]['mode'], 'local-archive')
            self.assertEqual(call('GET', '/v1/events')[0], 404)
            self.assertEqual(call('POST', '/v1/refresh')[0], 404)
            path = '/v1/messages?' + urlencode({'session': 'demo_lin', 'limit': 2})
            self.assertEqual(len(call('GET', path)[1]['messages']), 2)
        self.assertFalse(api.descriptor.exists())


class BridgeTest(unittest.IsolatedAsyncioTestCase):
    async def test_stdio_archive(self):
        try:
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client
        except ImportError:
            self.skipTest('Optional MCP SDK is not installed')
        with tempfile.TemporaryDirectory() as root, closing(LocalArchive()) as archive:
            with closing(ArchiveAPI(archive, root)) as api:
                script = Path(__file__).resolve().parents[1] / 'scripts/moect_mcp.py'
                params = StdioServerParameters(command=sys.executable,
                    args=[str(script), '--connection', str(api.descriptor)])
                async with stdio_client(params) as (reader, writer):
                    async with ClientSession(reader, writer) as client:
                        await client.initialize()
                        tools = {t.name for t in (await client.list_tools()).tools}
                        self.assertEqual(tools, {'moect_status', 'moect_sessions', 'moect_messages'})
                        for name, args, key, expected in [
                            ('moect_status', {}, 'mode', 'local-archive'),
                            ('moect_sessions', {}, 'sessions', 7),
                            ('moect_messages', {'session': 'demo_lin', 'limit': 3}, 'messages', 3)
                        ]:
                            result = await client.call_tool(name, args)
                            self.assertFalse(result.isError)
                            payload = result.structuredContent or json.loads(result.content[0].text)
                            value = payload[key]
                            self.assertEqual(len(value) if isinstance(value, list) else value, expected)
