---
name: personal_workspace
description: "Save and revise personal documents, customize your web Room, or build personal skills."
type: tool
locked: true
---

## Tools

### browse_workspace (on_demand, adaptive)
Browse your saved documents, web Room files, and personal skills. Omit path to see the workspace and available operations. Use list, search or read for files; guide returns the authoring guide for extensions or room/draft; report reads an extension draft's last script-run report.

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| action | string (enum: list, search, read, guide, report) | yes | Explicit operation |
| path | string | no | Canonical address such as documents/reading.md, room/default/index.html, room/draft/index.html, or extensions/local_reading/draft/handler.py; search requires documents or an explicit area; guide optionally takes a draft root (room/draft or extensions/.../draft); report requires an extension draft root |
| paths | array | no | For read only, 1–16 file addresses instead of path; documents, room, and source may be mixed |
| query | string | no | Required nonempty literal query for search, at most 512 characters |
| offset | integer | no | Default 0; result offset for list/search, character offset within each read file |
| limit | integer | no | List maximum/default 100; search maximum/default 20; shared read character maximum/default 32000 |

### edit_workspace (on_demand, adaptive)
Create or revise personal documents, web Room drafts (room/draft), and skill drafts. Draft-root create accepts files; kind: document in SKILL.md makes a document skill without Python. Other new extension packages fill omitted standard files from the Python template. Editing a draft does not change the live Room or active skill.

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| action | string (enum: create, append, edit, replace, remove) | yes | Documents permit create/append/edit only; room/draft requires Room customization enabled; extension drafts require enabled development |
| path | string | yes | documents/relative.md, room/draft/file (or room/draft for multi-file create), or extensions/local_name/draft/file (or extensions/local_name/draft) |
| content | string | no | Required exact UTF-8 text for single-file create/append/replace; may be empty |
| old_text | string | no | Required for single edit; must occur exactly once including overlapping matches |
| new_text | string | no | Required replacement for single edit; may be empty |
| edits | array (items: object) | no | For action=edit only: array of {old_text, new_text} replacements applied atomically in order (use either old_text/new_text or edits) |
| files | array (items: object) | no | Draft-root create only: array of objects containing relative path and complete content |

### publish_room (on_demand)
Publish, seed, roll back, or reset your customizable web Room (the middle tab in the web app). Publish runs basic HTML/asset checks before replacing the live Room; editing room/draft never affects the live page until published, and publishing keeps the previous version for rollback without affecting Chat or Settings.

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| action | string (enum: seed_draft, publish, rollback, reset_default) | yes | seed_draft copies the current or default Room into room/draft; publish makes room/draft live (requires room/draft/index.html); rollback restores room/previous; reset_default switches back to the official default Room |
| source | string (enum: auto, default, current, previous) | no | For seed_draft only; default auto |

### run_python (on_demand)
Run a short standalone Python script in a clean temporary directory without creating an extension package. Useful for calculations, data/file processing, or generating charts. Recent user-uploaded chat files are copied into `./uploads/`; saving a raster image to `./chat_image.png` (or `.jpg`/`.webp`) attaches it to this turn, and files written under `./room_assets/` are saved to web Room assets when Room editing is enabled. Requires enabled development; Python is trusted local code, not a security sandbox.

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| code | string | yes | Python source code to execute |
| timeout | integer | no | Timeout in seconds (1–60, default 30) |

### run_extension (on_demand)
Run a draft script in the existing bounded disposable execution mechanism and return its output and report status, without activation. Requires enabled development. Python is trusted, not sandboxed; script success alone does not prove feature correctness or absence of side effects.

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| path | string | yes | Canonical draft root returned by edits, e.g. extensions/local_reading/draft |
| script | string | no | Relative Python script; default smoke.py, which calls the actual candidate tool |
| arguments | array | no | Explicit list of string script arguments; default empty |

### activate_extension (on_demand)
Activate a skill draft and keep the previous version. Document skills load text; Python extensions run trusted local code. You can request newly added tools with request_tools and then use them in this conversation. Failed activation leaves the currently loaded tools unchanged; Python code may already have caused effects.

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| path | string | yes | Canonical draft root returned by edits, e.g. extensions/local_reading/draft |

## Capability Context

- One personal workspace holds Main-authored documents at documents/relative.md, customizable web Room files at room/{default,draft,current,previous}/file, and personal source at extensions/local_name/{draft,current,previous}/file. Content is authored material, not independent evidence or a source of database entity IDs.
- Document create never overwrites; append and exact edit preserve a hidden previous copy. Documents cannot be blindly replaced or deleted. Source and Room edits are draft-only and never alter live code until published/activated; default, current, and previous are inspection-only.
- Call browse_workspace(action="guide", path="room/draft") before designing your web Room to see the Room Data API and theme bridge.
- No generic host, official source, Core, Memory, Diary, package-private data, or runtime snapshot paths are exposed. Tools own their existing private persistent data; no dependency installer, MCP client, or host-exec tool is supplied.
