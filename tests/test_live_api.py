import http.client
import json
import shutil
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from urllib.parse import urlencode
from unittest.mock import patch

from core.live_api import CursorExpired, EventBuffer, LiveAPI
from core.live_source import SnapshotSource
from core.service import Service
from tests.test_core import fixture, SESSION


class BufferTests(unittest.TestCase):
    def test_replay_eviction_and_reset(self):
        buffer = EventBuffer(capacity=2)
        initial = buffer.cursor()
        buffer.append({'text': 'first'})
        first = buffer.cursor()
        buffer.append({'text': 'second'})
        self.assertEqual(len(buffer.read(initial)), 2)
        buffer.append({'text': 'third'})
        with self.assertRaises(CursorExpired):
            buffer.read(initial)
        self.assertEqual([json.loads(data)['text'] for _, data in buffer.read(first)], ['second', 'third'])
        buffer.reset('another-account')
        with self.assertRaises(CursorExpired):
            buffer.read(first)
        self.assertEqual(list(buffer.events), [])

    def test_byte_budget_and_invalid_cursors(self):
        buffer = EventBuffer(byte_limit=30)
        for _ in range(5):
            buffer.append({'text': 'x' * 20})
        self.assertEqual(len(buffer.events), 1)
        for cursor in ('bad', 'a:b:c', f'{buffer.epoch}:999'):
            with self.assertRaises(CursorExpired):
                buffer.read(cursor)


class LiveAPITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.lib = fixture(self.root / 'db', count=8)
        self.service = Service(Path(__file__).resolve().parents[1] / 'ui', self.root / 'state')
        self.service.library = self.lib
        self.service.config['library'] = self.lib
        self.api = LiveAPI(self.service, port=0, refresh_seconds=0).start()
        self.connections = []

    def tearDown(self):
        for connection in self.connections:
            connection.close()
        self.api.close()
        self.service.shutdown()
        self.service.pool.shutdown(wait=True)
        self.temp.cleanup()

    def connection(self):
        connection = http.client.HTTPConnection('127.0.0.1', self.api.server.server_port, timeout=8)
        self.connections.append(connection)
        return connection

    def request(self, path, *, method='GET', headers=None, authorized=True, body=None):
        connection = self.connection()
        request_headers = {'Authorization': 'Bearer ' + self.api.token} if authorized else {}
        request_headers.update(headers or {})
        connection.request(method, path, body=body, headers=request_headers)
        response = connection.getresponse()
        return response.status, json.loads(response.read())

    def insert(self, number, timestamp=1700000000, shard=0, session=SESSION):
        from hashlib import md5
        table = 'Msg_' + md5(session.encode()).hexdigest()
        with closing(sqlite3.connect(Path(self.lib['root']) / 'message' / f'message_{shard}.db')) as con, con:
            con.execute(f'INSERT INTO "{table}" VALUES (?,?,?,?,?,?,?,?,?)',
                        (number, str(number), 1, number, 2, timestamp, 'new synthetic message', None, None))

    def test_auth_host_and_origin_checks(self):
        self.assertEqual(self.request('/v1/status', authorized=False)[0], 401)
        self.assertEqual(self.request('/v1/status', headers={'Authorization': 'Bearer wrong'})[0], 401)
        self.assertEqual(self.request('/v1/status', headers={'Host': 'example.com'})[0], 403)
        self.assertEqual(self.request('/v1/status', headers={'Origin': 'https://example.com'})[0], 403)
        status, data = self.request('/v1/status')
        self.assertEqual(status, 200)
        self.assertEqual(data['mode'], 'snapshot-polling')
        self.assertNotIn('token', data)
        self.assertEqual(self.request('/unknown')[0], 404)

    def test_rest_pagination_and_search_never_expose_internal_fields(self):
        status, data = self.request('/v1/sessions')
        self.assertEqual(status, 200)
        self.assertEqual(data['sessions'][0]['username'], SESSION)
        seen = []
        before = None
        while True:
            params = {'session': SESSION, 'limit': 3}
            if before is not None:
                params['before'] = json.dumps(before)
            status, data = self.request('/v1/messages?' + urlencode(params))
            self.assertEqual(status, 200)
            for msg in data['messages']:
                self.assertNotIn('_resource_source', msg)
                self.assertNotIn('content', msg)
                self.assertNotIn('avatar_url', msg)
                seen.append(msg['id'])
            if not data['more']:
                break
            before = data['cursor']
        self.assertEqual(len(seen), 8)
        self.assertEqual(len(set(seen)), 8)
        _, data = self.request('/v1/messages?' + urlencode({'session': SESSION, 'query': 'message 3'}))
        self.assertEqual(len(data['messages']), 1)
        self.assertEqual(self.request('/v1/messages?' + urlencode({'session': SESSION, 'limit': 201}))[0], 400)
        self.assertEqual(self.request('/v1/messages?' + urlencode({'session': SESSION, 'before': '[true,0,1]'}))[0], 400)

    def test_baseline_then_backdated_and_same_timestamp_messages_without_duplicates(self):
        self.assertEqual(len(self.api.buffer.events), 0)
        cursor = self.api.buffer.cursor()
        self.insert(100)
        self.insert(101)
        # Wait for the actual background worker, not a mocked scan.
        deadline = time.monotonic() + 5
        while len(self.api.buffer.read(cursor)) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        events = self.api.buffer.read(cursor)
        self.assertEqual(len(events), 2)
        self.assertEqual([json.loads(data)['local_id'] for _, data in events], [100, 101])
        self.api.scan()
        self.assertEqual(len(self.api.buffer.read(cursor)), 2)

    def test_sse_delivery_resume_and_stale_cursor(self):
        connection = self.connection()
        connection.request('GET', '/v1/events', headers={'Authorization': 'Bearer ' + self.api.token})
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(response.readline(), b'event: ready\n')
        ready = json.loads(response.readline()[6:])
        self.assertEqual(response.readline(), b'\n')
        self.insert(100)
        lines = []
        while len(lines) < 4:
            line = response.readline()
            if line.startswith(b':') or (not lines and line == b'\n'):
                continue
            lines.append(line)
        self.assertTrue(lines[0].startswith(b'id: '))
        self.assertEqual(lines[1], b'event: message\n')
        self.assertEqual(json.loads(lines[2][6:])['local_id'], 100)
        resumed = self.connection()
        resumed.request('GET', '/v1/events', headers={
            'Authorization': 'Bearer ' + self.api.token, 'Last-Event-ID': ready['cursor']})
        replay = resumed.getresponse()
        for _ in range(3):
            replay.readline()
        self.assertEqual(replay.readline(), lines[0])
        self.assertEqual(self.request('/v1/events', headers={'Last-Event-ID': 'old:1'})[0], 409)
        response.close()
        replay.close()

    def test_account_switch_clears_replay_and_does_not_emit_old_history(self):
        cursor = self.api.buffer.cursor()
        self.api.buffer.append({'text': 'old account'})
        other = fixture(self.root / 'other', count=4)
        with self.service.lock:
            self.service.library = other
        self.api.scan()
        self.assertEqual(len(self.api.buffer.events), 0)
        with self.assertRaises(CursorExpired):
            self.api.buffer.read(cursor)

    def test_new_shard_does_not_change_existing_message_ids(self):
        self.api.stopped.set()
        self.api.worker.join(5)
        _, first = self.request('/v1/messages?' + urlencode({'session': SESSION}))
        old = {m['local_id']: m['id'] for m in first['messages']}
        old_cursor = first['cursor']
        # Inserting a lexically earlier shard shifts every positional shard index.
        shutil.copy2(self.root / 'db/message/message_0.db', self.root / 'db/message/biz_message_0.db')
        _, second = self.request('/v1/messages?' + urlencode({'session': SESSION}))
        new = {m['id'] for m in second['messages']}
        self.assertTrue(set(old.values()) <= new)
        status, _ = self.request('/v1/messages?' + urlencode({
            'session': SESSION, 'before': json.dumps(old_cursor)}))
        self.assertEqual(status, 409)

    def test_server_remains_available_before_connect_and_after_missing_snapshot(self):
        self.api.stopped.set()
        self.api.worker.join(5)
        self.service.library = None
        self.api.scan()
        self.assertIsNone(self.request('/v1/status')[1]['account'])
        self.assertEqual(self.request('/v1/sessions')[0], 400)
        service = Service(self.service.assets, self.root / 'other_state')
        service.library = dict(self.lib, root=str(self.root / 'missing'))
        other = LiveAPI(service, port=0, refresh_seconds=0)
        try:
            other.start()
            self.assertTrue(other.started)
            self.assertEqual(other.error, 'snapshot_unavailable')
        finally:
            other.close()
            service.shutdown()

    def test_snapshot_rotation_preserves_checkpoints(self):
        self.api.stopped.set()
        self.api.worker.join(5)
        source = SnapshotSource(self.service)
        events = []
        source.scan(lambda _: None, events.append)
        copied = self.root / 'snapshot_next'
        shutil.copytree(self.root / 'db', copied)
        self.lib = dict(self.lib, root=str(copied), account_dir=str(self.root / 'account'))
        self.service.library = self.lib
        # Account identity is different from the imported archive, so baseline once.
        source.scan(lambda _: None, events.append)
        next_copy = self.root / 'snapshot_third'
        shutil.copytree(copied, next_copy)
        self.lib = dict(self.lib, root=str(next_copy))
        self.service.library = self.lib
        self.insert(100)
        source.scan(lambda _: None, events.append)
        source.scan(lambda _: None, events.append)
        self.assertEqual([m['local_id'] for m in events], [100])

    def test_refresh_backoff_and_owned_snapshot_cleanup(self):
        archives = self.service.storage_root / 'archives' / 'synthetic_account'
        current = archives / 'snapshot_current'
        old = archives / 'snapshot_api_old'
        untouched = archives / 'snapshot_user_owned'
        for path in (current, old, untouched):
            path.mkdir(parents=True)
            (path / 'marker').write_text('synthetic')
        self.service.library = dict(self.lib, root=str(current), account_dir=str(self.root / 'account'))
        self.api.owned_snapshots.update((current, old))
        with patch.object(self.service, 'reconnect') as reconnect:
            self.api.refresh()
            reconnect.assert_not_called()
        with self.service.cache_access():
            self.api.collect()
            self.assertTrue(old.exists())
        self.api.collect()
        self.assertFalse(old.exists())
        self.assertTrue(current.exists())
        self.assertTrue(untouched.exists())

    def test_refresh_endpoint_rejects_bodies_and_descriptor_removed_on_close(self):
        self.assertEqual(self.request('/v1/refresh', method='POST')[0], 202)
        self.assertEqual(self.request('/v1/refresh', method='POST', body='{}')[0], 400)
        self.assertTrue(self.api.descriptor.exists())
        self.api.close()
        self.assertFalse(self.api.descriptor.exists())

    def test_refresh_completion_delivers_new_rows_and_skips_unchanged_source(self):
        self.api.close()
        account = self.root / 'account'
        (account / 'db_storage').mkdir(parents=True)
        (account / 'db_storage/session.db').write_bytes(b'synthetic source signature')
        self.lib = dict(self.lib, account_dir=str(account))
        self.service.library = self.lib
        self.service.accounts = {'new_account_slot': {'path': str(account)}}
        self.api = LiveAPI(self.service, port=0, refresh_seconds=0).start()
        cursor = self.api.buffer.cursor()
        original = Path(self.lib['root'])
        job_id = 'a' * 32
        target = self.service.storage_root / 'archives/new_account_slot' / ('snapshot_' + job_id[:12])

        def reconnect():
            shutil.copytree(original, target)
            self.lib = dict(self.lib, root=str(target))
            self.insert(100)
            self.service.library = self.lib
            self.service.config['tasks'].append({'id': job_id, 'kind': 'connect', 'status': 'completed'})
            return {'job': job_id}

        with patch.object(self.service, 'reconnect', side_effect=reconnect) as connect:
            self.api.refresh()
            deadline = time.monotonic() + 5
            while self.api.pending_job and time.monotonic() < deadline:
                time.sleep(0.05)
            deadline = time.monotonic() + 5
            while not self.api.buffer.read(cursor) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual([json.loads(data)['local_id'] for _, data in self.api.buffer.read(cursor)], [100])
            self.assertIsNotNone(self.api.last_refresh)
            self.assertIn(target.resolve(), self.api.owned_snapshots)
            self.api.refresh()
            connect.assert_called_once()
            self.assertTrue(original.exists())


if __name__ == '__main__':
    unittest.main()
