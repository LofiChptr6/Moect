# Windows live-message API

For macOS, follow the [native local archive reader guide](macos.md).

This fork adds an opt-in HTTP API and Server-Sent Events (SSE) stream. It reads
Moect snapshots and can refresh them automatically. It does not receive network
notifications directly from WeChat. Delivery latency is the refresh interval
plus the time needed to create and scan a snapshot.

## Start

Close other copies of Moect that use the same data directory, then run:

The portable build includes `Start-Live-API.cmd` for launching with the defaults.

```powershell
.\Moect.exe --live-api 8766 --api-refresh-seconds 60
```

From the source checkout:

```powershell
.\.venv\Scripts\python.exe edge_app.py --live-api 8766 --api-refresh-seconds 60
```

Connect your account using the usual Moect interface. The API then refreshes that
account automatically while WeChat is running and signed in. The interval is
measured between completed refreshes. Zero disables automatic refresh; nonzero
values must be at least 10 seconds. A full snapshot can take much longer than
10 seconds. The default is 60 seconds. The API waits while exports, connection,
or cache-management jobs are active, and skips unchanged source databases.

The server binds only to `127.0.0.1`. All endpoints require a bearer token.
The URL, token and process ID are written to `live-api.json` in the Moect data
directory, normally `%LOCALAPPDATA%\Moect`. With `--data-dir`, use that directory.
The token changes on every launch and the file is removed on clean shutdown.
Do not share or commit this file. Browser-origin requests and CORS are disabled.
Port zero selects a free port; the descriptor contains the actual address.

```powershell
$connection = Get-Content "$env:LOCALAPPDATA\Moect\live-api.json" | ConvertFrom-Json
$headers = @{ Authorization = "Bearer $($connection.token)" }
Invoke-RestMethod "$($connection.url)/v1/status" -Headers $headers
Invoke-RestMethod "$($connection.url)/v1/sessions" -Headers $headers
```

## Endpoints

| Method | Path | Result |
| --- | --- | --- |
| GET | `/v1/status` | Account scope, refresh state, last scan/refresh times, event cursor |
| GET | `/v1/sessions` | Conversation IDs, display names and summaries |
| GET | `/v1/messages?session=ID` | Latest messages in chronological order within the page |
| GET | `/v1/events` | SSE stream of newly detected messages across the current account |
| POST | `/v1/refresh` | Request a refresh, HTTP 202; no body |

Message queries accept `query`, `start` and `end` (inclusive Unix seconds), and
`limit` (1–200, default 60). A page includes `more` and `cursor`. To retrieve the
next older page, JSON-encode that cursor and URL-encode it as the `before`
parameter. Keep the other filters unchanged. A refreshed snapshot or changed
shard layout invalidates pagination with HTTP 409; restart from the latest page.

Messages contain a stable `id`, local/server IDs, conversation, sender, timestamp,
kind and readable text. Internal resource references, raw XML, credentials and
local filesystem paths are excluded. Images, voice notes and files appear as
message descriptions; this version does not download attachments, transcribe
audio or expose media-serving endpoints.

## Streaming client

The included standard-library client reads the connection file without putting
the token on the command line:

```powershell
.\.venv\Scripts\python.exe scripts/live_client.py
# With a custom data directory:
.\.venv\Scripts\python.exe scripts/live_client.py --connection C:\path\live-api.json
```

Each stream begins with `event: ready` containing the account and starting cursor.
Subsequent `event: message` records contain one message and an SSE `id`.
Send the last received ID in `Last-Event-ID` when reconnecting. The server retains
up to 2,000 events / approximately 16 MiB in memory (one oversized message can
exceed the byte budget). IDs are scoped to this process and account. An expired
ID returns HTTP 409 before streaming. If it expires while streaming, the server
sends `event: reset` and closes the connection. Refetch history to recover gaps,
deduplicate by message `id`, and start a new stream. Delivery is not a durable queue.

The initial snapshot establishes a baseline and is not replayed as new messages.
Newly added conversations or shards are emitted after that baseline, including
backfilled history whose local IDs are new. Event order is discovery order,
not global timestamp order. Existing messages edited/deleted in place are not
emitted. The reader assumes local IDs increase within each conversation/shard;
a detected rollback resets the baseline. Restoring a database can require a
fresh history query.

Account changes and logout clear the replay buffer and terminate existing streams
with a reset event. REST history remains available separately. Treat timestamps
as message timestamps, not read receipts or exact times a person saw a message.

## Storage and operation

Automatic refresh uses Moect's existing connection/snapshot workflow. It never
modifies the original WeChat databases. Only retired snapshots created by the
current API instance are removed, and only when no archive reader is using the
cache. The original snapshot and current snapshot are retained. Refresh pauses
if two API-created snapshots are still pinned or cannot be deleted. A crash can
leave snapshots behind; use Moect's normal storage management to clean those up.

The API is disabled unless `--live-api` is supplied. Closing Moect stops it.
The package uses the existing frontend; there is no new GUI settings panel.

## Verification

For an AI client that supports local MCP servers, see the [paste-ready setup
prompt](ai-install-prompt.txt). The included stdio bridge exposes status,
conversation listing, and message queries. It runs on Windows or macOS.
On macOS, select **Enable MCP** for the open archive. Install the bridge
dependency with `python -m pip install -r requirements-mcp.txt`.

```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_live_api tests.test_core tests.test_audio_and_connection
git diff --check
.\.venv\Scripts\python.exe scripts/smoke_live_api.py dist/Moect/Moect.exe --state-parent build-support/api-smoke
```

The API tests use fictional SQLite fixtures and actual loopback HTTP/SSE requests.
