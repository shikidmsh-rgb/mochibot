"""Standalone FastAPI server for the built-in 3-tab MochiBot Companion PWA.

Runs on its own loopback port (``WEB_BIND:WEB_PORT``), isolated from the
operator Admin Portal so friend/public reverse proxies only expose ``WEB_BASE_PATH``.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
import logging
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, File, HTTPException, Query, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field

from mochi import config, room_store
from mochi.db import _connect
from mochi.transport.utils import clean_reply_markers, split_bubbles
from mochi.transport.web import get_web_transport
from mochi.web import auth, media as web_media, push as web_push
from mochi.web.room_api import build_room_router
from mochi.web.settings_api import build_settings_router

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"

_ASSET_MIME: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".svg": "image/svg+xml; charset=utf-8",
    ".ico": "image/x-icon",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
}


class LoginBody(BaseModel):
    password: str = Field(default="", max_length=256)
    pin: str = Field(default="", max_length=32)


class MagicLoginBody(BaseModel):
    token: str = Field(min_length=20, max_length=256)


class ChatMessageBody(BaseModel):
    text: str = Field(default="", max_length=32000)
    media_id: str | None = Field(default=None, max_length=128)
    file_id: str | None = Field(default=None, max_length=128)
    client_msg_id: str | None = Field(default=None, max_length=128)
    client_id: str | None = Field(default=None, max_length=128)


class PushKeysBody(BaseModel):
    p256dh: str = Field(min_length=20, max_length=256)
    auth: str = Field(min_length=10, max_length=128)


class PushSubscribeBody(BaseModel):
    endpoint: str = Field(min_length=12, max_length=2048)
    keys: PushKeysBody
    label: str = Field(default="", max_length=80)


class PushUnsubscribeBody(BaseModel):
    endpoint: str = Field(min_length=12, max_length=2048)


class PushTestBody(BaseModel):
    endpoint: str | None = Field(default=None, max_length=2048)
    delay_seconds: int = Field(default=0, ge=0, le=15)


def _owner_id() -> int:
    return config.OWNER_USER_ID or 0


def _device_label_from_ua(ua: str) -> str:
    low = (ua or "").lower()
    if "iphone" in low:
        return "iPhone PWA"
    if "ipad" in low:
        return "iPad PWA"
    if "android" in low:
        return "Android"
    if "macintosh" in low or "mac os" in low:
        return "Mac 浏览器"
    if "windows" in low:
        return "Windows 浏览器"
    return "Web 设备"


def _query_messages(
    *,
    user_id: int,
    base: str,
    limit: int = 40,
    before_id: int | None = None,
    after_id: int | None = None,
) -> dict:
    clamped = max(1, min(200, limit))
    conn = _connect()
    try:
        clauses = ["user_id = ?", "role IN ('user', 'assistant')"]
        params: list = [user_id]
        if before_id is not None:
            clauses.append("id < ?")
            params.append(before_id)
        if after_id is not None:
            clauses.append("id > ?")
            params.append(after_id)
        where_sql = " AND ".join(clauses)

        if after_id is not None and before_id is None:
            rows = conn.execute(
                f"SELECT id, role, content, created_at, turn_id "
                f"FROM messages WHERE {where_sql} ORDER BY id ASC LIMIT ?",
                (*params, clamped + 1),
            ).fetchall()
            has_more = len(rows) > clamped
            rows = rows[:clamped]
        else:
            rows = conn.execute(
                f"SELECT id, role, content, created_at, turn_id "
                f"FROM messages WHERE {where_sql} ORDER BY id DESC LIMIT ?",
                (*params, clamped + 1),
            ).fetchall()
            has_more = len(rows) > clamped
            rows = list(reversed(rows[:clamped]))

        latest_row = conn.execute(
            "SELECT MAX(id) AS latest_id FROM messages WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        latest_id = latest_row["latest_id"] if latest_row else None
    finally:
        conn.close()

    turn_ids = [r["turn_id"] for r in rows if r["turn_id"]]
    media_map = web_media.list_media_for_turns(user_id, turn_ids)

    items = []
    for r in rows:
        raw_content = r["content"] or ""
        role = r["role"]
        cleaned = clean_reply_markers(raw_content) if role == "assistant" else raw_content
        attached = [
            {
                "media_id": m["media_id"],
                "kind": m["kind"],
                "filename": m["filename"],
                "mime_type": m["mime_type"],
                "url": f"{base}/api/chat/media/{m['media_id']}",
            }
            for m in media_map.get((r["turn_id"] or "", role), [])
        ]
        if role == "assistant" and not cleaned.strip() and not attached:
            continue
        item = {
            "id": r["id"],
            "role": role,
            "content": cleaned,
            "created_at": r["created_at"],
            "turn_id": r["turn_id"],
            "media": attached,
        }
        if role == "assistant" and cleaned.strip():
            item["bubbles"] = split_bubbles(
                cleaned,
                max_bubbles=config.TG_BUBBLE_MAX,
                delimiter=config.TG_BUBBLE_DELIMITER,
                min_chars=config.TG_BUBBLE_MIN_CHARS,
            )
        items.append(item)

    return {
        "messages": items,
        "has_more": has_more,
        "latest_id": latest_id,
    }


def _resolve_icon_file(filename: str) -> Path | None:
    """Prefer per-instance custom icon in ``data/room/assets/`` over built-in static assets."""
    if filename in {"icon-180.png", "icon-192.png", "icon-512.png"}:
        try:
            custom, _ = room_store.resolve_asset_file(filename)
            return custom
        except room_store.RoomError:
            pass
    builtin = (STATIC_DIR / "assets" / filename).resolve()
    return builtin if builtin.is_file() else None


def _icon_version_suffix() -> str:
    """Return a cache-busting query string when a custom icon exists in ``data/room/assets/``."""
    mtimes = []
    for name in ("icon-180.png", "icon-192.png", "icon-512.png"):
        try:
            custom, _ = room_store.resolve_asset_file(name)
            mtimes.append(int(custom.stat().st_mtime))
        except room_store.RoomError:
            continue
    return f"?v={max(mtimes)}" if mtimes else ""


def _render_shell_html(base: str) -> str:
    html_path = STATIC_DIR / "index.html"
    raw = html_path.read_text(encoding="utf-8")
    boot = json.dumps(
        {
            "basePath": base,
            "appName": config.WEB_APP_NAME or "Mochi",
            "authMode": auth.auth_mode(),
            "adminExtras": bool(config.WEB_SETTINGS_ADMIN_EXTRAS),
        },
        ensure_ascii=False,
    ).replace("</", "<\\/")
    v = _icon_version_suffix()
    rendered = (
        raw
        .replace("__BASE_PATH__", base)
        .replace("__APP_NAME__", config.WEB_APP_NAME or "Mochi")
        .replace("__BOOT_JSON__", boot)
    )
    if v:
        for name in ("icon-180.png", "icon-192.png", "icon-512.png"):
            rendered = rendered.replace(f"/assets/{name}", f"/assets/{name}{v}")
    return rendered


def _render_sw_js(base: str) -> str:
    sw_path = STATIC_DIR / "sw.js"
    raw = sw_path.read_text(encoding="utf-8")
    v = _icon_version_suffix()
    rendered = (
        raw
        .replace("__BASE_PATH__", base)
        .replace("__APP_NAME__", config.WEB_APP_NAME or "Mochi")
    )
    if v:
        rendered = rendered.replace("/assets/icon-192.png", f"/assets/icon-192.png{v}")
    return rendered


def create_web_app(base_path: str | None = None) -> FastAPI:
    base = auth.normalize_base_path(base_path)
    app = FastAPI(title="MochiBot Companion", docs_url=None, redoc_url=None, openapi_url=None)

    room_prefix = f"{base}/room"

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        path = request.url.path
        if path == room_prefix or path.startswith(room_prefix + "/"):
            response.headers["X-Frame-Options"] = "SAMEORIGIN"
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
                "font-src 'self' data:; connect-src 'self'; "
                "frame-ancestors 'self'; base-uri 'self'; form-action 'self'"
            )
        else:
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
                "connect-src 'self' ws: wss:; frame-src 'self'; "
                "frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
            )
        return response

    # ── Internal operator-only routes (loopback only, never proxied) ─────────

    @app.get("/internal/health")
    async def internal_health():
        transport = get_web_transport()
        return {
            "ok": True,
            "base_path": base,
            "ws_clients": transport.hub.client_count() if transport else 0,
        }

    @app.post("/internal/login-link")
    async def internal_login_link(request: Request):
        if not auth.is_direct_loopback(request):
            raise HTTPException(403, "Local access only.")
        return auth.issue_login_link()

    # ── PWA Shell & Static Assets ────────────────────────────────────────────

    @app.get(base, response_class=HTMLResponse)
    @app.get(f"{base}/", response_class=HTMLResponse)
    async def shell_home():
        return HTMLResponse(_render_shell_html(base), headers={"Cache-Control": "no-cache"})

    @app.get(f"{base}/manifest.webmanifest")
    async def manifest():
        app_name = config.WEB_APP_NAME or "Mochi"
        v = _icon_version_suffix()
        payload = {
            "id": base,
            "name": app_name,
            "short_name": app_name,
            "lang": "zh-CN",
            "start_url": base,
            "scope": base,
            "display": "standalone",
            "background_color": "#f4f5fb",
            "theme_color": "#f4f5fb",
            "icons": [
                {"src": f"{base}/assets/icon-192.png{v}", "sizes": "192x192", "type": "image/png"},
                {"src": f"{base}/assets/icon-512.png{v}", "sizes": "512x512", "type": "image/png"},
            ],
        }
        return JSONResponse(
            payload,
            media_type="application/manifest+json",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get(f"{base}/sw.js")
    async def service_worker():
        return Response(
            content=_render_sw_js(base),
            media_type="application/javascript; charset=utf-8",
            headers={
                "Cache-Control": "no-cache",
                "Service-Worker-Allowed": base,
            },
        )

    @app.get(f"{base}/assets/{{asset_path:path}}")
    async def static_asset(asset_path: str):
        if not asset_path or "\\" in asset_path:
            raise HTTPException(404, "Asset not found.")
        pure = PurePosixPath(asset_path)
        if pure.is_absolute() or not pure.parts or any(
            p in {"", ".", ".."} or p.startswith(".") for p in pure.parts
        ):
            raise HTTPException(404, "Asset not found.")
        media_type = _ASSET_MIME.get(pure.suffix.lower())
        if not media_type:
            raise HTTPException(404, "Unsupported asset type.")
        if len(pure.parts) == 1 and pure.parts[0] in {"icon-180.png", "icon-192.png", "icon-512.png"}:
            icon_target = _resolve_icon_file(pure.parts[0])
            if icon_target is None:
                raise HTTPException(404, "Asset not found.")
            return FileResponse(icon_target, media_type="image/png", headers={"Cache-Control": "no-cache"})
        assets_root = (STATIC_DIR / "assets").resolve()
        target = (assets_root / Path(*pure.parts)).resolve()
        if not target.is_relative_to(assets_root) or not target.is_file():
            raise HTTPException(404, "Asset not found.")
        cache = "no-cache" if pure.suffix.lower() in {".css", ".js", ".json", ".svg"} else "public, max-age=86400"
        return FileResponse(target, media_type=media_type, headers={"Cache-Control": cache})

    # ── Auth routes ──────────────────────────────────────────────────────────

    @app.get(f"{base}/api/auth/status")
    async def auth_status(request: Request):
        return JSONResponse(
            {
                "authenticated": auth.is_request_authenticated(request),
                "auth_mode": auth.auth_mode(),
                "auth_configured": auth.auth_configured(),
                "app_name": config.WEB_APP_NAME or "Mochi",
                "base_path": base,
                "admin_extras": bool(config.WEB_SETTINGS_ADMIN_EXTRAS),
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.post(f"{base}/api/auth/login", dependencies=[Depends(auth.require_web_header)])
    async def auth_login(request: Request, body: LoginBody):
        auth.verify_credentials(password=body.password, pin=body.pin)
        return auth.attach_session_cookie(request, JSONResponse({"ok": True}))

    @app.post(f"{base}/api/auth/magic-login", dependencies=[Depends(auth.require_web_header)])
    async def auth_magic_login(request: Request, body: MagicLoginBody):
        if not auth.consume_login_link(body.token):
            raise HTTPException(401, "这条链接已使用或已过期，请使用进入码或密码登录。")
        return auth.attach_session_cookie(request, JSONResponse({"ok": True}))

    @app.post(f"{base}/api/auth/session", dependencies=[Depends(auth.require_mutation)])
    async def auth_renew(request: Request):
        resp = JSONResponse({"ok": True})
        if auth.auth_configured():
            auth.attach_session_cookie(request, resp)
        return resp

    @app.post(f"{base}/api/auth/logout", dependencies=[Depends(auth.require_mutation)])
    async def auth_logout(request: Request):
        return auth.clear_session_cookie(request, JSONResponse({"ok": True}))

    # ── Chat API & WebSocket ─────────────────────────────────────────────────

    @app.get(f"{base}/api/chat/messages", dependencies=[Depends(auth.require_auth)])
    async def chat_list_messages(
        limit: int = Query(default=40, ge=1, le=200),
        before_id: int | None = Query(default=None, ge=1),
        after_id: int | None = Query(default=None, ge=0),
    ):
        return JSONResponse(
            _query_messages(
                user_id=_owner_id(),
                base=base,
                limit=limit,
                before_id=before_id,
                after_id=after_id,
            ),
            headers={"Cache-Control": "no-store"},
        )

    @app.post(f"{base}/api/chat/messages", status_code=202, dependencies=[Depends(auth.require_mutation)])
    async def chat_post_message(body: ChatMessageBody):
        transport = get_web_transport()
        if transport is None:
            raise HTTPException(503, "聊天服务尚未启动，请确认模型已配置并重启。")
        try:
            result = transport.enqueue_message(
                text=body.text,
                media_id=body.media_id,
                file_id=body.file_id,
                client_msg_id=body.client_msg_id,
                client_id=body.client_id,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return JSONResponse(status_code=202, content={"ok": True, **result})

    @app.post(f"{base}/api/chat/uploads/image", dependencies=[Depends(auth.require_mutation)])
    async def chat_upload_image(file: UploadFile = File(...)):
        data = await file.read(config.WEB_MEDIA_MAX_BYTES + 1)
        if len(data) > config.WEB_MEDIA_MAX_BYTES:
            raise HTTPException(413, "图片大小不能超过 5 MB。")
        try:
            saved = web_media.save_image(
                _owner_id(), data, role="user", filename=file.filename or "image.jpg",
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return JSONResponse(
            {"ok": True, **saved, "url": f"{base}/api/chat/media/{saved['media_id']}"},
            headers={"Cache-Control": "no-store"},
        )

    @app.post(f"{base}/api/chat/uploads/file", dependencies=[Depends(auth.require_mutation)])
    async def chat_upload_file(file: UploadFile = File(...)):
        data = await file.read(config.WEB_FILE_MAX_BYTES + 1)
        if len(data) > config.WEB_FILE_MAX_BYTES:
            raise HTTPException(413, "文件大小不能超过 20 MB。")
        try:
            saved = web_media.save_file(
                _owner_id(),
                data,
                filename=file.filename or "file.bin",
                mime_type=file.content_type or "application/octet-stream",
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return JSONResponse(
            {"ok": True, **saved, "url": f"{base}/api/chat/media/{saved['media_id']}"},
            headers={"Cache-Control": "no-store"},
        )

    @app.get(f"{base}/api/chat/media/{{media_id}}", dependencies=[Depends(auth.require_auth)])
    async def chat_get_media(media_id: str):
        found = web_media.get_media(media_id, user_id=_owner_id())
        if found is None:
            raise HTTPException(404, "媒体文件不存在。")
        meta, path = found
        return FileResponse(
            path,
            media_type=meta["mime_type"],
            headers={"Cache-Control": "private, max-age=3600"},
        )

    @app.websocket(f"{base}/api/chat/ws")
    async def chat_websocket(websocket: WebSocket):
        ok = await auth.require_ws_auth(websocket)
        if not ok:
            return
        await websocket.accept()
        transport = get_web_transport()
        if transport is None:
            await websocket.send_json({"type": "hello", "ready": False, "ts": datetime.now(config.TZ).isoformat()})
            await websocket.close(code=1013, reason="Web transport not active")
            return
        requested_cid = websocket.query_params.get("client_id")
        client_id = transport.hub.register_client(websocket, client_id=requested_cid)
        try:
            await websocket.send_json({
                "type": "hello",
                "ready": True,
                "client_id": client_id,
                "ts": datetime.now(config.TZ).isoformat(),
            })
            while True:
                raw = await websocket.receive_json()
                if not isinstance(raw, dict):
                    continue
                mtype = raw.get("type")
                if mtype == "ping":
                    await websocket.send_json({"type": "pong", "ts": datetime.now(config.TZ).isoformat()})
                elif mtype == "visibility":
                    transport.hub.set_visibility(client_id, bool(raw.get("visible", True)))
        except WebSocketDisconnect:
            pass
        except Exception:
            log.debug("WebSocket disconnected unexpectedly", exc_info=True)
        finally:
            transport.hub.unregister_client(client_id)

    # ── Web Push routes ──────────────────────────────────────────────────────

    @app.get(f"{base}/api/push/status", dependencies=[Depends(auth.require_auth)])
    async def push_status():
        subs = web_push.list_subscriptions(_owner_id())
        return JSONResponse(
            {
                "ok": True,
                "vapid_public_key": web_push.get_vapid_public_key(),
                "subscription_count": len(subs),
                "subscriptions": [
                    {
                        "id": s["id"],
                        "label": s["label"] or "Web 设备",
                        "endpoint_host": urlparse(s["endpoint"]).netloc,
                        "created_at": s["created_at"],
                        "last_sent_at": s["last_sent_at"],
                    }
                    for s in subs
                ],
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.post(f"{base}/api/push/subscribe", dependencies=[Depends(auth.require_mutation)])
    async def push_subscribe(request: Request, body: PushSubscribeBody):
        label = body.label.strip() or _device_label_from_ua(request.headers.get("user-agent") or "")
        try:
            saved = web_push.save_subscription(
                _owner_id(),
                endpoint=body.endpoint,
                p256dh=body.keys.p256dh,
                auth=body.keys.auth,
                label=label,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return JSONResponse({"ok": True, "subscription": saved}, headers={"Cache-Control": "no-store"})

    @app.post(f"{base}/api/push/unsubscribe", dependencies=[Depends(auth.require_mutation)])
    async def push_unsubscribe(body: PushUnsubscribeBody):
        removed = web_push.remove_subscription(body.endpoint)
        return JSONResponse({"ok": True, "removed": removed}, headers={"Cache-Control": "no-store"})

    @app.post(f"{base}/api/push/test", dependencies=[Depends(auth.require_mutation)])
    async def push_test(body: PushTestBody | None = None):
        uid = _owner_id()
        delay = body.delay_seconds if body else 0
        endpoint_filter = body.endpoint if body else None
        app_name = config.WEB_APP_NAME or "Mochi"
        if delay > 0:
            async def _delayed():
                await asyncio.sleep(delay)
                await web_push.send_push_to_owner(
                    uid,
                    title=app_name,
                    body="敲敲门～离线推送已经连通啦 (｡•̀ᴗ-)✧",
                    url=f"{base}#chat",
                    endpoint_filter=endpoint_filter,
                )
            task = asyncio.create_task(_delayed())
            task.add_done_callback(
                lambda t: log.warning("Delayed test push failed: %s", t.exception())
                if not t.cancelled() and t.exception() is not None else None
            )
            return JSONResponse({"ok": True, "scheduled": True, "delay_seconds": delay, "sent": 1})
        result = await web_push.send_push_to_owner(
            uid,
            title=app_name,
            body="敲敲门～离线推送已经连通啦 (｡•̀ᴗ-)✧",
            url=f"{base}#chat",
            endpoint_filter=endpoint_filter,
        )
        return JSONResponse({"ok": result.get("sent", 0) > 0, **result}, headers={"Cache-Control": "no-store"})

    # ── Mount Room & Settings routers ────────────────────────────────────────
    app.include_router(build_room_router(base))
    app.include_router(build_settings_router(base))

    return app


async def start_web_server(port: int, bind: str = "127.0.0.1") -> None:
    import uvicorn

    app = create_web_app()
    uv_config = uvicorn.Config(
        app,
        host=bind,
        port=port,
        log_level="warning",
        access_log=False,
    )
    server = uvicorn.Server(uv_config)
    await server.serve()
