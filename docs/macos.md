# Moect for macOS

Moect opens local archives in a native AppKit window on Apple silicon and Intel Macs. You can browse conversations, search messages, export one conversation to JSONL and give an MCP client read access to the open archive. The Mac app works offline. Its data source is an archive you choose. It has no live connection to WeChat.

## Install the app

Download the matching artifact from a successful [macOS build on this branch](https://github.com/LofiChptr6/Moect/actions/workflows/macos.yml?query=branch%3Acodex%2Flive-message-api). GitHub may require sign-in. Choose **ARM64** for Apple silicon or **X64** for Intel. Unzip the artifact, then open the contained zip to extract **Moect.app**. Move it to Applications and open it.

The builds use local ad hoc signing. If your Mac requires a notarized app, use the source instructions below. The project uses Python with PyObjC for native AppKit controls.

## Run or build from source

Use Python 3.12 on macOS. Start in a directory where you want to keep the checkout.

```sh
git clone --branch codex/live-message-api https://github.com/LofiChptr6/Moect.git
cd Moect
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements-macos.txt
.venv/bin/python mac_app.py
```

To create a standalone app for the current Mac architecture, quit Moect and run the following commands from the checkout.

```sh
.venv/bin/python scripts/build_macos.py
open dist/Moect.app
```

The build verifies the app signature, opens a fictional archive in AppKit, checks the local API and creates a zip in `dist/`.

## Open an archive

Choose **Try Demo** for fictional conversations. Use **Open Archive** (⌘O) for any of these inputs.

- A Moect JSON or JSONL conversation file.
- A Moect HTML conversation folder with `index.html` and its `c000001.js`, `c000002.js` and subsequent chunks. The reader parses the data without executing scripts.
- A batch folder containing individual HTML conversation folders or Moect's original ID-suffixed JSON or JSONL files. Choose a folder containing only the conversations you want to open.
- A compatible plaintext WeChat 4.x SQLite snapshot with `session/session.db` and `message/message_*.db`. Encrypted databases and proprietary migration bundles are unsupported.

Filter titles on the left. Select a conversation, press ⌘F and enter a message or sender search. Use **Older** and **Newer** to page through results. Times in the viewer use your Mac's timezone. **Export JSONL** (⌘E) saves the whole conversation as message records, including descriptions of attachments. Media files stay in the original archive. Choose an output location outside the source folder.

The reader indexes portable exports in memory. For large collections, open an individual conversation or use a compatible SQLite snapshot. Reopen a changed export to load its latest contents.

## Connect a local MCP client

The app works on its own. For MCP, keep a checkout of this branch and a Python 3.12 virtual environment as above. A packaged app needs only the bridge dependency in that environment.

```sh
.venv/bin/python -m pip install -r requirements-mcp.txt
```

On Intel Macs, pip may build the MCP dependency `cryptography` from source. If it reports missing build tools, check for Xcode Command Line Tools, Rust and OpenSSL, then retry the installation. See the [macOS build instructions for cryptography](https://cryptography.io/en/latest/installation/#building-cryptography-on-macos).

Choose **Try Demo**, then **Enable MCP**. Moect serves the selected archive over authenticated loopback and writes the current connection information to `~/.config/moect/live-api.json`. The bridge reads that file on each call. Keep the app open.

For Codex, run this from the checkout.

```sh
codex mcp add moect -- "$PWD/.venv/bin/python" "$PWD/scripts/moect_mcp.py"
```

For other local stdio clients, add the following entry to the existing `mcpServers` object, replacing both paths with absolute paths on your Mac.

```json
{
  "moect": {
    "command": "/absolute/path/Moect/.venv/bin/python",
    "args": ["/absolute/path/Moect/scripts/moect_mcp.py"]
  }
}
```

Reload your AI client. Check `moect_status` for `mode = local-archive`, then try `moect_sessions` and `moect_messages` with `session = demo_lin`. The latter accepts a search query, inclusive Unix-time bounds, a page limit and a cursor for older messages.

MCP gives the client read access to every conversation in the current archive. **Disable MCP**, opening another archive or quitting the app stops access. Enable it again when you want to share a different archive with your client.

[Paste-ready AI setup prompt](ai-install-prompt.txt)
