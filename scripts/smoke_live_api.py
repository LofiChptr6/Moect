"""Check the packaged GUI and loopback API with fictional demo data only."""
import argparse
import ctypes
from ctypes import wintypes
import json
from pathlib import Path
import subprocess
import tempfile
import time
from urllib.request import Request, urlopen


def close_test_window(pid):
    user32 = ctypes.WinDLL('user32', use_last_error=True)
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    posted = []
    @callback_type
    def visit(hwnd, _):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user32.GetWindowTextLengthW(hwnd) > 0:
            posted.append(bool(user32.PostMessageW(hwnd, 0x10, 0, 0)))
        return True
    user32.EnumWindows(visit, 0)
    assert any(posted), 'Test GUI window was not found'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('executable', type=Path)
    parser.add_argument('--state-parent', type=Path, required=True)
    args = parser.parse_args()
    executable = args.executable.resolve()
    args.state_parent.mkdir(parents=True, exist_ok=True)
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = subprocess.SW_HIDE
    with tempfile.TemporaryDirectory(prefix='api-demo-', dir=args.state_parent,
                                     ignore_cleanup_errors=True) as temporary:
        state = Path(temporary).resolve()
        report = state / 'selfcheck.json'
        subprocess.run([str(executable), '--self-check', str(report)], startupinfo=startup,
                       check=True, timeout=60)
        checks = json.loads(report.read_text(encoding='utf-8'))
        assert checks['ok'], checks
        process = subprocess.Popen([str(executable), '--demo', '--data-dir', str(state),
                                    '--live-api', '0', '--api-refresh-seconds', '0'], startupinfo=startup)
        try:
            descriptor = state / 'live-api.json'
            deadline = time.monotonic() + 45
            while not descriptor.exists():
                assert process.poll() is None, f'GUI exited early: {process.returncode}'
                if time.monotonic() >= deadline:
                    raise TimeoutError('Packaged API did not start')
                time.sleep(0.25)
            connection = json.loads(descriptor.read_text(encoding='utf-8'))
            headers = {'Authorization': 'Bearer ' + connection['token']}
            def get(path):
                with urlopen(Request(connection['url'] + path, headers=headers), timeout=10) as response:
                    return json.load(response)
            sessions = get('/v1/sessions')['sessions']
            assert len(sessions) == 7
            messages = get('/v1/messages?session=demo_lin')['messages']
            assert len(messages) == 9
            with urlopen(Request(connection['url'] + '/v1/events', headers=headers), timeout=10) as stream:
                assert stream.readline() == b'event: ready\n'
                assert json.loads(stream.readline()[6:])['account'] == 'demo'
            time.sleep(3)
            assert process.poll() is None, 'GUI did not remain running'
            assert get('/v1/status')['error'] is None
            # Close only the GUI process created by this smoke test.
            close_test_window(process.pid)
            process.wait(timeout=20)
            assert not descriptor.exists(), 'API descriptor was not removed on graceful shutdown'
            assert process.returncode == 0, process.returncode
            print(json.dumps({'packaged_selfcheck': checks['ok'], 'demo_sessions': len(sessions),
                              'demo_messages': len(messages), 'sse': True, 'graceful_shutdown': True}))
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=15)


if __name__ == '__main__':
    main()
