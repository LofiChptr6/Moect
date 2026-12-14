# Install Moect

Use the [Moect fork](https://github.com/LofiChptr6/Moect/tree/codex/live-message-api) for the features in this guide. Moect provides read-only access to WeChat messages. It can read received and sent history. The Windows app can also detect newly arriving messages.

| Platform | What you can use |
| --- | --- |
| Windows x64 | Read a connected WeChat account, watch for new messages, and query messages through MCP |
| macOS | Open and search local Moect archives, export JSONL, and optionally query the open archive through MCP |

## Windows

If you have the matching portable build, close any other Moect instance using the same data directory and open `Start-Live-API.cmd`. For a source installation, use Git and Python 3.11. Run the following in PowerShell.

```powershell
git clone --branch codex/live-message-api https://github.com/LofiChptr6/Moect.git
Set-Location Moect
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe edge_app.py --live-api 8766 --api-refresh-seconds 60
```

Keep WeChat for Windows running and signed in. Connect the account in Moect and wait for its first snapshot. The API listens on `127.0.0.1` and stores its connection details in `%LOCALAPPDATA%\Moect\live-api.json`. Keep that file private. If you set `--data-dir`, look in that directory.

## macOS

Download the matching app from a successful [macOS build](https://github.com/LofiChptr6/Moect/actions/workflows/macos.yml?query=branch%3Acodex%2Flive-message-api). Choose ARM64 for Apple silicon or X64 for Intel. Extract the artifact and the ZIP it contains, then move `Moect.app` to Applications. If the artifact is unavailable or you want to build locally, follow the [macOS source instructions](macos.md#run-or-build-from-source).

Choose **Try Demo** or open a Moect HTML export folder, JSON or JSONL file, or compatible plaintext SQLite snapshot. Select **Enable MCP** to make the current archive available to a local AI app. Switching archives turns MCP access off until you enable it again. This version reads saved archives directly on the Mac.

## Connect MCP

Use a checkout of this fork. From its root, install the bridge dependencies and register the server with Codex. For a packaged app with no existing checkout or environment, clone the branch first and create `.venv` with Python 3.11 on Windows or 3.12 on macOS.

**Windows PowerShell**

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-mcp.txt
$python = (Resolve-Path '.venv\Scripts\python.exe').Path
$bridge = (Resolve-Path 'scripts\moect_mcp.py').Path
codex mcp add moect -- $python $bridge
codex mcp get moect
```

**macOS**

```sh
.venv/bin/python -m pip install -r requirements-mcp.txt
codex mcp add moect -- "$PWD/.venv/bin/python" "$PWD/scripts/moect_mcp.py"
codex mcp get moect
```

If the `moect` entry already exists and points to this checkout, keep it. For another AI app with local stdio MCP support, use the virtual environment's absolute Python path as the command and the absolute path to `scripts/moect_mcp.py` as its first argument. For a custom data directory, append `--connection` and the absolute path to its `live-api.json`. Reload your client or start a new session if it still shows the previous tool list.

With Moect running, ask the AI to call `moect_status`, list conversations with `moect_sessions`, then use `moect_messages` for a conversation you choose. On Windows you can use the demo for setup verification by launching with `--demo`, a fresh `--data-dir`, and `--api-refresh-seconds 0`. Point the demo MCP registration at that directory's connection file. On Mac, use **Try Demo** followed by **Enable MCP**.

## Verify an incoming message on Windows

With WeChat and Moect running, open a second PowerShell window at the checkout root and start the event listener. The filter below displays event types without printing message bodies.

```powershell
.\.venv\Scripts\python.exe scripts\live_client.py |
    Where-Object { $_ -match '^event: (ready|message|reset)$' }
```

Wait for `event: ready`, then receive a new WeChat message. An `event: message` line confirms delivery. The stream covers the connected account, including individual and group conversations, and includes outgoing events as well. For incoming-only alerts, filter for `is_sender == false`. Allow the default 60-second interval plus snapshot processing time. See the [Windows API guide](live-api.md#streaming-client) for replay and reconnect details.

## Windows desktop notifications

Keep WeChat and Moect's Live API running. With the project Python environment
set up, double-click `scripts/Start-Live-Alerts.cmd` to start the tray listener.
If the project environment only has MCP dependencies, install PySide6 first
with `.\.venv\Scripts\python.exe -m pip install PySide6==6.12.0`.

To test notifications without receiving a message, run the first command below.
Use the second command for Official Accounts only.

```powershell
.\.venv\Scripts\python.exe scripts\live_alerts.py --test
.\.venv\Scripts\python.exe scripts\live_alerts.py --official-only
```

By default, the listener shows a generic notification for incoming messages
across the connected account. Use `--session ID` to select a conversation.
Repeat the flag to select several. The listener reconnects automatically and
resumes from its last event when the API still has it. Use the tray menu to quit.
Windows notification and Do Not Disturb settings affect banner visibility.

## Optional OpenClaw alerts

An OpenClaw integration would use a separate listener on the Windows PC. It subscribes to Moect's authenticated `GET /v1/events`, filters incoming messages, and sends a fixed notification such as `New WeChat message received` to the OpenClaw Gateway's `POST /hooks/wake`. Keep the two services' tokens separate. Test the webhook with a fictional notification before connecting it to Moect. Keep WeChat, Moect, the listener, and the Gateway running for ongoing alerts.

The repository provides the Moect event stream and MCP bridge. An OpenClaw forwarding listener still needs to be configured or written. The incoming-message stream has been tested on Windows with a real arrival. OpenClaw uses its own [inbound webhook setup](https://docs.openclaw.ai/automation/cron-jobs/webhooks).

For guided setup, copy the [paste-ready installation prompt](ai-install-prompt.txt) into your AI app.
