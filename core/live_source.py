"""Incremental, read-only access to successive Moect snapshots."""
import hashlib
from contextlib import closing
from pathlib import Path

from .data import Archive, message_projection
from .library import export_selection_key


MESSAGE_FIELDS = ('local_id', 'server_id', 'type', 'type_name', 'create_time',
                  'time_str', 'sender_wxid', 'sender', 'is_sender', 'text',
                  'kind', 'session')
SESSION_FIELDS = ('username', 'display', 'summary', 'is_group', 'category',
                  'last_time', 'sort_time', 'unread')


class SnapshotChanged(ValueError):
    pass


def public_message(message, account, shard):
    result = {key: message[key] for key in MESSAGE_FIELDS if key in message}
    # A shard's position can change when WeChat creates another database.
    identity = f'{account}\0{message["session"]}\0{shard}\0{message["local_id"]}'
    result['id'] = hashlib.sha256(identity.encode('utf-8')).hexdigest()
    return result


def shard_names(archive):
    if not isinstance(archive, Archive):
        return getattr(archive, 'shard_names', ['demo'])
    root = Path(archive.data.root).resolve()
    return [Path(con.execute('PRAGMA database_list').fetchone()[2]).resolve()
            .relative_to(root).as_posix() for con in archive.data.msg_dbs]


class SnapshotSource:
    def __init__(self, service):
        self.service = service
        self.account = None
        self.initialized = False
        self.positions = {}
        self.revision = None

    def scope(self):
        with self.service.lock:
            return export_selection_key(self.service.library)

    def sessions(self):
        with self.service.lock:
            library = self.service.library
            account = export_selection_key(library)
        if library is None:
            raise ValueError('No connected account')
        with self.service.read_archive(library) as archive:
            return {'sessions': [{key: row[key] for key in SESSION_FIELDS if key in row}
                                 for row in archive.sessions()], 'account': account}

    def messages(self, session, *, before=None, limit=60, query='', start=None, end=None):
        with self.service.lock:
            library = self.service.library
            account = export_selection_key(library)
        if library is None:
            raise ValueError('No connected account')
        with self.service.read_archive(library) as archive:
            if not archive.has_session(session):
                raise ValueError('Unknown conversation')
            names = shard_names(archive)
            revision = hashlib.sha256(snapshot_identity(library, names).encode('utf-8')).hexdigest()
            if before is not None and before['snapshot'] != revision:
                raise SnapshotChanged('Snapshot changed; restart pagination')
            page = archive.page(session, {'query': query, 'start': start, 'end': end},
                                before=before['position'] if before is not None else None, limit=limit)
            page['messages'] = [public_message(msg, account, names[msg['shard']])
                                for msg in page['messages']]
            page['account'] = account
            page['snapshot'] = revision
            if page['cursor'] is not None:
                page['cursor'] = {'snapshot': revision, 'position': page['cursor']}
            return page

    def scan(self, reset, emit, stopped=lambda: False):
        """Baseline once, then deliver new local IDs, including backdated rows.

        Checkpoints advance only after delivery to the bounded event buffer.
        Existing rows edited in place are not message-created events.
        """
        with self.service.lock:
            library = self.service.library
            account = export_selection_key(library)
        baseline = not self.initialized or account != self.account
        revision = (library or {}).get('root')
        if not baseline and library and library.get('account_dir') and revision == self.revision:
            return
        if baseline:
            self.positions = {}
            self.account = account
            self.initialized = False
            reset(account)
        if not library:
            self.initialized = True
            return
        if not library.get('demo') and not Path(library.get('root') or '').is_dir():
            raise ValueError('Snapshot is unavailable')
        with self.service.read_archive(library) as archive:
            sessions = archive.sessions()
            names = shard_names(archive)
            for session in sessions:
                username = session['username']
                if stopped():
                    return
                if not isinstance(archive, Archive):
                    # Demo records are static. They are available through REST.
                    continue
                table = archive.data.msg_table_for(username)
                for index, con in enumerate(archive.data.msg_dbs):
                    if table not in archive.data.tables_of(con):
                        continue
                    columns, projection = message_projection(con, table)
                    if not {'local_id', 'create_time', 'message_content'} <= columns:
                        raise ValueError('Unsupported message schema')
                    key = (username, names[index])
                    maximum = con.execute(f'SELECT MAX(local_id) FROM "{table}"').fetchone()[0] or 0
                    if baseline:
                        self.positions[key] = maximum
                        continue
                    previous = self.positions.get(key, 0)
                    if maximum < previous:
                        # A replaced/restored database invalidates incremental IDs.
                        self.initialized = False
                        raise ValueError('Snapshot was replaced; a new baseline is required')
                    if maximum == previous:
                        continue
                    senders = archive.data._name2id(con)
                    with closing(con.execute(
                            f'SELECT {projection} FROM "{table}" WHERE local_id > ? '
                            'AND local_id <= ? ORDER BY local_id', (previous, maximum))) as rows:
                        for row in rows:
                            if stopped():
                                return
                            with self.service.lock:
                                if export_selection_key(self.service.library) != account:
                                    return
                                message = archive.data._build_msg(row, senders, username, index)
                                emit(public_message(message, account, names[index]))
                                self.positions[key] = row['local_id']
        self.initialized = True
        self.revision = revision


def snapshot_identity(library, names):
    # Include shard membership so positional pagination never silently skips rows
    # after an imported archive gains a new shard at the same filesystem path.
    return '\0'.join([str((library or {}).get('root', 'demo')), *names])
