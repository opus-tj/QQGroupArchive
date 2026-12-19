<p align="center">
  <img src="assets/banner.svg" alt="QQGroupArchive" width="100%">
</p>

<p align="center"><strong>A local-first archive and query API for classic QQ group messages.</strong></p>
<p align="center"><a href="README.md">中文</a> · English</p>

`Windows` · `Python 3.12` · `FastAPI` · `v0.1.0`

## Overview

QQGroupArchive uses the native message-history export feature in an already signed-in classic QQ desktop client. It converts locally exported TXT history into structured JSON for authorized archiving, search, and later analysis.

It does not sign in to QQ, decrypt QQ databases, or upload message data. It is independent software, not an official Tencent or QQ product.

### Features

- Numeric group-ID verification with scrolling and category traversal; unverified identities stop the operation.
- Native TXT export and local message parsing.
- Bearer-token authentication and an explicit local group allow-list.
- An asynchronous task queue with one serial export worker.
- Inclusive time filtering, pagination, multiline messages and empty-history handling.
- Results with task state, message count, output path, file size and SHA-256.

**Scope:** an export reflects the history the client can export at that time, not necessarily all server-side history. Deleted records and original media attachments are not recovered.

## Architecture

```mermaid
flowchart LR
    A["Local client"] --> B["FastAPI / authorization"]
    B --> C["Serial export queue"]
    C --> D["QQ desktop client"]
    D --> E["Native TXT"]
    E --> F["Parser"]
    F --> G["JSON / filter / paginate"]
    G --> A
```

## Quick start

Requirements: Windows desktop (Windows 11 tested), normally installed 64-bit Python 3.12, and signed-in **classic QQ 9.7.25 (29417)**. Automation has only been validated on this version and the tested UI/DPI layout. Keep the desktop unlocked and avoid interacting with the mouse or keyboard during export.

From the project root in PowerShell:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .\api_config.example.json .\api_config.json
.\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_hex(32))"
```

Copy the generated random token into the local `api_config.json` and configure `authorized_groups` with group IDs you are authorized to export. The example placeholder and known placeholder patterns such as `CHANGE_ME` / `REPLACE_WITH` are rejected; use a generated random value. Do not commit the runtime configuration or expose the token.

```powershell
.\start_api.bat
```

Run as a normal user, not an administrator. If Python is installed elsewhere, set `QQ_API_PYTHON` to the full path to Python 3.12. Open [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs) locally, click **Authorize**, and enter your token. The service listens on loopback only.

## HTTP API

All business endpoints require `Authorization: Bearer <token>`.

| Method | Endpoint | Purpose |
| --- | --- | --- |
| GET | `/health` | Service, queue status and `data_dir_ready` |
| POST | `/exports` | Submit an authorized group export |
| GET | `/exports/{task_id}` | Poll a task |
| GET | `/groups/{group_id}/messages` | Query the latest available export |

`data_dir_ready` / `data_dir_error` in `/health` report data-directory availability. A temporarily unavailable data directory does not terminate the worker: the affected task is reported as `failed`, and later tasks can proceed after the directory is restored.

PowerShell example (replace the placeholder group ID with an authorized one):

```powershell
$cfg = Get-Content .\api_config.json -Raw | ConvertFrom-Json
$headers = @{ Authorization = "Bearer $($cfg.token)" }
$base = "http://127.0.0.1:8000"
$group = "123456789"

$task = Invoke-RestMethod "$base/exports" -Method Post `
    -Headers $headers -ContentType "application/json" `
    -Body (@{ group_id = $group } | ConvertTo-Json)

Invoke-RestMethod "$base/exports/$($task.task_id)" -Headers $headers
```

Poll until `succeeded` or `failed`. On success, `result.output_path` points to the complete native TXT snapshot. To retrieve structured messages:

```powershell
Invoke-RestMethod "$base/groups/$group/messages?page=1&page_size=100" -Headers $headers
```

Optional query parameters: `start_time`, `end_time` (inclusive ISO 8601; UTC+8 if timezone-naive), `page`, and `page_size` (1–500).

## Testing and limitations

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

Public tests use synthetic TXT and mock exporters; no real group history is needed. Actual desktop automation was validated in prior development, but depends on the client, layout and desktop state.

- Task history and the latest-export index are in memory. Files survive restarts; rediscover them via seed configuration or export again.
- No public hosting, multi-user mode, cloud sync, attachment retrieval or server-side history restoration.
- No claim of compatibility with other QQ versions or all display layouts.
- Where group identity cannot be confirmed, the task stops.
- Native TXT can be ambiguous if message content exactly resembles a valid message header.

## Privacy

Use this tool only for content you are authorized to access and export. Native TXT files and generated records contain sensitive plaintext. Keep them local, protect the runtime configuration, and do not publish group identifiers, chat history, tokens, logs, or private screenshots.

HTTP access logging is disabled by default (`access_log=False`). Task results still include a local absolute `output_path`; if you enable debug/access logs, a proxy, or process logging, those logs may contain real group IDs, local paths, or error context. Treat them as private local data.

On an identity-verification failure, the exporter does not save a raw diagnostic copy or return title digests/character shapes; it reports only minimal counts and lengths. Native export writes to a task-owned staging directory and is committed only after validation, without overwriting an existing target; failure cleanup is limited to that staging path.

For support, provide sanitized errors and minimal synthetic reproductions.
