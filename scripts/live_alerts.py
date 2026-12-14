"""Show Windows notifications for incoming messages detected by Moect."""
import argparse
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import sys
from threading import Event, Thread
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Listener:
    def __init__(self, settings, stopped, notify, status):
        self.settings = settings
        self.stopped = stopped
        self.notify = notify
        self.status = status
        self.cursor = None
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def connection(self):
        config = json.loads(self.settings.connection.read_text(encoding='utf-8-sig'))
        url = urlsplit(config['url'])
        token = config['token']
        if (url.scheme != 'http' or url.hostname != '127.0.0.1' or not url.port
                or url.username or url.password or url.path or url.query or url.fragment
                or not isinstance(token, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', token)):
            raise ValueError('Invalid Moect connection file')
        return url.geturl(), {'Authorization': 'Bearer ' + token}

    def stream(self):
        url, headers = self.connection()
        official = set()
        if self.settings.official_only:
            with self.opener.open(Request(url + '/v1/sessions', headers=headers), timeout=10) as response:
                official = {row['username'] for row in json.load(response)['sessions']
                            if row.get('category') == 'official'}
        if self.cursor:
            headers['Last-Event-ID'] = self.cursor
        with self.opener.open(Request(url + '/v1/events', headers=headers), timeout=20) as stream:
            event = {}
            for line in stream:
                if self.stopped.is_set():
                    return
                line = line.rstrip(b'\r\n')
                if line:
                    field, separator, value = line.partition(b':')
                    if separator and field in (b'id', b'event', b'data'):
                        event[field] = value.removeprefix(b' ')
                    continue
                if not event:
                    continue
                kind = event.get(b'event')
                payload = json.loads(event.get(b'data', b'{}'))
                if kind == b'reset':
                    self.cursor = None
                    self.status('Moect Alerts — stream reset; resuming with new events')
                    return
                if kind == b'ready':
                    self.cursor = payload['cursor']
                    self.status('Moect Alerts — watching for incoming messages')
                if kind == b'message':
                    self.cursor = event[b'id'].decode('ascii')
                    if incoming(payload, self.settings.session, self.settings.official_only, official):
                        self.notify()
                event.clear()

    def run(self):
        while not self.stopped.is_set():
            try:
                self.stream()
            except HTTPError as exc:
                if exc.code == 409:
                    self.cursor = None
                    self.status('Moect Alerts — replay expired; resuming with new events')
                elif exc.code == 404:
                    self.status('Moect Alerts — a Windows Live API is required')
                else:
                    self.status('Moect Alerts — waiting for the local Moect API')
            except (OSError, HTTPException, ValueError, KeyError, TypeError):
                self.status('Moect Alerts — waiting for the local Moect API')
            self.stopped.wait(3)


def incoming(message, sessions, official_only, official):
    """Skip sent messages and system entries, then apply conversation filters."""
    session = message.get('session', '')
    sender = message.get('sender_wxid', '')
    return (message.get('is_sender') is False and bool(sender or session in official)
            and message.get('kind') not in ('system', 'recall')
            and (not sessions or session in sessions)
            and (not official_only or session in official
                 or session.startswith('gh_') or sender.startswith('gh_')))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--connection', type=Path,
                        default=Path(os.environ.get('LOCALAPPDATA', Path.home())) / 'Moect/live-api.json')
    parser.add_argument('--session', action='append', default=[], metavar='ID',
                        help='Only notify for this conversation ID. Repeat to add more.')
    parser.add_argument('--official-only', action='store_true',
                        help='Only notify for Official Accounts.')
    parser.add_argument('--test', action='store_true', help='Show a fictional notification and exit.')
    settings = parser.parse_args()
    if sys.platform != 'win32':
        parser.error('Windows is required for desktop notifications.')

    from PySide6.QtCore import QLockFile, QObject, QTimer, Signal, Slot
    from PySide6.QtWidgets import QApplication, QMenu, QStyle, QSystemTrayIcon

    app = QApplication([sys.argv[0]])
    app.setQuitOnLastWindowClosed(False)
    if not QSystemTrayIcon.isSystemTrayAvailable() or not QSystemTrayIcon.supportsMessages():
        parser.exit(1, 'Windows system tray notifications are unavailable.\n')
    lock = None
    if not settings.test:
        lock_path = settings.connection.resolve().with_name('live-alerts.lock')
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock = QLockFile(str(lock_path))
        lock.setStaleLockTime(0)
        if not lock.tryLock(0):
            if lock.error() == QLockFile.LockError.LockFailedError:
                return 0
            parser.exit(1, 'Unable to create the Moect Alerts lock file.\n')

    stopped = Event()
    app.aboutToQuit.connect(stopped.set)
    tray = QSystemTrayIcon(app.style().standardIcon(QStyle.StandardPixmap.SP_MessageBoxInformation))
    tray.setToolTip('Moect Alerts — connecting to the local Moect API')
    menu = QMenu()
    tray.setContextMenu(menu)
    tray.show()

    class Alerts(QObject):
        received = Signal()
        status = Signal(str)

        def __init__(self):
            super().__init__()
            self.count = 0
            self.timer = QTimer(self)
            self.timer.setSingleShot(True)
            self.timer.setInterval(1200)
            self.timer.timeout.connect(self.deliver)
            self.received.connect(self.collect)
            self.status.connect(self.set_status)

        @Slot()
        def collect(self):
            self.count += 1
            if not self.timer.isActive():
                self.timer.start()

        @Slot(str)
        def set_status(self, text):
            tray.setToolTip(text)

        def deliver(self):
            if self.count == 1:
                text = 'New WeChat message received.'
            else:
                text = f'{self.count} new WeChat messages received.'
            self.count = 0
            tray.showMessage('Moect', text)

    alerts = Alerts()
    menu.addAction('Show Test Notification', alerts.collect)
    menu.addAction('Quit Moect Alerts', app.quit)
    if settings.test:
        QTimer.singleShot(300, alerts.collect)
        QTimer.singleShot(5000, app.quit)
    else:
        listener = Listener(settings, stopped, alerts.received.emit, alerts.status.emit)
        Thread(target=listener.run, daemon=True, name='moect-notifications').start()
    return app.exec()


if __name__ == '__main__':
    sys.exit(main())
