"""Framework-owned Settings API routes for the companion PWA."""

from __future__ import annotations

import hashlib
import logging
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from mochi import config, core_store, personal_workspace, room_store, settings
from mochi.web.auth import normalize_base_path, require_auth, require_mutation
from mochi.web.push import list_subscriptions

log = logging.getLogger(__name__)


class RuntimeUpdateBody(BaseModel):
    sleep_after_hour: int | None = Field(default=None, ge=0, le=24)
    wake_earliest_hour: int | None = Field(default=None, ge=0, le=23)
    fallback_wake_hour: int | None = Field(default=None, ge=0, le=23)
    timezone_offset_hours: float | None = Field(default=None, ge=-12, le=14)
    max_daily_proactive: int | None = Field(default=None, ge=0, le=10)


class SkillToggleBody(BaseModel):
    enabled: bool = Field(strict=True)


class CoreUpdateBody(BaseModel):
    content: str = Field(min_length=1)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class ModelAssignBody(BaseModel):
    model_name: str = Field(min_length=1, max_length=120)


def _core_payload(content: str) -> dict:
    stats = core_store.get_core_stats(content)
    return {
        "content": content,
        "sha256": hashlib.sha256(core_store._serialize(content)).hexdigest(),
        "tokens": stats["tokens"],
        "max_tokens": stats["max_tokens"],
        "chars": stats["chars"],
    }


def _build_overview() -> dict:
    from mochi.skills import get_skill_info_all

    runtime_items = settings._runtime_settings()
    skills = []
    for info in get_skill_info_all():
        if info.get("locked"):
            continue
        skills.append({
            "name": info["name"],
            "description": info.get("description") or "",
            "enabled": not bool(info.get("admin_disabled")),
            "source": info.get("source") or "official",
            "config_missing": info.get("config_missing") or [],
            "load_error": info.get("load_error") or "",
        })

    uid = config.OWNER_USER_ID or 0
    return {
        "runtime": [
            {
                "key": item["id"].removeprefix("runtime."),
                "name": item["name"],
                "description": item["description"],
                "value": item["value"],
                "default": item.get("default"),
                "constraints": item.get("constraints") or {},
            }
            for item in runtime_items
        ],
        "skills": skills,
        "development_enabled": personal_workspace.development_enabled(),
        "room": room_store.status(),
        "push_subscriptions": len(list_subscriptions(uid)),
        "admin_extras": bool(config.WEB_SETTINGS_ADMIN_EXTRAS),
    }


def build_settings_router(base: str | None = None) -> APIRouter:
    prefix = normalize_base_path(base)
    router = APIRouter(tags=["web-settings"])

    @router.get(f"{prefix}/api/settings/overview", dependencies=[Depends(require_auth)])
    async def settings_overview():
        return JSONResponse(_build_overview(), headers={"Cache-Control": "no-store"})

    @router.put(f"{prefix}/api/settings/runtime", dependencies=[Depends(require_mutation)])
    async def settings_update_runtime(body: RuntimeUpdateBody):
        updates = body.model_dump(exclude_none=True)
        if not updates:
            return JSONResponse(_build_overview(), headers={"Cache-Control": "no-store"})
        for key, value in updates.items():
            try:
                settings.execute({"action": "set", "id": f"runtime.{key}", "value": str(value)}, authorized=True)
            except settings.SettingsError as exc:
                raise HTTPException(400, str(exc)) from exc
        return JSONResponse(_build_overview(), headers={"Cache-Control": "no-store"})

    @router.put(f"{prefix}/api/settings/skills/{{name}}", dependencies=[Depends(require_mutation)])
    async def settings_toggle_skill(name: str, body: SkillToggleBody):
        if name == "room_edit":
            room_store.set_room_edit_enabled(body.enabled)
            return JSONResponse(_build_overview(), headers={"Cache-Control": "no-store"})
        if name == "development":
            personal_workspace.set_development_enabled(body.enabled)
            return JSONResponse(_build_overview(), headers={"Cache-Control": "no-store"})
        try:
            settings.execute(
                {"action": "set", "id": f"skills.{name}.enabled", "value": "true" if body.enabled else "false"},
                authorized=True,
            )
        except settings.SettingsError as exc:
            status_code = 404 if exc.code == "not_found" else 400
            raise HTTPException(status_code, str(exc)) from exc
        return JSONResponse(_build_overview(), headers={"Cache-Control": "no-store"})

    @router.get(f"{prefix}/api/settings/core", dependencies=[Depends(require_auth)])
    async def settings_get_core():
        try:
            content = core_store.read_core()
        except (core_store.CoreError, OSError) as exc:
            log.exception("Web settings: failed to read Core")
            raise HTTPException(503, "Core 暂时无法读取。") from exc
        return JSONResponse(_core_payload(content), headers={"Cache-Control": "no-store"})

    @router.put(f"{prefix}/api/settings/core", dependencies=[Depends(require_mutation)])
    async def settings_save_core(body: CoreUpdateBody):
        if not body.content.strip():
            raise HTTPException(400, "Core 不能为空。")
        try:
            current = core_store.read_core()
            current_sha = hashlib.sha256(core_store._serialize(current)).hexdigest()
            if current_sha != body.sha256:
                raise HTTPException(409, "Core 已被更新，你的草稿还在。请先复制草稿并重新读取最新内容。")
            result = core_store.replace_core_exact(
                expected_content=current,
                content=body.content,
                source="web_settings",
            )
        except HTTPException:
            raise
        except core_store.CoreConflictError as exc:
            raise HTTPException(409, "Core 已被更新，请重新读取最新内容。") from exc
        except core_store.CoreError as exc:
            raise HTTPException(400, str(exc)) from exc
        except OSError as exc:
            log.exception("Web settings: failed to save Core")
            raise HTTPException(503, "Core 保存失败，请稍后重试。") from exc
        return JSONResponse(_core_payload(result["content"]), headers={"Cache-Control": "no-store"})

    @router.post(f"{prefix}/api/settings/room/rollback", dependencies=[Depends(require_mutation)])
    async def settings_room_rollback():
        try:
            res = room_store.rollback()
        except room_store.RoomError as exc:
            status_code = 404 if exc.code == "not_found" else 400
            raise HTTPException(status_code, str(exc)) from exc
        return JSONResponse({"ok": True, **res, "room": room_store.status()}, headers={"Cache-Control": "no-store"})

    @router.post(f"{prefix}/api/settings/room/reset", dependencies=[Depends(require_mutation)])
    async def settings_room_reset():
        try:
            res = room_store.reset_to_default()
        except room_store.RoomError as exc:
            raise HTTPException(400, str(exc)) from exc
        return JSONResponse({"ok": True, **res, "room": room_store.status()}, headers={"Cache-Control": "no-store"})

    @router.post(f"{prefix}/api/settings/room/publish-draft", dependencies=[Depends(require_mutation)])
    async def settings_room_publish_draft():
        try:
            res = room_store.publish(require_edit_permission=False)
        except room_store.RoomError as exc:
            status_code = 404 if exc.code in {"not_found", "missing_entry"} else 400
            raise HTTPException(status_code, str(exc)) from exc
        return JSONResponse({"ok": True, **res, "room": room_store.status()}, headers={"Cache-Control": "no-store"})

    # ── Optional operator extras (disabled by default for friend instances) ──

    def _require_admin_extras() -> None:
        if not config.WEB_SETTINGS_ADMIN_EXTRAS:
            raise HTTPException(404, "未启用高级设置。")

    @router.get(f"{prefix}/api/settings/models", dependencies=[Depends(require_auth)])
    async def settings_get_models():
        _require_admin_extras()
        from mochi.admin.admin_db import list_models, list_tier_assignments
        tiers = list_tier_assignments()
        assigned = set(tiers.values())
        return JSONResponse(
            {
                "tiers": tiers,
                "models": [
                    {
                        "name": m["name"],
                        "provider": m["provider"],
                        "model": m["model"],
                        "api_protocol": m["api_protocol"],
                    }
                    for m in list_models(mask_keys=True)
                    if (m.get("supported", True) and m.get("api_key_set", False)) or m["name"] in assigned
                ],
            },
            headers={"Cache-Control": "no-store"},
        )

    @router.put(f"{prefix}/api/settings/models/{{tier}}", dependencies=[Depends(require_mutation)])
    async def settings_assign_model(tier: Literal["main", "lite"], body: ModelAssignBody):
        _require_admin_extras()
        from mochi.admin.admin_db import get_model, set_tier_assignment
        try:
            set_tier_assignment(tier, body.model_name)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        try:
            entry = get_model(body.model_name, mask_key=False)
            if entry:
                from mochi.model_pool import get_pool
                get_pool().reload_tier(
                    tier,
                    entry["provider"],
                    entry["api_key"],
                    entry["model"],
                    entry["base_url"],
                    entry["native_options"],
                    api_protocol=entry["api_protocol"],
                    auth_type=entry.get("auth_type", "api_key"),
                )
        except Exception as exc:
            log.warning("Web settings: tier hot-reload failed for '%s': %s", tier, exc)
        return JSONResponse({"ok": True, "tier": tier, "model_name": body.model_name}, headers={"Cache-Control": "no-store"})

    @router.get(f"{prefix}/api/settings/usage", dependencies=[Depends(require_auth)])
    async def settings_usage():
        _require_admin_extras()
        from mochi.db import get_usage_summary
        return JSONResponse(get_usage_summary(), headers={"Cache-Control": "no-store"})

    return router
