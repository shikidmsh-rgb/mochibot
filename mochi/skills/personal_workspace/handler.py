"""Main-only personal authoring with distinct text, execution, and activation effects."""

from __future__ import annotations

import asyncio
from copy import deepcopy
import json
from pathlib import Path

from mochi import mochi_files_store as documents
from mochi import personal_workspace as workspace
from mochi import room_store
from mochi.extensions import loader, runner, store, template
from mochi.skills.base import Skill, SkillContext, SkillResult

_GUIDE = Path(__file__).resolve().parents[3] / "docs" / "extensions.md"
_ROOM_GUIDE = Path(__file__).resolve().parents[3] / "docs" / "room.md"
_TOOLS = {"browse_workspace", "edit_workspace", "publish_room", "run_python", "run_extension", "activate_extension"}


def _text(args: dict, key: str, *, empty: bool = False) -> str:
    value = args.get(key)
    if not isinstance(value, str) or (not empty and not value):
        raise documents.InvalidArgumentsError(f"{key} must be {'a string' if empty else 'a nonempty string'}")
    return value


def _only(args: dict, allowed: set[str]) -> None:
    if set(args) - allowed:
        raise documents.InvalidArgumentsError("Unsupported properties for this operation")


def _json(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _failure(exc: Exception, *, unknown: bool = False) -> SkillResult:
    code = getattr(exc, "code", "invalid_workspace_operation")
    return SkillResult(
        output=_json({"ok": False, "error": code, "message": str(exc)}),
        success=False, error_code=code, retryable=getattr(exc, "retryable", False),
        summary=f"Personal workspace operation failed: code={code}.",
        state_changed=bool(getattr(exc, "state_changed", False)),
        state_change_unknown=unknown or bool(getattr(exc, "state_change_unknown", False)),
    )


class PersonalWorkspaceSkill(Skill):
    def get_tools(self) -> list[dict]:
        definitions = deepcopy(super().get_tools())
        for definition in definitions:
            parameters = definition["function"]["parameters"]
            parameters["additionalProperties"] = False
            props = parameters["properties"]
            if "path" in props:
                props["path"].update({"minLength": 1, "maxLength": 500})
            if "offset" in props:
                props["offset"]["minimum"] = 0
                props["limit"].update({"minimum": 1, "maximum": workspace.MAX_READ_CHARS})
                props["query"].update({"minLength": 1, "maxLength": documents.MAX_SEARCH_QUERY_CHARS})
                props["paths"].update({
                    "minItems": 1, "maxItems": workspace.MAX_READ_FILES,
                    "items": {"type": "string", "minLength": 1, "maxLength": 500},
                })
            if "files" in props:
                props["files"].update({
                    "maxItems": store.MAX_PACKAGE_FILES,
                    "items": {
                        "type": "object", "additionalProperties": False,
                        "required": ["path", "content"],
                        "properties": {
                            "path": {"type": "string", "minLength": 1, "maxLength": 240},
                            "content": {"type": "string", "maxLength": store.MAX_FILE_BYTES},
                        },
                    },
                })
                props["old_text"]["minLength"] = 1
                if "edits" in props:
                    props["edits"].update({
                        "minItems": 1, "maxItems": 20,
                        "items": {
                            "type": "object", "additionalProperties": False,
                            "required": ["old_text", "new_text"],
                            "properties": {
                                "old_text": {"type": "string", "minLength": 1},
                                "new_text": {"type": "string"},
                            },
                        },
                    })
            if "code" in props:
                props["code"].update({"minLength": 1, "maxLength": store.MAX_FILE_BYTES})
                if "timeout" in props:
                    props["timeout"].update({"minimum": 1, "maximum": runner.MAX_TIMEOUT})
            if "arguments" in props:
                props["arguments"]["items"] = {"type": "string"}
                props["script"].update({"minLength": 1, "maxLength": 240})
        return definitions

    def available_tools(self) -> list[dict]:
        tools = self.get_tools()
        development = workspace.development_enabled()
        room_edit = room_store.room_edit_enabled()
        hidden = set()
        if not development:
            hidden.update({"run_python", "run_extension", "activate_extension"})
        if not (room_edit and workspace.file_scope_available("room", write=True)):
            hidden.add("publish_room")
        if not any(workspace.file_scope_available(kind) for kind in ("documents", "extensions", "room")):
            hidden.add("browse_workspace")
        if not (
            workspace.file_scope_available("documents", write=True)
            or (development and workspace.file_scope_available("extensions", write=True))
            or (room_edit and workspace.file_scope_available("room", write=True))
        ):
            hidden.add("edit_workspace")
        return [
            tool for tool in tools
            if tool["function"]["name"] not in hidden
        ]

    def _browse(self, args: dict) -> dict:
        action = _text(args, "action")
        allowed = {
            "list": {"action", "path", "offset", "limit"},
            "search": {"action", "path", "query", "offset", "limit"},
            "read": {"action", "path", "paths", "offset", "limit"},
            "guide": {"action", "path"},
            "report": {"action", "path"},
        }
        if action not in allowed:
            raise documents.InvalidArgumentsError("action must be list, search, read, guide, or report")
        _only(args, allowed[action])
        if "path" in args:
            _text(args, "path")
        offset = args.get("offset", 0)
        if action == "list":
            return workspace.list_workspace(args.get("path"), offset=offset, limit=args.get("limit", 100))
        if action == "search":
            return workspace.search_workspace(
                _text(args, "path"), _text(args, "query"), offset=offset, limit=args.get("limit", 20),
            )
        if action == "read":
            if ("path" in args) == ("paths" in args):
                raise documents.InvalidArgumentsError("read requires exactly one of path or paths")
            return workspace.read_workspace(
                [args["path"]] if "path" in args else args["paths"],
                offset=offset, limit=args.get("limit", workspace.MAX_READ_CHARS),
            )
        if action == "guide" and args.get("path") in {"room", "room/draft", "room/default"}:
            workspace.require_file_scope("room")
            return {
                "action": "guide",
                "scope": "room",
                "guide": _ROOM_GUIDE.read_text(encoding="utf-8"),
                "draft_path": "room/draft",
                "room": room_store.status(),
            }
        target = workspace.draft_address(
            args.get("path", "extensions/local_example/draft") if action == "guide" else _text(args, "path"),
        )
        workspace.require_file_scope("extensions")
        if action == "guide":
            return {
                "action": "guide", "guide": _GUIDE.read_text(encoding="utf-8"),
                "draft_path": target.draft_path, "template": template.files(target.name),
                "document_template": template.document_files(target.name),
                "run_script": "smoke.py", "development_enabled": workspace.development_enabled(),
                "supported_mod_apis": list(loader.SUPPORTED_MOD_APIS),
            }
        return {"action": "report", "draft_path": target.draft_path, **runner.read_last_run(target.name)}

    def _edit(self, args: dict) -> dict:
        action = _text(args, "action")
        allowed = {
            "create": {"action", "path", "content", "files"},
            "append": {"action", "path", "content"},
            "edit": {"action", "path", "old_text", "new_text", "edits"},
            "replace": {"action", "path", "content"},
            "remove": {"action", "path"},
        }
        if action not in allowed:
            raise documents.InvalidArgumentsError("action must be create, append, edit, replace, or remove")
        _only(args, allowed[action])
        path = _text(args, "path")
        target = workspace.address(path)
        if action == "edit":
            has_single = "old_text" in args or "new_text" in args
            has_batch = "edits" in args
            if has_single == has_batch:
                raise documents.InvalidArgumentsError("edit requires either old_text/new_text or edits (not both)")
            if has_single:
                _text(args, "old_text")
                _text(args, "new_text", empty=True)
        elif action in {"append", "replace"} or (
            action == "create" and (target.kind == "documents" or target.relative)
        ):
            _text(args, "content", empty=True)
        return workspace.edit_workspace(action, path, args)

    def _publish_room(self, args: dict) -> dict:
        action = _text(args, "action")
        allowed = {
            "seed_draft": {"action", "source"},
            "publish": {"action"},
            "rollback": {"action"},
            "reset_default": {"action"},
        }
        if action not in allowed:
            raise documents.InvalidArgumentsError("action must be seed_draft, publish, rollback, or reset_default")
        _only(args, allowed[action])
        workspace.require_file_scope("room", write=True)
        room_store.require_room_edit()
        if action == "seed_draft":
            source = _text(args, "source") if "source" in args else "auto"
            return room_store.seed_draft(source=source)
        if action == "publish":
            return room_store.publish()
        if action == "rollback":
            return room_store.rollback()
        return room_store.reset_to_default()

    async def execute(self, context: SkillContext) -> SkillResult:
        if context.actor != "main" or context.trigger != "tool_call":
            return _failure(store.ExtensionError("main_only", "Personal workspace is available only to Main tool calls."))
        if context.tool_name not in _TOOLS:
            return _failure(store.ExtensionError("unknown_tool", "Unknown personal workspace tool."))
        if not isinstance(context.args, dict):
            return _failure(documents.InvalidArgumentsError("arguments must be an object"))
        args, tool = context.args, context.tool_name
        try:
            if tool == "browse_workspace":
                payload = await asyncio.to_thread(self._browse, args)
            elif tool == "edit_workspace":
                payload = await asyncio.to_thread(self._edit, args)
            elif tool == "publish_room":
                payload = await asyncio.to_thread(self._publish_room, args)
            elif tool == "run_python":
                _only(args, {"code", "timeout"})
                workspace.require_development()
                code = _text(args, "code")
                timeout = args.get("timeout", 30)
                if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
                    raise documents.InvalidArgumentsError("timeout must be a number between 1 and 60")
                uploads = []
                try:
                    from mochi.web import media as web_media
                    uploads = await asyncio.to_thread(
                        web_media.list_recent_user_uploads, context.user_id, limit=6,
                    )
                except Exception:
                    uploads = []
                collect_assets = bool(
                    room_store.room_edit_enabled() and workspace.file_scope_available("room", write=True)
                )
                report, img_bytes = await runner.run_python(
                    code, timeout=float(timeout), uploads=uploads, collect_room_assets=collect_assets,
                )
                attached_image = None
                if img_bytes:
                    try:
                        from mochi.transport import ImageAttachment
                        attached_image = ImageAttachment.from_bytes(img_bytes)
                    except ValueError as exc:
                        report["chat_image_error"] = str(exc)
                success = bool(report["success"])
                return SkillResult(
                    output=_json(report),
                    success=success,
                    error_code="" if success else ("python_timeout" if report.get("timed_out") else "python_run_failed"),
                    retryable=False if not success else None,
                    summary=(
                        f"Standalone Python script {'completed' if success else 'failed'} "
                        f"(exit_code={report.get('exit_code')})."
                    ),
                    state_changed=bool(report.get("saved_room_assets")),
                    image=attached_image,
                )
            else:
                _only(args, {"path", "script", "arguments"} if tool == "run_extension" else {"path"})
                target = workspace.draft_address(_text(args, "path"))
                workspace.require_development()
                if tool == "run_extension":
                    if "script" in args:
                        _text(args, "script")
                    if "arguments" in args and (
                        not isinstance(args["arguments"], list)
                        or any(not isinstance(item, str) or "\x00" in item for item in args["arguments"])
                    ):
                        raise documents.InvalidArgumentsError("arguments must be an array of strings without NUL")
                    payload = await runner.run_extension(
                        target.name, script=args.get("script", "smoke.py"), arguments=args.get("arguments"),
                    )
                    payload["draft_path"] = target.draft_path
                    success = bool(payload["success"] and payload.get("report_saved"))
                    return SkillResult(
                        output=_json(payload), success=success,
                        error_code="" if success else (
                            "extension_timeout" if payload.get("timed_out")
                            else "run_report_failed" if not payload.get("report_saved")
                            else "extension_run_failed"
                        ),
                        retryable=False if not success else None,
                        summary=(
                            f"Personal extension script {'completed' if payload['success'] else 'failed'}; "
                            f"run report {'saved' if payload.get('report_saved') else 'not saved'}; "
                            "this does not activate the extension."
                        ),
                        entity_refs=[f"extension:{target.name}"],
                        state_changed=bool(payload.get("report_saved")),
                        state_change_unknown=bool(payload.get("state_change_unknown")),
                    )
                from mochi.skills import activate_extension

                payload = {**activate_extension(target.name), "draft_path": target.draft_path}
        except (OSError, ValueError) as exc:
            return _failure(
                exc,
                unknown=tool == "edit_workspace" and isinstance(exc, documents.StorageIOError),
            )
        action = payload.get("action", "activate")
        return SkillResult(
            output=_json(payload),
            summary=f"Personal workspace {tool}: {action} completed.",
            entity_refs=[f"extension:{payload['name']}"] if payload.get("name") else [],
            state_changed=tool != "browse_workspace" and bool(payload.get("state_changed", True)),
            state_change_unknown=bool(payload.get("state_change_unknown")),
            content_source="agent_authored_document" if tool == "browse_workspace" else "",
        )
