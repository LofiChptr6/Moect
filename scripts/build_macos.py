"""Build and verify the local AppKit reader on the current Mac architecture."""
import json
import platform
import subprocess
import sys
import tempfile
from pathlib import Path


def main():
    if sys.platform != 'darwin':
        raise SystemExit('The .app build requires macOS.')
    root = Path(__file__).resolve().parents[1]
    subprocess.run([sys.executable, '-m', 'PyInstaller', '--clean', '--noconfirm',
                    '--windowed', '--onedir', '--name', 'Moect',
                    '--osx-bundle-identifier', 'com.github.lofichptr6.moect.archive',
                    '--icon', 'ui-qce/icon.ico', '--add-data', 'LICENSE:.',
                    '--add-data', 'THIRD_PARTY_LICENSES/Moect-NOTICES.txt:.',
                    '--copy-metadata', 'pyobjc-core', '--copy-metadata', 'pyobjc-framework-Cocoa',
                    '--copy-metadata', 'zstandard', 'mac_app.py'], cwd=root, check=True)
    app = root / 'dist/Moect.app'
    subprocess.run(['codesign', '--verify', '--deep', '--strict', str(app)], check=True)
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / 'result.json'
        subprocess.run([str(app / 'Contents/MacOS/Moect'), '--smoke', str(report)],
                       cwd=tmp, timeout=90, check=True)
        if not json.loads(report.read_text(encoding='utf-8')).get('appkit'):
            raise SystemExit('The packaged reader failed the AppKit check.')
    destination = root / 'dist' / f'Moect-macOS-{platform.machine()}.zip'
    subprocess.run(['ditto', '-c', '-k', '--keepParent', str(app), str(destination)], check=True)
    print('Verified native app and created', destination)


if __name__ == '__main__':
    main()
