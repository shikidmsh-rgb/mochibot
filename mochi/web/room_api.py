"""Room hosting and Room Data API routes for Mochi's customizable middle tab."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
import json
import logging
import re
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
import httpx
from pydantic import BaseModel, Field

from mochi import config, mochi_files_store, room_store
from mochi.db import get_disabled_skills
from mochi.diary import diary
from mochi.skills.habit.logic import describe_frequency, parse_frequency
from mochi.skills.habit.queries import (
    get_habit_stats,
    list_habits,
    mutate_habit,
    record_habit_progress,
    undo_latest_habit_checkin,
)
from mochi.skills.reminder.queries import _as_utc, get_active_reminders, reminder_deadline
from mochi.skills.todo.queries import create_todo, delete_todo, get_todos, set_todo_done
from mochi.skills.weather.observer import WeatherObserver
from mochi.web.auth import normalize_base_path, require_auth, require_mutation

log = logging.getLogger(__name__)

_weather_lock = asyncio.Lock()
_weather_cache: dict[str, Any] = {}
_weather_read_at: str | None = None
_weather_expires: float = 0.0
_weather_error: str | None = None
_weather_observer = WeatherObserver()

_HEAD_RE = re.compile(r"(<head\b[^>]*>)", re.IGNORECASE)


def _owner_id() -> int:
    return config.OWNER_USER_ID or 0


def _inject_room_bootstrap(html_text: str, *, base: str, mode: str) -> str:
    """Inject window.MOCHI_ROOM config so both default and Agent-authored rooms work at any BASE_PATH."""
    payload = json.dumps(
        {
            "basePath": base,
            "roomBase": f"{base}/room",
            "apiBase": f"{base}/api/room",
            "assetsBase": f"{base}/room/assets",
            "mode": mode,
            "appName": config.WEB_APP_NAME or "Mochi",
            "headerName": "X-Mochi-Web",
            "headerValue": "1",
        },
        ensure_ascii=False,
    ).replace("</", "<\\/")
    snippet = f"<script>window.MOCHI_ROOM={payload};</script>"
    if _HEAD_RE.search(html_text):
        return _HEAD_RE.sub(lambda m: m.group(1) + "\n  " + snippet, html_text, count=1)
    return snippet + "\n" + html_text


def _habit_view(habit: dict, now: datetime) -> dict:
    today = config.logical_today(now)
    parsed = parse_frequency(habit["frequency"])
    if not parsed or parsed[1] < 1:
        raise HTTPException(409, f"习惯 #{habit['id']} 的频率配置无效，请在聊天中让 Mochi 修正。")
    cycle, target = parsed
    period = today if cycle == "daily" else now.strftime("%G-W%V")
    return {
        "id": habit["id"],
        "name": habit["name"],
        "cycle": cycle,
        "frequency": habit["frequency"],
        "schedule": describe_frequency(habit["frequency"]),
        "context": habit.get("context") or "",
        "category": habit.get("category") or "",
        "importance": habit.get("importance") or "normal",
        "period": period,
        "target": target,
        "done": get_habit_stats(habit["id"], [period]).get(period, 0),
        "paused": bool(habit.get("paused_until") and habit["paused_until"] >= today),
    }


def _enabled_life_skills(disabled: set[str]) -> list[str]:
    candidates = ("habit", "todo", "reminder", "weather", "meal", "workspace", "personal_workspace")
    return [name for name in candidates if name not in disabled]


def _build_overview() -> dict:
    uid = _owner_id()
    now = datetime.now(config.TZ)
    today = config.logical_today(now)
    disabled = set(get_disabled_skills())

    habits = []
    if "habit" not in disabled:
        for h in list_habits(uid):
            try:
                habits.append(_habit_view(h, now))
            except HTTPException:
                continue

    todos = [] if "todo" in disabled else get_todos(uid)

    reminders = []
    if "reminder" not in disabled:
        for row in get_active_reminders(uid):
            try:
                if reminder_deadline(row["remind_at"]) <= now:
                    continue
                at_utc = _as_utc(row["remind_at"])
                reminders.append({
                    "id": row["id"],
                    "kind": row["kind"],
                    "text": row["context"] if row["kind"] == "self" else row["message"],
                    "at": at_utc.astimezone(config.TZ).isoformat() if at_utc else row["remind_at"],
                    "recurrence": row["recurrence"],
                })
            except ValueError:
                continue

    meals_today = []
    if "meal" not in disabled:
        try:
            from mochi.skills.meal.queries import query_health_log
            meals_today = query_health_log(uid, types=["meal"], date=today, limit=20)
        except Exception:
            meals_today = []

    return {
        "date": today,
        "read_at": now.isoformat(),
        "enabled_skills": _enabled_life_skills(disabled),
        "habits": habits,
        "todos": todos,
        "reminders": reminders,
        "meals_today": meals_today,
    }


class ProgressBody(BaseModel):
    date: date
    period: str = Field(min_length=1, max_length=16)


class TargetBody(ProgressBody):
    target: int = Field(ge=1, le=99, strict=True)


class TodoCreateBody(BaseModel):
    task: str = Field(min_length=1, max_length=200)
    nudge_date: date | None = None


class TodoStateBody(BaseModel):
    done: bool = Field(strict=True)


def _editable_habit(habit_id: int, body: ProgressBody) -> dict:
    uid = _owner_id()
    now = datetime.now(config.TZ)
    today = config.logical_today(now)
    if body.date.isoformat() != today:
        raise HTTPException(409, "已经是新的一天了，请刷新后再记录。")
    if "habit" in get_disabled_skills():
        raise HTTPException(409, "习惯功能未开启。")
    habit = next((item for item in list_habits(uid) if item["id"] == habit_id), None)
    if habit is None:
        raise HTTPException(404, "找不到这项习惯。")
    current = _habit_view(habit, now)
    if body.period != current["period"]:
        raise HTTPException(409, "记录周期已变更，请刷新后重试。")
    if current["paused"]:
        raise HTTPException(409, "这项习惯正在暂停中，恢复后再记录。")
    return current


def build_room_router(base: str | None = None) -> APIRouter:
    prefix = normalize_base_path(base)
    router = APIRouter(tags=["web-room"])

    # ── Room hosted page & assets (mounted inside middle-tab iframe) ─────────

    @router.get(f"{prefix}/room", response_class=HTMLResponse, dependencies=[Depends(require_auth)])
    @router.get(f"{prefix}/room/", response_class=HTMLResponse, dependencies=[Depends(require_auth)])
    async def room_index():
        try:
            mode, target, _ = room_store.resolve_served_file("index.html")
            raw = target.read_text(encoding="utf-8")
        except room_store.RoomError as exc:
            raise HTTPException(404, str(exc)) from exc
        injected = _inject_room_bootstrap(raw, base=prefix, mode=mode)
        return HTMLResponse(injected, headers={"Cache-Control": "no-store"})

    @router.get(f"{prefix}/room/assets/{{asset_path:path}}", dependencies=[Depends(require_auth)])
    async def room_asset(asset_path: str):
        try:
            target, mime = room_store.resolve_asset_file(asset_path)
        except room_store.RoomError as exc:
            raise HTTPException(404, str(exc)) from exc
        return FileResponse(target, media_type=mime, headers={"Cache-Control": "private, no-cache"})

    @router.get(f"{prefix}/room/{{file_path:path}}", dependencies=[Depends(require_auth)])
    async def room_file(file_path: str):
        try:
            mode, target, mime = room_store.resolve_served_file(file_path)
        except room_store.RoomError as exc:
            raise HTTPException(404, str(exc)) from exc
        if target.suffix.lower() in {".html", ".htm"}:
            injected = _inject_room_bootstrap(target.read_text(encoding="utf-8"), base=prefix, mode=mode)
            return HTMLResponse(injected, headers={"Cache-Control": "no-store"})
        return FileResponse(target, media_type=mime, headers={"Cache-Control": "no-store"})

    # ── Room Data API ────────────────────────────────────────────────────────

    @router.get(f"{prefix}/api/room/meta", dependencies=[Depends(require_auth)])
    async def room_meta():
        now = datetime.now(config.TZ)
        disabled = set(get_disabled_skills())
        return JSONResponse(
            {
                **room_store.status(),
                "app_name": config.WEB_APP_NAME or "Mochi",
                "logical_today": config.logical_today(now),
                "now": now.isoformat(),
                "enabled_skills": _enabled_life_skills(disabled),
            },
            headers={"Cache-Control": "no-store"},
        )

    @router.get(f"{prefix}/api/room/overview", dependencies=[Depends(require_auth)])
    async def room_overview():
        return JSONResponse(_build_overview(), headers={"Cache-Control": "no-store"})

    @router.post(f"{prefix}/api/room/habits/{{habit_id}}/progress", dependencies=[Depends(require_mutation)])
    async def room_habit_progress(habit_id: int, body: ProgressBody):
        current = _editable_habit(habit_id, body)
        try:
            record_habit_progress(habit_id, _owner_id(), current["period"], count=1)
        except LookupError:
            raise HTTPException(409, "这项习惯已变更，请刷新。") from None
        return JSONResponse(_build_overview(), headers={"Cache-Control": "no-store"})

    @router.post(f"{prefix}/api/room/habits/{{habit_id}}/undo", dependencies=[Depends(require_mutation)])
    async def room_habit_undo(habit_id: int, body: ProgressBody):
        current = _editable_habit(habit_id, body)
        try:
            remaining = undo_latest_habit_checkin(habit_id, _owner_id(), current["period"])
        except LookupError:
            raise HTTPException(409, "这项习惯已变更，请刷新。") from None
        if remaining is None:
            raise HTTPException(409, "当前周期没有可撤回的记录。")
        return JSONResponse(_build_overview(), headers={"Cache-Control": "no-store"})

    @router.put(f"{prefix}/api/room/habits/{{habit_id}}/target", dependencies=[Depends(require_mutation)])
    async def room_habit_target(habit_id: int, body: TargetBody):
        current = _editable_habit(habit_id, body)
        new_freq = current["frequency"].rsplit(":", 1)[0] + f":{body.target}"
        if mutate_habit(_owner_id(), habit_id, frequency=new_freq) == "not_found":
            raise HTTPException(409, "这项习惯已变更，请刷新。")
        return JSONResponse(_build_overview(), headers={"Cache-Control": "no-store"})

    @router.post(f"{prefix}/api/room/todos", dependencies=[Depends(require_mutation)])
    async def room_create_todo(body: TodoCreateBody):
        if "todo" in get_disabled_skills():
            raise HTTPException(409, "待办功能未开启。")
        task = body.task.strip()
        if not task:
            raise HTTPException(400, "待办内容不能为空。")
        nudge = body.nudge_date.isoformat() if body.nudge_date else None
        tid = create_todo(_owner_id(), task, nudge_date=nudge)
        return JSONResponse({"id": tid, **_build_overview()}, headers={"Cache-Control": "no-store"})

    @router.put(f"{prefix}/api/room/todos/{{todo_id}}", dependencies=[Depends(require_mutation)])
    async def room_update_todo(todo_id: int, body: TodoStateBody):
        if "todo" in get_disabled_skills():
            raise HTTPException(409, "待办功能未开启。")
        if set_todo_done(_owner_id(), todo_id, body.done) == "not_found":
            raise HTTPException(404, "找不到这条待办。")
        return JSONResponse(_build_overview(), headers={"Cache-Control": "no-store"})

    @router.delete(f"{prefix}/api/room/todos/{{todo_id}}", dependencies=[Depends(require_mutation)])
    async def room_delete_todo(todo_id: int):
        if "todo" in get_disabled_skills():
            raise HTTPException(409, "待办功能未开启。")
        if not delete_todo(_owner_id(), todo_id):
            raise HTTPException(404, "找不到这条待办。")
        return JSONResponse(_build_overview(), headers={"Cache-Control": "no-store"})

    @router.get(f"{prefix}/api/room/weather", dependencies=[Depends(require_auth)])
    async def room_weather():
        global _weather_cache, _weather_read_at, _weather_expires, _weather_error
        if "weather" in get_disabled_skills():
            return JSONResponse({"data": None, "read_at": None, "error": "天气功能未开启。"}, headers={"Cache-Control": "no-store"})
        async with _weather_lock:
            if time.monotonic() >= _weather_expires:
                try:
                    result = await _weather_observer.observe()
                    if not result:
                        _weather_cache = {}
                        _weather_read_at = None
                        _weather_error = None
                        _weather_expires = time.monotonic() + min(config.WEB_WEATHER_TTL_SECONDS, 120)
                    else:
                        _weather_cache = result
                        _weather_read_at = datetime.now(config.TZ).isoformat()
                        _weather_error = None
                        _weather_expires = time.monotonic() + max(60, config.WEB_WEATHER_TTL_SECONDS)
                except (httpx.HTTPError, ValueError, KeyError, TypeError, OSError):
                    log.warning("Room weather refresh failed", exc_info=True)
                    _weather_error = "天气暂时没读到"
                    _weather_expires = time.monotonic() + min(config.WEB_WEATHER_TTL_SECONDS, 60)
        return JSONResponse(
            {"data": _weather_cache or None, "read_at": _weather_read_at, "error": _weather_error},
            headers={"Cache-Control": "no-store"},
        )

    @router.get(f"{prefix}/api/room/diary", dependencies=[Depends(require_auth)])
    async def room_diary(days: int = Query(default=0, ge=0, le=90)):
        window = days if days > 0 else max(1, min(90, config.WEB_DIARY_DAYS))
        today = date.fromisoformat(config.logical_today())
        start = today - timedelta(days=window - 1)
        blocks: dict[str, str] = {}
        months = {(start + timedelta(days=i)).strftime("%Y-%m") for i in range(window)}
        for month in sorted(months):
            archive_path = diary.path.parent / "diary_archive" / f"{month}.md"
            if archive_path.is_file():
                blocks.update(diary._archive_blocks(archive_path.read_text(encoding="utf-8")))
        if diary.path.is_file():
            raw = diary.path.read_text(encoding="utf-8")
            if raw.strip():
                blocks[diary._header_date(raw)] = raw
        entries = []
        for day, raw in sorted(blocks.items(), reverse=True):
            if not start.isoformat() <= day <= today.isoformat():
                continue
            begin, end = diary._section_span(raw, "今日日記")
            content = raw[begin:end].strip()
            if content:
                entries.append({"date": day, "content": content})
        return JSONResponse({"entries": entries, "days": window}, headers={"Cache-Control": "no-store"})

    @router.get(f"{prefix}/api/room/documents", dependencies=[Depends(require_auth)])
    async def room_documents():
        try:
            payload = mochi_files_store.list_files(limit=100)
        except Exception as exc:
            raise HTTPException(503, f"无法读取书桌文档：{exc}") from exc
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @router.get(f"{prefix}/api/room/documents/read", dependencies=[Depends(require_auth)])
    async def room_read_document(path: str = Query(min_length=1, max_length=240)):
        try:
            payload = mochi_files_store.read_file(path, limit=mochi_files_store.MAX_READ_CHARS)
        except mochi_files_store.FileMissingError as exc:
            raise HTTPException(404, "找不到这份文档。") from exc
        except mochi_files_store.MochiFilesError as exc:
            raise HTTPException(400, str(exc)) from exc
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @router.get(f"{prefix}/api/room/state", dependencies=[Depends(require_auth)])
    async def room_get_state():
        return JSONResponse({"state": room_store.read_state()}, headers={"Cache-Control": "no-store"})

    @router.put(f"{prefix}/api/room/state", dependencies=[Depends(require_mutation)])
    async def room_put_state(body: dict[str, Any]):
        try:
            saved = room_store.write_state(body)
        except room_store.RoomError as exc:
            raise HTTPException(400, str(exc)) from exc
        return JSONResponse({"state": saved}, headers={"Cache-Control": "no-store"})

    @router.patch(f"{prefix}/api/room/state", dependencies=[Depends(require_mutation)])
    async def room_patch_state(body: dict[str, Any]):
        try:
            saved = room_store.patch_state(body)
        except room_store.RoomError as exc:
            raise HTTPException(400, str(exc)) from exc
        return JSONResponse({"state": saved}, headers={"Cache-Control": "no-store"})

    return router
