# `aio-dl` JSON-RPC 2.0 API Reference

`aio-dl` provides a strictly compliant **JSON-RPC 2.0** server over both **HTTP POST** (`/jsonrpc`) and **WebSocket** (`/ws`), alongside a lightweight HTTP health endpoint (`/health`). It supports single requests, batch arrays, JSON-RPC 2.0 notifications (requests without `id`), real-time WebSocket event streaming, and `aria2.*` method aliases for compatibility with existing download manager clients.

---

## Table of Contents
1. [Starting the Daemon](#1-starting-the-daemon)
2. [Endpoints & Authentication](#2-endpoints--authentication)
3. [Data Schemas](#3-data-schemas)
4. [Error Codes](#4-error-codes)
5. [RPC Methods (`dl.*` & `aria2.*`)](#5-rpc-methods-dl--aria2)
6. [Two-Phase File Selection Workflow](#6-two-phase-file-selection-workflow)
7. [Batch Requests & Notifications](#7-batch-requests--notifications)
8. [WebSocket Real-Time Events (`/ws`)](#8-websocket-real-time-events-ws)
9. [Client Examples (`curl`, Python, JavaScript)](#9-client-examples-curl-python-javascript)

---

## 1. Starting the Daemon

### Via CLI
```powershell
aio-dl serve --host 127.0.0.1 --port 6801 --rpc-secret mysecret --max-concurrent 5 --session-file ./session.json
```

| CLI Flag | Default | Description |
| :--- | :--- | :--- |
| `--host` | `127.0.0.1` | Bind IP/hostname |
| `--port` | `6801` | TCP port to listen on |
| `--rpc-secret` | `None` | Optional authentication secret |
| `--max-concurrent` | `5` | Maximum concurrent active downloads |
| `--session-file` | `None` | Optional JSON file path for persistent task state across restarts |

### Programmatically in Python
```python
import asyncio
from aio_dl import DownloadManager, JsonRpcServer

async def main() -> None:
    manager = DownloadManager(max_concurrent=5, session_path="./session.json", persist_session=True)
    server = JsonRpcServer(manager, host="127.0.0.1", port=6801, secret="mysecret")
    await server.serve_forever()

asyncio.run(main())
```

---

## 2. Endpoints & Authentication

| Route | Transport | Purpose |
| :--- | :--- | :--- |
| `POST /jsonrpc` | HTTP | Single or batch JSON-RPC 2.0 requests (returns HTTP `204` for notification-only requests) |
| `GET /ws` | WebSocket | Bidirectional JSON-RPC 2.0 calls + real-time server push notifications |
| `GET /health` | HTTP | Unauthenticated health check returning `{"status": "ok", "stats": {...}}` |

### Authentication
When `--rpc-secret <SECRET>` (or `secret="<SECRET>"`) is configured, `/jsonrpc` and `/ws` enforce authentication via either:
- **HTTP Header**: `Authorization: Bearer <SECRET>`
- **Query Parameter**: `?secret=<SECRET>` (handy for browser WebSocket connections: `ws://127.0.0.1:6801/ws?secret=<SECRET>`)

Unauthorized HTTP requests return `401 Unauthorized` (`{"error": "Unauthorized"}`).

For `aria2.*` method calls (`aria2.addUri`, `aria2.addTorrent`, `aria2.tellStatus`, etc.), passing `"token:<SECRET>"` as the first element of the `params` array is also accepted and automatically stripped before dispatching.

---

## 3. Data Schemas

### `DownloadStatus`
`"queued"` | `"resolving"` | `"waiting_selection"` | `"downloading"` | `"paused"` | `"completed"` | `"failed"` | `"cancelled"` | `"seeding"`

### `SourceType`
`"http"` | `"torrent"` | `"youtube"` | `"gdrive"` | `"mega"` | `"gofile"` | `"buzzheavier"` | `"pixeldrain"` | `"mediafire"` | `"filehost"` | `"cloud_dev"`

### `DownloadOptions`
All fields are optional; defaults shown below:

| Field | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `output_dir` | `string` | `"./downloads"` | Destination directory (aria2 alias: `dir`) |
| `filename` | `string \| null` | `null` | Override output filename (aria2 alias: `out`) |
| `connections` | `integer` | `8` | HTTP byte-range connections per file (`1..64`) |
| `max_retries` | `integer` | `5` | Retry count per segment/stream (`0..50`) |
| `password` | `string \| null` | `null` | Password for protected Gofile/1Fichier links |
| `select_files` | `string \| null` | `null` | 1-based file index/range expression, e.g. `"1,3,5-8"` (aria2 alias: `select-file`) |
| `include_pattern` | `string \| null` | `null` | Comma-separated glob include filter, e.g. `"*.mkv,*.mp4"` |
| `exclude_pattern` | `string \| null` | `null` | Comma-separated glob exclude filter, e.g. `"*.txt,*sample*"` |
| `pause_for_selection` | `boolean` | `false` | Pause in `"waiting_selection"` after resolving file list |
| `headers` | `object` | `{}` | Extra HTTP request headers |
| `cookies` | `object` | `{}` | Extra HTTP cookies |
| `format_selector` | `string` | `"bestvideo+bestaudio/best"` | Format selector passed to `yt-dlp` |
| `engine_override` | `SourceType \| null` | `null` | Force a specific engine instead of auto-routing |
| `seed_time` | `integer` | `0` | Torrent seeding duration in minutes (`>= 0`) |
| `speed_limit_bps` | `integer \| null` | `null` | Per-task transfer speed cap in bytes/sec |

### `SelectableFile`
```json
{
  "index": 1,
  "id": "1",
  "name": "episode_01.mkv",
  "path": "Season1/episode_01.mkv",
  "size_bytes": 524288000,
  "selected": true
}
```

### `DownloadTask` (Serialized Task Object)
```json
{
  "task_id": "a1b2c3d4e5f6",
  "url": "https://example.com/archive.zip",
  "name": "archive.zip",
  "source_type": "http",
  "status": "downloading",
  "output_path": "./downloads/archive.zip",
  "total_bytes": 10485760,
  "downloaded_bytes": 5242880,
  "speed_bps": 2097152.0,
  "eta_seconds": 2.5,
  "connections": 8,
  "peers": 0,
  "seeders": 0,
  "files": [
    {
      "index": 1,
      "id": "1",
      "name": "archive.zip",
      "path": "archive.zip",
      "size_bytes": 10485760,
      "selected": true
    }
  ],
  "segments": [],
  "error": null,
  "metadata": {},
  "options": {
    "output_dir": "./downloads",
    "filename": null,
    "connections": 8,
    "max_retries": 5,
    "password": null,
    "select_files": null,
    "include_pattern": null,
    "exclude_pattern": null,
    "pause_for_selection": false,
    "headers": {},
    "cookies": {},
    "format_selector": "bestvideo+bestaudio/best",
    "engine_override": null,
    "seed_time": 0,
    "speed_limit_bps": null
  },
  "created_at": "2026-11-30T21:00:00Z",
  "updated_at": "2026-11-30T21:00:05Z",
  "progress_pct": 50.0
}
```

### `GlobalStats`
```json
{
  "active_count": 2,
  "queued_count": 1,
  "paused_count": 0,
  "waiting_selection_count": 0,
  "completed_count": 5,
  "failed_count": 0,
  "cancelled_count": 0,
  "total_speed_bps": 4194304.0,
  "total_downloaded_bytes": 536870912
}
```

---

## 4. Error Codes

| Code | Name | Description |
| :--- | :--- | :--- |
| `-32700` | `PARSE_ERROR` | Malformed JSON body (HTTP `400`) |
| `-32600` | `INVALID_REQUEST` | Missing `"jsonrpc": "2.0"`, non-string `method`, or empty batch array |
| `-32601` | `METHOD_NOT_FOUND` | Unknown RPC method |
| `-32602` | `INVALID_PARAMS` | Missing or invalid method parameters |
| `-32603` | `INTERNAL_ERROR` | Unexpected server/engine exception |
| `-32001` | `TASK_NOT_FOUND` | No task exists with the given `task_id` |
| `-32002` | `UNAUTHORIZED` | Authentication failure constant |

Error response format:
```json
{
  "jsonrpc": "2.0",
  "id": 1,
  "error": {
    "code": -32001,
    "message": "Task not found: missing_id"
  }
}
```

---

## 5. RPC Methods (`dl.*` & `aria2.*`)

### `dl.add` (alias: `aria2.addUri`)
Enqueue a URL, magnet link, or local `.torrent` path.

- **Named params**: `{"url": "<target>", "options": { ...DownloadOptions }}` (options fields may also be passed flat alongside `url`).
- **Positional params**: `["<target>", { ...DownloadOptions }]`.
- **`aria2.addUri` params**: `[["token:<secret>",] ["<url>", ...], { ...options }]` -> returns `task_id` string.

```json
// Request
{
  "jsonrpc": "2.0",
  "id": 1,
  "method": "dl.add",
  "params": {
    "url": "https://drive.google.com/drive/folders/11UswcoOeMvj_8TkFFGzZA190Yj0txAU2",
    "options": {
      "output_dir": "./subs",
      "include_pattern": "*.ass",
      "connections": 8
    }
  }
}
```
- **Result**: Serialized `DownloadTask` object (or `task_id` string for `aria2.addUri`).

---

### `dl.add_torrent` (alias: `aria2.addTorrent`)
Enqueue a `.torrent` from a local file path or base64-encoded `.torrent` bytes.

- **Named params**: `{"torrent": "<path_or_base64>", "options": { ...DownloadOptions }}` (`path` is accepted as an alias for `torrent`).
- **Positional params**: `["<path_or_base64>", { ...DownloadOptions }]`.
- **`aria2.addTorrent` params**: `[["token:<secret>",] "<base64_torrent>", [], { ...options }]` -> returns `task_id` string.

```json
{
  "jsonrpc": "2.0",
  "id": 2,
  "method": "dl.add_torrent",
  "params": {
    "torrent": "ZDg6YW5ub3VuY2U...",
    "options": {
      "output_dir": "./torrents",
      "select_files": "1,3-5"
    }
  }
}
```
- **Result**: Serialized `DownloadTask` object (or `task_id` string for `aria2.addTorrent`).

---

### `dl.inspect`
Resolve and list all selectable files inside a torrent, Google Drive folder, Mega folder, Gofile share, Pixeldrain list, MediaFire folder, GitHub release, or YouTube playlist **without starting a download**.

- **Named params**: `{"url": "<target>", "options": { ...DownloadOptions }}` (`target` is accepted as an alias for `url`).
- **Positional params**: `["<target>", { ...DownloadOptions }]`.

```json
// Request
{
  "jsonrpc": "2.0",
  "id": 3,
  "method": "dl.inspect",
  "params": {
    "url": "https://gofile.io/d/a1SFbd65",
    "options": {
      "include_pattern": "*.toml"
    }
  }
}

// Response
{
  "jsonrpc": "2.0",
  "id": 3,
  "result": [
    {
      "index": 1,
      "id": "1",
      "name": "pyproject.toml",
      "path": "public/pyproject.toml",
      "size_bytes": 876,
      "selected": true
    },
    {
      "index": 2,
      "id": "2",
      "name": "README.md",
      "path": "public/README.md",
      "size_bytes": 1600,
      "selected": false
    }
  ]
}
```

---

### `dl.get_files` (alias: `aria2.getFiles`)
Retrieve the `list[SelectableFile]` currently attached to a task.

- **Params**: `{"task_id": "<id>"}` (or `{"gid": "<id>"}`, or `["<id>"]`).
- **Result**: Array of `SelectableFile` objects.

---

### `dl.select_files` (alias: `aria2.changeOption`)
Apply file selection filters to an existing task and automatically start/resume it if its status is `"waiting_selection"` or `"paused"`.

- **Named params**:
  ```json
  {
    "task_id": "a1b2c3d4e5f6",
    "select_files": "1,3-5",
    "include_pattern": "*.mkv",
    "exclude_pattern": "*sample*",
    "resume": true
  }
  ```
- **Positional params**: `["<task_id>", "1,3-5"]`.
- **`aria2.changeOption` params**: `[["token:<secret>",] "<gid>", {"select-file": "1,3-5"}]` -> returns `"OK"`.
- **Result**: Updated `DownloadTask` object (or `"OK"` for `aria2.changeOption`).

---

### `dl.status` (alias: `aria2.tellStatus`)
Fetch the current state and progress of a single task.

- **Params**: `{"task_id": "<id>"}` (or `{"gid": "<id>"}`, or `["<id>"]`).
- **Result**: `DownloadTask` object.

---

### `dl.list` (alias: `aria2.tellActive`)
List tasks managed by the daemon.

- **Params**: `{}` or `{"status": "downloading"}` (any `DownloadStatus` value).
- **`aria2.tellActive`**: Returns tasks whose status is `"downloading"`.
- **Result**: Array of `DownloadTask` objects.

---

### `dl.pause` (alias: `aria2.pause`)
Cooperatively pause an active or queued download (preserving `.part.aio.json` segments or `aria2c` state).

- **Params**: `{"task_id": "<id>"}` or `["<id>"]`.
- **Result**: Updated `DownloadTask` object (`"status": "paused"`).

---

### `dl.resume` (alias: `aria2.unpause`)
Resume a `"paused"`, `"waiting_selection"`, or `"failed"` task.

- **Params**: `{"task_id": "<id>"}` or `["<id>"]`.
- **Result**: Updated `DownloadTask` object (`"status": "queued"` -> `"downloading"`).

---

### `dl.cancel` (alias: `aria2.remove`)
Cancel an active or queued task and optionally delete partial/downloaded files.

- **Params**: `{"task_id": "<id>", "delete_files": false}` or `["<id>"]`.
- **Result**: Updated `DownloadTask` object (`"status": "cancelled"`).

---

### `dl.remove`
Cancel the task (if running) and remove it from the manager's task registry.

- **Params**: `{"task_id": "<id>", "delete_files": false}` or `["<id>"]`.
- **Result**: `true`.

---

### `dl.stats` (alias: `aria2.getGlobalStat`)
Return aggregate statistics across all tasks.

- **Params**: `{}` (or omitted).
- **Result**: `GlobalStats` object.

---

### `dl.shutdown` (alias: `aria2.shutdown`)
Signal the JSON-RPC server to stop serving, close `aria2c` subprocesses, flush session state, and exit cleanly.

- **Params**: `{}` (or omitted).
- **Result**: `"OK"`.

---

## 6. Two-Phase File Selection Workflow

For containers whose file list isn't known upfront (such as `magnet:` links or cloud folders), use `pause_for_selection: true`:

1. Call `dl.add` with `{"url": "<magnet_or_folder>", "options": {"pause_for_selection": true}}`.
2. Wait for `dl.on_state_change` notification (or poll `dl.status`) until `status === "waiting_selection"`.
3. Call `dl.get_files` with `{"task_id": "<id>"}` to inspect the resolved `SelectableFile` entries.
4. Call `dl.select_files` with `{"task_id": "<id>", "select_files": "1,4-6", "resume": true}` to start transferring only the chosen files.

---

## 7. Batch Requests & Notifications

Send a JSON array of request objects to `POST /jsonrpc` or over `/ws` to execute multiple calls in one round-trip:

```json
[
  {"jsonrpc": "2.0", "id": 10, "method": "dl.status", "params": {"task_id": "a1b2c3d4e5f6"}},
  {"jsonrpc": "2.0", "id": 11, "method": "dl.stats", "params": {}}
]
```

Omitting `"id"` makes a JSON-RPC 2.0 **notification** — the server executes the method without emitting a response object (returning HTTP `204 No Content` if all items in the request were notifications).

---

## 8. WebSocket Real-Time Events (`/ws`)

Every client connected to `ws://<host>:<port>/ws` receives server-pushed JSON-RPC 2.0 notifications (progress updates are throttled to ~150 ms per task):

```json
{
  "jsonrpc": "2.0",
  "method": "dl.on_progress",
  "params": {
    "task": {
      "task_id": "a1b2c3d4e5f6",
      "status": "downloading",
      "downloaded_bytes": 5242880,
      "total_bytes": 10485760,
      "speed_bps": 2097152.0,
      "progress_pct": 50.0
    }
  }
}
```

| Notification `method` | Trigger |
| :--- | :--- |
| `dl.on_added` | Task enqueued via `dl.add` / `dl.add_torrent` |
| `dl.on_progress` | Periodic transfer progress update (`downloaded_bytes`, `speed_bps`, `eta_seconds`) |
| `dl.on_state_change` | Status transition (`waiting_selection`, `paused`, `cancelled`, `completed`, `failed`, etc.) |
| `dl.on_complete` | Task finished successfully |
| `dl.on_error` | Task failed (`task.error` contains the reason) |

---

## 9. Client Examples (`curl`, Python, JavaScript)

### `curl` (PowerShell)
```powershell
# Add a download
curl -X POST http://127.0.0.1:6801/jsonrpc `
  -H "Authorization: Bearer mysecret" `
  -H "Content-Type: application/json" `
  -d '{"jsonrpc":"2.0","id":1,"method":"dl.add","params":{"url":"https://gofile.io/d/a1SFbd65","options":{"output_dir":"./downloads"}}}'

# Get global stats
curl -X POST http://127.0.0.1:6801/jsonrpc `
  -H "Authorization: Bearer mysecret" `
  -H "Content-Type: application/json" `
  -d '{"jsonrpc":"2.0","id":2,"method":"dl.stats","params":{}}'
```

### Python (`aio_dl.JsonRpcClient`)
```python
import asyncio
from aio_dl import JsonRpcClient

async def main() -> None:
    async with JsonRpcClient("http://127.0.0.1:6801", secret="mysecret") as client:
        files = await client.inspect("https://gofile.io/d/a1SFbd65")
        print("Files:", files)

        task = await client.add("https://gofile.io/d/a1SFbd65", select_files="1")
        print("Started task:", task["task_id"])

        async for event in client.subscribe_events():
            method = event["method"]
            t = event["params"]["task"]
            print(method, t["status"], f"{t.get('progress_pct', 0):.1f}%")
            if method in ("dl.on_complete", "dl.on_error"):
                break

asyncio.run(main())
```

### JavaScript / Browser (`fetch` + `WebSocket`)
```javascript
const SECRET = "mysecret";

// Listen for real-time progress notifications
const ws = new WebSocket(`ws://127.0.0.1:6801/ws?secret=${SECRET}`);
ws.onmessage = (evt) => {
  const msg = JSON.parse(evt.data);
  if (msg.method === "dl.on_progress") {
    const t = msg.params.task;
    console.log(`${t.name}: ${t.progress_pct}% (${t.speed_bps} B/s)`);
  }
};

// Enqueue a download via HTTP POST
const res = await fetch("http://127.0.0.1:6801/jsonrpc", {
  method: "POST",
  headers: {
    "Authorization": `Bearer ${SECRET}`,
    "Content-Type": "application/json",
  },
  body: JSON.stringify({
    jsonrpc: "2.0",
    id: 1,
    method: "dl.add",
    params: { url: "https://example.com/archive.zip", options: { connections: 8 } },
  }),
});
console.log(await res.json());
```
