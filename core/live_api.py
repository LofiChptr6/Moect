"""Opt-in loopback HTTP/SSE API. No additional dependencies or remote listener."""
import hmac
import json
import math
import os
import secrets
import shutil
import threading
import time
import uuid
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from urllib.parse import parse_qs, urlsplit

from .live_source import SnapshotChanged, SnapshotSource
from .paths import atomic_write_bytes


class CursorExpired(ValueError):
    pass


class EventBuffer:
    def __init__(self, capacity=2000, byte_limit=16 * 1024 * 1024):
        self.condition = threading.Condition()
        self.capacity = capacity
        self.byte_limit = byte_limit
        self.events = deque()
        self.size = 0
        self.sequence = 0
        self.epoch = uuid.uuid4().hex
        self.account = None

    def cursor(self):
        return f'{self.epoch}:{self.sequence}'

    def reset(self, account):
        with self.condition:
            self.epoch = uuid.uuid4().hex
            self.sequence = 0
            self.account = account
            self.events.clear()
            self.size = 0
            self.condition.notify_all()

    def append(self, message):
        with self.condition:
            self.sequence += 1
            payload = json.dumps(message, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
            self.events.append((self.sequence, payload))
            self.size += len(payload)
            while len(self.events) > self.capacity or (self.size > self.byte_limit and len(self.events) > 1):
                self.size -= len(self.events.popleft()[1])
            self.condition.notify_all()

    def read(self, cursor):
        with self.condition:
            try:
                epoch, number = cursor.split(':')
                number = int(number)
            except (ValueError, AttributeError):
                raise CursorExpired('Invalid event cursor') from None
            oldest = self.events[0][0] - 1 if self.events else self.sequence
            if epoch != self.epoch or number < oldest or number > self.sequence:
                raise CursorExpired('Event cursor expired; fetch history and reconnect')
            return [(f'{self.epoch}:{seq}', data) for seq, data in self.events if seq > number]


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    allow_reuse_address = False

    def __init__(self, address, api):
        self.api = api
        self.slots = threading.BoundedSemaphore(24)
        super().__init__(address, Handler)

    def server_bind(self):
        # The listener always uses IPv4 loopback. HTTPServer's reverse DNS
        # lookup can stall startup for tens of seconds on an offline Mac.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()

    def handle_error(self, request, address):
        # Request exceptions must not log URLs, tokens, or chat content.
        pass


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def log_message(self, *_):
        pass

    def reply(self, status, value):
        body = json.dumps(value, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Connection', 'close')
        self.end_headers()
        self.close_connection = True
        self.wfile.write(body)

    def authorized(self):
        port = self.server.server_port
        if self.headers.get('Host') not in (f'127.0.0.1:{port}', f'localhost:{port}'):
            self.reply(403, {'error': 'Invalid host'})
            return False
        if self.headers.get('Origin') is not None:
            self.reply(403, {'error': 'Browser-origin requests are disabled'})
            return False
        supplied = self.headers.get('Authorization', '').encode('utf-8')
        expected = ('Bearer ' + self.server.api.token).encode('utf-8')
        if not hmac.compare_digest(supplied, expected):
            self.reply(401, {'error': 'Bearer token required'})
            return False
        return True

    def do_GET(self):
        if not self.authorized():
            return
        api = self.server.api
        try:
            parsed = urlsplit(self.path)
            params = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=12)
            if any(len(values) != 1 for values in params.values()):
                raise ValueError('Repeated parameter')
            params = {key: values[0] for key, values in params.items()}
            if parsed.path == '/v1/status':
                self.reply(200, api.status())
            elif parsed.path == '/v1/sessions':
                self.reply(200, api.source.sessions())
            elif parsed.path == '/v1/messages':
                if set(params) - {'session', 'before', 'limit', 'query', 'start', 'end'}:
                    raise ValueError('Unknown parameter')
                before = json.loads(params['before']) if 'before' in params else None
                if before is not None:
                    if not isinstance(before, dict) or set(before) != {'snapshot', 'position'}:
                        raise ValueError('Invalid pagination cursor')
                    position = before['position']
                    if (not isinstance(before['snapshot'], str) or len(before['snapshot']) != 64
                            or not isinstance(position, list) or len(position) != 3
                            or any(type(n) is not int or n < 0 for n in position)):
                        raise ValueError('Invalid pagination cursor')
                limit = int(params.get('limit', 60))
                if not 1 <= limit <= 200:
                    raise ValueError('Limit must be 1..200')
                start = int(params['start']) if 'start' in params else None
                end = int(params['end']) if 'end' in params else None
                if start is not None and end is not None and start > end:
                    raise ValueError('Invalid time range')
                result = api.source.messages(params.get('session', ''), before=before,
                                             limit=limit, query=params.get('query', '')[:200],
                                             start=start, end=end)
                self.reply(200, result)
            elif parsed.path == '/v1/events' and api.supports_live:
                if params:
                    raise ValueError('Use Last-Event-ID to resume the stream')
                self.stream()
            else:
                self.reply(404, {'error': 'Unknown endpoint'})
        except CursorExpired:
            self.reply(409, {'error': 'Event cursor expired; fetch history and reconnect'})
        except SnapshotChanged:
            self.reply(409, {'error': 'Snapshot changed; restart pagination'})
        except (ValueError, TypeError, OverflowError):
            self.reply(400, {'error': 'Invalid request or unavailable conversation'})
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        except Exception:
            self.reply(503, {'error': 'Snapshot temporarily unavailable'})

    def do_POST(self):
        if not self.authorized():
            return
        if self.path != '/v1/refresh' or not self.server.api.supports_live:
            self.reply(404, {'error': 'Unknown endpoint'})
            return
        if self.headers.get('Transfer-Encoding') or self.headers.get('Content-Length', '0') != '0':
            self.reply(400, {'error': 'No request body is accepted'})
            return
        self.server.api.refresh_requested.set()
        self.reply(202, {'queued': True})

    def stream(self):
        api = self.server.api
        buffer = api.buffer
        with buffer.condition:
            cursor = self.headers.get('Last-Event-ID') or buffer.cursor()
            buffer.read(cursor)  # Validate before sending HTTP headers.
            account = buffer.account
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Connection', 'close')
        self.end_headers()
        self.close_connection = True
        ready = json.dumps({'account': account, 'cursor': cursor}).encode('utf-8')
        self.wfile.write(b'event: ready\ndata: ' + ready + b'\n\n')
        self.wfile.flush()
        while not api.stopped.is_set():
            if api.source.scope() != account:
                self.wfile.write(b'event: reset\ndata: {"reason":"account_changed"}\n\n')
                self.wfile.flush()
                return
            with buffer.condition:
                try:
                    events = buffer.read(cursor)
                    if not events:
                        buffer.condition.wait(timeout=5)
                        events = buffer.read(cursor)
                except CursorExpired:
                    self.wfile.write(b'event: reset\ndata: {"reason":"cursor_expired"}\n\n')
                    self.wfile.flush()
                    return
            # Recheck after waiting so logout cannot release buffered old-account data.
            if api.source.scope() != account:
                continue
            if not events:
                self.wfile.write(b': heartbeat\n\n')
            for cursor, payload in events:
                self.wfile.write(b'id: ' + cursor.encode('ascii') + b'\nevent: message\ndata: ' + payload + b'\n\n')
            self.wfile.flush()


class LiveAPI:
    supports_live = True

    def __init__(self, service, port=8766, refresh_seconds=60):
        if type(port) is not int or not 0 <= port <= 65535:
            raise ValueError('Invalid API port')
        if not math.isfinite(refresh_seconds) or (refresh_seconds != 0 and refresh_seconds < 10):
            raise ValueError('Refresh interval must be zero or at least 10 seconds')
        self.service = service
        self.source = SnapshotSource(service)
        self.buffer = EventBuffer()
        self.token = secrets.token_urlsafe(32)
        self.refresh_seconds = refresh_seconds
        self.stopped = threading.Event()
        self.refresh_requested = threading.Event()
        self.descriptor = service.root / 'live-api.json'
        self.server = LocalServer(('127.0.0.1', port), self)
        self.url = f'http://127.0.0.1:{self.server.server_port}'
        self.last_scan = None
        self.error = None
        self.pending_job = None
        self.pending_signature = None
        self.last_signature = None
        self.last_refresh = None
        self.owned_snapshots = set()
        self.started = False
        self.closed = False

    def start(self):
        # Establish a baseline before serving streams, so startup never floods history.
        try:
            try:
                self.scan()
            except Exception:
                self.error = 'snapshot_unavailable'
            atomic_write_bytes(self.descriptor, json.dumps(
                {'url': self.url, 'token': self.token, 'pid': os.getpid()}).encode('utf-8'))
            self.http_thread = threading.Thread(target=self.server.serve_forever, daemon=True,
                                                name='live-api-http')
            self.worker = threading.Thread(target=self.run, daemon=True, name='live-api-snapshots')
            self.started = True
            self.http_thread.start()
            self.worker.start()
            return self
        except BaseException:
            self.server.server_close()
            raise

    def status(self):
        account = self.source.scope()
        with self.buffer.condition:
            return {'url': self.url, 'account': account,
                    'cursor': self.buffer.cursor(), 'last_scan': self.last_scan,
                    'last_refresh': self.last_refresh,
                    'refresh_seconds': self.refresh_seconds, 'refreshing': bool(self.pending_job),
                    'error': self.error, 'mode': 'snapshot-polling'}

    def scan(self):
        self.source.scan(self.buffer.reset, self.buffer.append, self.stopped.is_set)
        self.last_scan = time.time()
        if self.error == 'snapshot_unavailable':
            self.error = None

    def collect(self):
        # Delete only snapshots created by this API instance, never user archives.
        with self.service.lock:
            if self.service._cache_readers or self.service._maintenance:
                return
            current = Path((self.service.library or {}).get('root', '.')).resolve()
            for path in tuple(self.owned_snapshots):
                if path == current:
                    continue
                if path.is_symlink():
                    continue
                try:
                    if path.exists():
                        shutil.rmtree(path)
                    self.owned_snapshots.discard(path)
                except OSError:
                    pass

    def refresh(self, force=False):
        with self.service.lock:
            lib = self.service.library
            if not lib or lib.get('demo') or not lib.get('account_dir'):
                return
            if self.pending_job or self.service._closed or self.service._maintenance:
                return
            # Back off during other jobs, or while old snapshots are still pinned.
            if len(self.owned_snapshots) >= 2 or any(
                    task['status'] in ('queued', 'running') for task in self.service.config['tasks']):
                return
            source = Path(lib['account_dir']) / 'db_storage'
            signature = []
            for path in sorted(source.rglob('*')):
                if path.is_file() and (path.suffix == '.db' or path.name.endswith('.db-wal')):
                    stat = path.stat()
                    signature.append((str(path), stat.st_size, stat.st_mtime_ns))
            signature = tuple(signature)
            if not force and signature and signature == self.last_signature:
                return
            result = self.service.reconnect()
            if result.get('job'):
                self.pending_job = result['job']
                self.pending_signature = signature
                wanted = os.path.normcase(os.path.abspath(lib['account_dir']))
                account_id = next(key for key, account in self.service.accounts.items()
                                  if os.path.normcase(os.path.abspath(account['path'])) == wanted)
                # Register only a path proven to be a managed snapshot directory.
                archives = (self.service.storage_root / 'archives').resolve()
                expected = (archives / account_id / ('snapshot_' + self.pending_job[:12])).resolve()
                if expected.is_relative_to(archives) and expected.parent.parent == archives:
                    self.owned_snapshots.add(expected)

    def run(self):
        next_refresh = time.monotonic() + self.refresh_seconds
        while not self.stopped.wait(1):
            try:
                with self.service.lock:
                    if self.service._closed:
                        return
                    task = next((t for t in self.service.config['tasks']
                                 if t['id'] == self.pending_job), None)
                if self.pending_job and (task is None or task['status'] not in ('queued', 'running')):
                    self.error = None if task and task['status'] == 'completed' else 'refresh_failed'
                    if self.error is None:
                        self.last_signature = self.pending_signature
                        self.last_refresh = time.time()
                    self.pending_job = None
                    next_refresh = time.monotonic() + self.refresh_seconds
                self.scan()
                if not self.pending_job:
                    self.collect()
                if self.refresh_requested.is_set() or (self.refresh_seconds and time.monotonic() >= next_refresh):
                    force = self.refresh_requested.is_set()
                    self.refresh_requested.clear()
                    next_refresh = time.monotonic() + max(10, self.refresh_seconds)
                    self.refresh(force=force)
            except Exception:
                # Errors are deliberately generic. No message bodies, paths, or keys.
                self.error = 'snapshot_unavailable'

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.stopped.set()
        with self.buffer.condition:
            self.buffer.condition.notify_all()
        if self.started:
            self.server.shutdown()
            self.worker.join(timeout=10)
            self.http_thread.join(timeout=5)
        self.server.server_close()
        try:
            saved = json.loads(self.descriptor.read_text(encoding='utf-8'))
            if saved.get('token') == self.token:
                self.descriptor.unlink()
        except (OSError, ValueError):
            pass
