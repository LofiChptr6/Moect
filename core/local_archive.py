"""Local archive browsing and optional read-only loopback access for macOS."""
import json
import os
import re
import secrets
import sqlite3
import tempfile
import threading
from contextlib import closing, contextmanager
from pathlib import Path

from .data import Archive, validate_root
from .demo import DemoArchive
from .live_api import LocalServer
from .live_source import MESSAGE_FIELDS, SnapshotSource


def _manifest(path):
    with path.open(encoding='utf-8-sig') as stream:
        for line in stream:
            if line.strip().startswith('const manifest='):
                return json.loads(line.strip().removeprefix('const manifest=').removesuffix(';'))
    raise ValueError('Choose the individual conversation or its containing export folder.')


def _chunks(parent, metadata):
    # Only consume the JSON array from known local chunk files. Never execute JS.
    for index, chunk in enumerate(metadata['chunks'], 1):
        name = f'c{index:06d}.js'
        path = parent / name
        if chunk['file'] != name or path.is_symlink() or path.resolve().parent != parent:
            raise ValueError('Invalid HTML archive chunk path.')
        script = path.read_text(encoding='utf-8-sig').strip()
        if not script.startswith('window.__wxChunk=') or not script.endswith(';'):
            raise ValueError('Invalid HTML archive chunk.')
        records = json.loads(script[len('window.__wxChunk='):-1])
        if not isinstance(records, list) or len(records) != chunk['count']:
            raise ValueError('Incomplete HTML archive chunk.')
        yield from records


@contextmanager
def _records(path):
    if path.suffix.lower() == '.html':
        metadata = _manifest(path)
        yield metadata, _chunks(path.parent, metadata)
    else:
        with path.open(encoding='utf-8-sig') as stream:
            if path.suffix.lower() == '.jsonl':
                header = json.loads(stream.readline())
                yield header['metadata'], (json.loads(line) for line in stream if line.strip())
            elif path.suffix.lower() == '.json':
                document = json.load(stream)
                yield document['metadata'], document['messages']
            else:
                raise ValueError('Choose a Moect JSON, JSONL or HTML export.')


def _exports(path):
    if path.is_file():
        return [path]
    if (path / 'c000001.js').is_file() and (path / 'index.html').is_file():
        return [path / 'index.html']
    files = []
    for item in sorted(path.iterdir()):
        if item.is_symlink() or item.name.startswith('.'):
            continue
        if item.is_dir() and (item / 'index.html').is_file() and (item / 'c000001.js').is_file():
            files.append(item / 'index.html')
        elif item.is_file() and re.search(r'_[0-9a-f]{8}\.jsonl?$', item.name):
            files.append(item)
    if not files:
        raise ValueError('Choose a Moect export file, an export folder, or a readable SQLite backup.')
    return files


class ExportIndex:
    """Index portable records once. Retain only the public message fields."""
    def __init__(self, path):
        self.connection = sqlite3.connect(':memory:', check_same_thread=False)
        self.shard_names = []
        self.rows = {}
        self.inputs = set()
        try:
            self.connection.execute('CREATE TABLE messages(session TEXT, stamp INTEGER, idx INTEGER, '
                                    'search TEXT, record TEXT, PRIMARY KEY(session, stamp, idx)) WITHOUT ROWID')
            for item in _exports(path):
                if item.is_symlink():
                    raise ValueError('Choose an export stored inside the selected folder.')
                self.inputs.add(item)
                with _records(item) as (meta, records):
                    self._index(meta, records)
            self.connection.commit()
        except BaseException:
            self.close()
            raise

    def _index(self, meta, records):
        session = meta['session']
        if meta.get('application') != 'Moect' or not isinstance(session, str) or not session:
            raise ValueError('Expected a Moect conversation export.')
        if session in self.rows:
            raise ValueError('Multiple copies of a conversation found. Open a single export.')
        if not isinstance(meta.get('name'), str):
            raise ValueError('Missing conversation title.')
        summary = dict(username=session, display=meta['name'], last_time=0, summary='',
                       is_group=session.endswith('@chatroom'))
        self.rows[session] = summary
        for index, row in enumerate(records, 1):
            if row.get('session', session) != session:
                raise ValueError('Mixed conversation IDs in export.')
            msg = {k: row[k] for k in MESSAGE_FIELDS if k in row}
            stamp = msg['create_time']
            if type(stamp) is not int or stamp < 0 or type(msg.get('local_id')) is not int:
                raise ValueError('Invalid message ID or time.')
            shard = str(row.get('shard', 0))
            if shard not in self.shard_names:
                self.shard_names.append(shard)
            msg.update(session=session, shard=self.shard_names.index(shard))
            text = msg.get('text', '')
            search = (msg.get('sender', '') + ' ' + text).casefold()
            if stamp >= summary['last_time']:
                summary.update(last_time=stamp, summary=text[:120])
            self.connection.execute('INSERT INTO messages VALUES (?,?,?,?,?)',
                                    (session, stamp, index, search, json.dumps(msg, ensure_ascii=False)))

    def sessions(self):
        return sorted(self.rows.values(), key=lambda row: row['last_time'], reverse=True)

    def has_session(self, session):
        return session in self.rows

    def page(self, session, options, *, before, limit):
        sql = 'SELECT stamp, idx, record FROM messages WHERE session=?'
        args = [session]
        for name, op in [('start', '>='), ('end', '<=')]:
            if options.get(name) is not None:
                sql += ' AND stamp ' + op + ' ?'
                args.append(options[name])
        if before is not None:
            sql += ' AND (stamp, idx) < (?, ?)'
            args.extend([before[0], before[2]])
        if options.get('query'):
            sql += ' AND instr(search, ?) > 0'
            args.append(options['query'].casefold())
        sql += ' ORDER BY stamp DESC, idx DESC LIMIT ?'
        page = self.connection.execute(sql, [*args, limit + 1]).fetchall()
        rows = page[:limit]
        return {'messages': [json.loads(row[2]) for row in reversed(rows)], 'more': len(page) > limit,
                'cursor': [rows[-1][0], 0, rows[-1][1]] if rows else None}

    def close(self):
        self.connection.close()


class LocalArchive:
    """One user-selected input. All API reads use the same scope as the viewer."""
    def __init__(self, path=None):
        self.lock = threading.RLock()
        self.index = None
        self.closed = False
        self.path = Path(path).resolve() if path is not None else None
        if path is None:
            self.library = {'demo': True}
        elif self.path.is_dir() and ((self.path / 'session/session.db').is_file()
                                     or (self.path / 'session.db').is_file()):
            if any(file.is_symlink() for file in self.path.rglob('*.db')):
                raise ValueError('Select a backup with regular database files.')
            self.library = {'root': validate_root(self.path)}
        else:
            self.library = {'root': str(self.path)}
            self.index = ExportIndex(self.path)
        self.source = SnapshotSource(self)

    @contextmanager
    def read_archive(self, library):
        with self.lock:
            if self.closed:
                raise ValueError('Archive closed.')
            if self.index is not None:
                yield self.index
            elif library.get('demo'):
                yield DemoArchive()
            else:
                with closing(Archive(library)) as archive:
                    yield archive

    def export(self, session, title, target):
        """Write a portable, chronological JSONL conversation from the open reader."""
        target = Path(target).resolve()
        if self.path and (target == self.path or (self.index and target in self.index.inputs)
                          or (self.path.is_dir() and target.is_relative_to(self.path))):
            raise ValueError('Choose a destination outside the source archive.')
        if target.suffix.lower() != '.jsonl':
            raise ValueError('Use a .jsonl file name.')
        metadata = {'application': 'Moect', 'session': session, 'name': title}
        with self.read_archive(self.library) as archive:
            if not archive.has_session(session):
                raise ValueError('Choose a conversation.')
            if self.index:
                cursor = self.index.connection.execute(
                    'SELECT record FROM messages WHERE session=? ORDER BY stamp, idx', (session,))
                records = (json.loads(row[0]) for row in cursor)
            else:
                records = archive.messages(session)
            temporary = tempfile.NamedTemporaryFile(dir=target.parent, mode='w', encoding='utf-8', delete=False)
            try:
                with temporary as output:
                    output.write(json.dumps({'metadata': metadata}, ensure_ascii=False) + '\n')
                    for row in records:
                        record = {key: row[key] for key in (*MESSAGE_FIELDS, 'shard') if key in row}
                        output.write(json.dumps(record, ensure_ascii=False) + '\n')
                os.replace(temporary.name, target)
            finally:
                Path(temporary.name).unlink(missing_ok=True)

    def close(self):
        with self.lock:
            if not self.closed and self.index:
                self.index.close()
            self.closed = True


class ArchiveAPI:
    """Expose only the three read endpoints for a single open archive."""
    supports_live = False

    def __init__(self, archive, directory=None):
        self.source = archive.source
        directory = Path(directory) if directory else Path.home() / '.config/moect'
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.descriptor = directory / 'live-api.json'
        self.token = secrets.token_urlsafe(32)
        self.server = LocalServer(('127.0.0.1', 0), self)
        self.url = f'http://127.0.0.1:{self.server.server_port}'
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.1,), daemon=True)
        self.thread.start()
        try:
            with tempfile.NamedTemporaryFile(dir=directory, mode='w', delete=False) as file:
                json.dump({'url': self.url, 'token': self.token, 'pid': os.getpid()}, file)
            os.replace(file.name, self.descriptor)
        except BaseException:
            self.close()
            raise

    def status(self):
        return {'mode': 'local-archive', 'account': self.source.scope(), 'url': self.url,
                'refresh_seconds': 0, 'error': None}

    def close(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()
        try:
            saved = json.loads(self.descriptor.read_text(encoding='utf-8'))
            if saved.get('token') == self.token:
                self.descriptor.unlink()
        except (OSError, ValueError, AttributeError):
            pass
