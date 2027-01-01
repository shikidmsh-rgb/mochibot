# Mochi's Room Authoring Guide

Your Room renders inside an isolated same-origin iframe in the middle tab of the companion web app. Chat and Settings are framework-owned and unaffected by Room edits.

## Workflow
1. Call `publish_room(action="seed_draft")` to copy the active Room (or official default) into `room/draft/`, or inspect `room/default/index.html` via `browse_workspace`.
2. Edit files in `room/draft/` with `edit_workspace` (`.html`, `.css`, `.js`, `.json`, `.svg`, `.md`, `.txt`). Entry file must be `room/draft/index.html`. `edit_workspace(action="edit", path=..., edits=[...])` supports multi-hunk replacements in one atomic write.
3. Call `publish_room(action="publish")` to make `room/draft/` live (previous version is kept in `room/previous/`). Publish checks basic HTML structure and reports missing asset or CSP external-URL warnings.

## Runtime Bridge & Data API
The server injects `window.MOCHI_ROOM = { basePath, roomBase, apiBase, assetsBase, mode, appName, headerName, headerValue }` into `<head>`.
- Include header `{ [MOCHI_ROOM.headerName]: MOCHI_ROOM.headerValue }` and `credentials: "same-origin"` on mutating requests.
- `GET {apiBase}/overview` — `date`, `enabled_skills`, `habits`, `todos`, `reminders`, `meals_today`
- `POST {apiBase}/habits/{id}/progress` & `/undo` (`{ date, period }`), `PUT {apiBase}/habits/{id}/target` (`{ date, period, target }`)
- `POST {apiBase}/todos` (`{ task, nudge_date? }`), `PUT {apiBase}/todos/{id}` (`{ done }`), `DELETE {apiBase}/todos/{id}`
- `GET {apiBase}/weather`, `GET {apiBase}/diary?days=30`, `GET {apiBase}/documents`, `GET {apiBase}/documents/read?path=...`
- `GET/PUT/PATCH {apiBase}/state` — freeform JSON KV store (up to 256 KB) for custom Room widgets
- Static images saved under `data/room/assets/` are served at `{assetsBase}/{path}`. You can save new images/charts there via `generate_and_send_image(..., save_as_room_asset="bg.png")` or by writing files into `./room_assets/` from `run_python`.

## Parent Shell Messages (`postMessage`)
- Receive `{ type: "mochi:theme", theme: "light" | "dark" }` to stay in sync with the app theme.
- Send `{ type: "mochi:room_ready" }` on load to request the current theme.
- Send `{ type: "mochi:open_chat", text?: "..." }` to jump to Chat (optionally prefilling text), or `{ type: "mochi:toast", message: "..." }` for a brief notice.
