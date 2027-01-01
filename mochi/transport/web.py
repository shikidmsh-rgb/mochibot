"""Built-in Web / PWA transport and WebSocket broadcast hub."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime
import json
import logging
import secrets
from typing import Any

from fastapi import WebSocket

from mochi import config, conversation
from mochi.transport import (
    DeliveryError,
    FileAttachment,
    ImageAttachment,
    IncomingMessage,
    Transport,
    ensure_delivery_allowed,
)
from mochi.transport.utils import clean_reply_markers, split_bubbles
from mochi.web import media as web_media
from mochi.web.auth import normalize_base_path
from mochi.web.push import send_push_to_owner

log = logging.getLogger(__name__)

_on_message_callback = None
_active_web_transport: "WebTransport | None" = None


def set_message_handler(callback) -> None:
    global _on_message_callback
    _on_message_callback = callback


def get_web_transport() -> "WebTransport | None":
    return _active_web_transport


def notify_room_updated() -> None:
    """Broadcast a room_updated event to all connected WebSocket clients."""
    transport = _active_web_transport
    if transport is None:
        return
    transport.hub.broadcast_nowait({"type": "room_updated", "ts": datetime.now(config.TZ).isoformat()})


class WebChatHub:
    """Tracks live WebSocket connections and pushes chat/room events."""

    def __init__(self) -> None:
        self._clients: dict[str, WebSocket] = {}
        self._visible: dict[str, bool] = {}
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def register_client(self, ws: WebSocket, *, client_id: str | None = None) -> str:
        cid = (client_id or "").strip()[:64] or f"web-{secrets.token_hex(6)}"
        if cid in self._clients:
            cid = f"{cid[:48]}-{secrets.token_hex(4)}"
        self._clients[cid] = ws
        self._visible[cid] = True
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            pass
        return cid

    def unregister_client(self, client_id: str) -> None:
        self._clients.pop(client_id, None)
        self._visible.pop(client_id, None)

    def set_visibility(self, client_id: str, visible: bool) -> None:
        if client_id in self._clients:
            self._visible[client_id] = bool(visible)

    def client_count(self) -> int:
        return len(self._clients)

    def has_visible_client(self) -> bool:
        return any(self._visible.get(cid, False) for cid in self._clients)

    async def broadcast(self, event: dict[str, Any]) -> int:
        if not self._clients:
            return 0
        delivered = 0
        dead: list[str] = []
        for cid, ws in list(self._clients.items()):
            try:
                await ws.send_json(event)
                delivered += 1
            except Exception:
                dead.append(cid)
        for cid in dead:
            self.unregister_client(cid)
        return delivered

    def broadcast_nowait(self, event: dict[str, Any]) -> None:
        if not self._clients:
            return
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self.broadcast(event))
            return
        except RuntimeError:
            pass
        if self._loop is not None and self._loop.is_running():
            asyncio.run_coroutine_threadsafe(self.broadcast(event), self._loop)


class WebTransport(Transport):
    """First-class Web/PWA transport backed by WebSocket + Web Push."""

    def __init__(self) -> None:
        self.hub = WebChatHub()
        self._started = False

    @property
    def name(self) -> str:
        return "web"

    async def start(self) -> None:
        global _active_web_transport
        _active_web_transport = self
        try:
            self.hub.bind_loop(asyncio.get_running_loop())
        except RuntimeError:
            pass
        conversation.register(
            "web",
            conversation.Adapter(respond=self._respond_owner, media=self._owner_media),
        )
        self._started = True
        log.info("Web transport ready")

    async def stop(self) -> None:
        global _active_web_transport
        self._started = False
        if _active_web_transport is self:
            _active_web_transport = None

    def enqueue_message(
        self,
        *,
        text: str = "",
        media_id: str | None = None,
        file_id: str | None = None,
        client_msg_id: str | None = None,
        client_id: str | None = None,
    ) -> dict[str, Any]:
        uid = config.OWNER_USER_ID or 0
        clean_text = (text or "").strip()
        if not clean_text and not media_id and not file_id:
            raise ValueError("消息内容不能为空。")

        attached_media: list[dict[str, Any]] = []
        base = normalize_base_path()
        if media_id:
            found = web_media.get_media(media_id, user_id=uid)
            if found is None or found[0]["kind"] != "image":
                raise ValueError("图片附件不存在或已失效，请重新上传。")
            meta = found[0]
            attached_media.append({
                "media_id": meta["media_id"],
                "kind": "image",
                "mime_type": meta["mime_type"],
                "url": f"{base}/api/chat/media/{meta['media_id']}",
            })
        if file_id:
            found = web_media.get_media(file_id, user_id=uid)
            if found is None or found[0]["kind"] != "file":
                raise ValueError("文件附件不存在或已失效，请重新上传。")
            meta = found[0]
            attached_media.append({
                "media_id": meta["media_id"],
                "kind": "file",
                "filename": meta["filename"],
                "mime_type": meta["mime_type"],
                "url": f"{base}/api/chat/media/{meta['media_id']}",
            })

        source_id = (client_msg_id or "").strip()[:120] or f"web:{secrets.token_urlsafe(12)}"
        queued_text = clean_text
        if media_id:
            queued_text = f"[图片] {clean_text}" if clean_text else "[图片] 用户发来一张图片。"
        elif file_id and attached_media:
            fname = attached_media[-1].get("filename") or "文件"
            queued_text = f"[文件] {clean_text}" if clean_text else f"[文件] {fname}"

        accepted = conversation.receive(
            user_id=uid,
            transport="web",
            source_id=json.dumps(["web", source_id]),
            text=queued_text,
            payload={
                "text": clean_text,
                "media_id": media_id or "",
                "file_id": file_id or "",
                "client_msg_id": source_id,
                "client_id": client_id or "",
            },
        )
        if accepted:
            self.hub.broadcast_nowait({
                "type": "user_message",
                "client_msg_id": source_id,
                "client_id": client_id or "",
                "content": queued_text,
                "media": attached_media,
                "created_at": datetime.now(config.TZ).isoformat(),
            })
        return {"accepted": accepted, "client_msg_id": source_id}

    @staticmethod
    def _dispatch_state_signals() -> None:
        from mochi.heartbeat import clear_silent_pause, should_wake_on_message, wake_up
        if should_wake_on_message():
            wake_up("user_message")
        clear_silent_pause()

    async def _owner_media(self, payload: dict) -> tuple[ImageAttachment | None, FileAttachment | None]:
        uid = config.OWNER_USER_ID or 0
        mid = payload.get("media_id") or ""
        fid = payload.get("file_id") or ""
        img = web_media.load_image_attachment(mid, user_id=uid) if mid else None
        att = web_media.load_file_attachment(fid, user_id=uid) if fid else None
        return img, att

    async def _send_system_reply(self, text: str) -> None:
        await self.hub.broadcast({
            "type": "system_message",
            "content": text,
            "created_at": datetime.now(config.TZ).isoformat(),
        })

    async def _handle_slash_command(self, command: str) -> bool:
        uid = config.OWNER_USER_ID or 0
        if command == "/reset":
            from mochi.db import set_context_reset
            set_context_reset(uid)
            conversation.invalidate(uid)
            await self._send_system_reply("已重置对话上下文，接下来的对话会从干净上下文开始（不影响长期记忆）。")
            return True
        if command == "/help":
            await self._send_system_reply(
                "常用快捷指令：\n"
                "/help — 显示帮助\n"
                "/heartbeat — 查看心跳状态\n"
                "/cost — 查看 Token 用量统计\n"
                "/core — 查看 Core\n"
                "/diary — 查看今日日记\n"
                "/skilloff — 闲聊模式（省 token）\n"
                "/skillon — 恢复完整模式\n"
                "/reset — 重置对话上下文"
            )
            return True
        if command == "/skilloff":
            from mochi.db import get_skill_mode, set_skill_mode
            if get_skill_mode() == "off":
                await self._send_system_reply("已经是闲聊模式啦~")
            else:
                set_skill_mode("off")
                await self._send_system_reply("已切换到闲聊模式 ✦ 只保留记忆功能，省 token~")
            return True
        if command == "/skillon":
            from mochi.db import get_skill_mode, set_skill_mode
            if get_skill_mode() == "on":
                await self._send_system_reply("已经是完整模式啦~")
            else:
                set_skill_mode("on")
                await self._send_system_reply("已恢复完整模式 ✦ 所有功能重新上线~")
            return True
        if command == "/heartbeat":
            from mochi.db import get_last_heartbeat_log
            from mochi.heartbeat import get_stats
            stats = get_stats()
            entry = get_last_heartbeat_log()
            lines = [
                "📊 心跳状态",
                f"状态: {stats['state']}",
                f"今日主动机会: {stats['proactive_today']}/{stats['proactive_limit']}",
                f"上次思考: {stats['last_think_at'] or '无'}",
            ]
            if entry:
                summary = (entry.get("summary") or "(无)")[:600]
                lines.append(f"\n最近一次心跳 ({entry.get('created_at', '?')}): {summary}")
            await self._send_system_reply("\n".join(lines))
            return True
        if command == "/cost":
            from mochi.db import get_usage_summary
            from mochi.transport.utils import format_usage_summary
            await self._send_system_reply(format_usage_summary(get_usage_summary()))
            return True
        if command == "/core":
            from mochi.core_store import read_core
            core = read_core()
            await self._send_system_reply(f"Core\n\n{core}" if core else "Core 为空。")
            return True
        if command == "/diary":
            from mochi.diary import diary
            status = diary.read(section="今日状態") or "(无)"
            journal = diary.read(section="今日日記") or "(无)"
            await self._send_system_reply(
                f"📖 今日日记 ({config.logical_today()})\n\n── 今日状态 ──\n{status}\n\n── 今日日记 ──\n{journal}"
            )
            return True
        return False

    async def _respond_owner(self, payload: dict) -> None:
        conversation.checkpoint()
        uid = config.OWNER_USER_ID or 0
        run = conversation.current()
        turn_id = run.record["id"] if run else None

        raw_text = (payload.get("text") or "").strip()
        mid = payload.get("media_id") or ""
        fid = payload.get("file_id") or ""

        if turn_id:
            media_ids = [x for x in (mid, fid) if x]
            if media_ids:
                web_media.attach_turn(media_ids, user_id=uid, turn_id=turn_id)

        image = web_media.load_image_attachment(mid, user_id=uid) if mid else None
        attachment = web_media.load_file_attachment(fid, user_id=uid) if fid else None
        text = raw_text
        if not text and image is not None:
            text = "用户发来一张图片。"
        elif not text and attachment is not None:
            text = f"用户发来文件「{attachment.name}」。"
        if not text and image is None and attachment is None:
            return

        if image is None and attachment is None and text.startswith("/"):
            if await self._handle_slash_command(text.strip()):
                if run:
                    run.delivered = True
                return

        try:
            self._dispatch_state_signals()
        except Exception:
            log.debug("Web transport heartbeat signal skipped", exc_info=True)

        await self.hub.broadcast({"type": "status", "state": "thinking", "label": "思考中…", "turn_id": turn_id})

        async def _on_interim(interim_text: str | None = None, *, tool_name: str | None = None) -> None:
            label = interim_text or (f"正在使用 {tool_name}…" if tool_name else "思考中…")
            await self.hub.broadcast({
                "type": "status",
                "state": "tool",
                "tool": tool_name or "",
                "label": label,
                "turn_id": turn_id,
            })

        async def _send_generated_image(generated: ImageAttachment) -> None:
            await self.send_image_checked(uid, generated, turn_id=turn_id)

        incoming = IncomingMessage(
            user_id=uid,
            channel_id=uid,
            text=text,
            transport="web",
            raw={"client_msg_id": payload.get("client_msg_id", "")},
            owner_authorized=True,
            image=image,
            file=attachment,
            on_interim=_on_interim,
            send_image=_send_generated_image,
        )

        if not _on_message_callback:
            await self.hub.broadcast({"type": "status", "state": "idle", "label": "", "turn_id": turn_id})
            return

        from mochi.heartbeat import cancel_sleep_transition, claim_sleep_transition, go_to_sleep
        bedtime_claimed = False
        try:
            conversation.checkpoint()
            result = await _on_message_callback(incoming)
            if result:
                if result.bedtime_requested:
                    conversation.checkpoint()
                    bedtime_claimed = claim_sleep_transition("explicit")
                    if not bedtime_claimed or result.disposition in {"skip", "handled"}:
                        if not bedtime_claimed and result.disposition == "deliver":
                            from mochi.runtime_trace import record_delivery
                            record_delivery(result, "suppressed")
                        return
                delivered = await self.send_chat_result(uid, result)
                if delivered:
                    result.confirm_delivered(final=True)
        except conversation.Superseded:
            raise
        except Exception as exc:
            log.exception("Web chat turn failed")
            await self.hub.broadcast({
                "type": "error",
                "detail": f"处理消息时出了点小状况：{type(exc).__name__}",
                "turn_id": turn_id,
            })
        finally:
            await self.hub.broadcast({"type": "status", "state": "idle", "label": "", "turn_id": turn_id})
            if bedtime_claimed:
                if conversation.is_current():
                    go_to_sleep("explicit")
                else:
                    cancel_sleep_transition()

    async def send_image_checked(
        self,
        user_id: int,
        image: ImageAttachment,
        *,
        can_deliver: Callable[[], bool] | None = None,
        turn_id: str | None = None,
    ) -> None:
        ensure_delivery_allowed(can_deliver)
        run = conversation.current()
        effective_turn_id = turn_id or (run.record["id"] if run else None)
        saved = web_media.save_image(
            user_id,
            image.data,
            role="assistant",
            turn_id=effective_turn_id,
            filename="generated",
        )
        base = normalize_base_path()
        media_payload = {
            "media_id": saved["media_id"],
            "kind": "image",
            "mime_type": saved["mime_type"],
            "url": f"{base}/api/chat/media/{saved['media_id']}",
        }

        async def _deliver() -> bool:
            await self.hub.broadcast({
                "type": "image",
                "role": "assistant",
                "turn_id": effective_turn_id,
                "media": media_payload,
                "created_at": saved["created_at"],
            })
            if not self.hub.has_visible_client():
                self._schedule_push(user_id, "[发来了一张图片]")
            return True

        await conversation.deliver("image", "[image]", _deliver)

    async def send_message(self, user_id: int, text: str) -> bool:
        cleaned = clean_reply_markers(text or "")
        if not cleaned:
            return False
        bubbles = split_bubbles(
            cleaned,
            max_bubbles=config.TG_BUBBLE_MAX,
            delimiter=config.TG_BUBBLE_DELIMITER,
            min_chars=config.TG_BUBBLE_MIN_CHARS,
        )
        run = conversation.current()
        turn_id = run.record["id"] if run else None
        now_iso = datetime.now(config.TZ).isoformat()

        async def _deliver() -> bool:
            await self.hub.broadcast({
                "type": "assistant_message",
                "turn_id": turn_id,
                "content": "\n\n".join(bubbles),
                "bubbles": bubbles,
                "created_at": now_iso,
            })
            if not self.hub.has_visible_client():
                self._schedule_push(user_id, "\n\n".join(bubbles))
            return True

        await conversation.deliver("text", "\n\n".join(bubbles), _deliver)
        return True

    async def send_chat_result(self, user_id: int, result) -> bool:
        if not getattr(result, "text", ""):
            return False
        return await self.send_message(user_id, result.text)

    async def send_proactive_result_checked(
        self,
        user_id: int,
        result,
        *,
        can_deliver: Callable[[], bool] | None = None,
    ) -> bool:
        ensure_delivery_allowed(can_deliver)
        cleaned = clean_reply_markers(getattr(result, "text", "") or "")
        if not cleaned:
            return False
        bubbles = split_bubbles(
            cleaned,
            max_bubbles=config.TG_BUBBLE_MAX,
            delimiter=config.TG_BUBBLE_DELIMITER,
            min_chars=config.TG_BUBBLE_MIN_CHARS,
        )
        body_text = "\n\n".join(bubbles)
        now_iso = datetime.now(config.TZ).isoformat()
        await self.hub.broadcast({
            "type": "proactive_message",
            "content": body_text,
            "bubbles": bubbles,
            "created_at": now_iso,
        })
        if not self.hub.has_visible_client():
            await self._send_push_safe(user_id, body_text)
        if hasattr(result, "confirm_delivered"):
            result.confirm_delivered(final=True)
        return True

    def _schedule_push(self, user_id: int, body: str) -> None:
        try:
            task = asyncio.create_task(self._send_push_safe(user_id, body))
            task.add_done_callback(
                lambda t: log.warning("Web push task error: %s", t.exception())
                if not t.cancelled() and t.exception() is not None
                else None
            )
        except RuntimeError:
            pass

    async def _send_push_safe(self, user_id: int, body: str) -> None:
        try:
            await send_push_to_owner(user_id, body=body)
        except Exception as exc:
            log.warning("Web push failed: %s", exc)


class CompositeTransport(Transport):
    """Combines an external transport (Telegram/WeChat) with the built-in Web PWA."""

    def __init__(self, primary: Transport, web: WebTransport) -> None:
        self.primary = primary
        self.web = web

    @property
    def name(self) -> str:
        return self.primary.name

    @property
    def _session_expired(self) -> bool:
        return bool(getattr(self.primary, "_session_expired", False))

    def restore_owner_id(self, *args, **kwargs) -> None:
        if hasattr(self.primary, "restore_owner_id"):
            self.primary.restore_owner_id(*args, **kwargs)

    async def start(self) -> None:
        await self.primary.start()
        await self.web.start()

    async def stop(self) -> None:
        await self.web.stop()
        await self.primary.stop()

    async def send_message(self, user_id: int, text: str) -> bool:
        ok_primary = await self.primary.send_message(user_id, text)
        try:
            await self.web.hub.broadcast({
                "type": "proactive_message",
                "content": clean_reply_markers(text),
                "bubbles": [clean_reply_markers(text)],
                "created_at": datetime.now(config.TZ).isoformat(),
            })
            if not self.web.hub.has_visible_client():
                self.web._schedule_push(user_id, clean_reply_markers(text))
        except Exception:
            log.debug("Composite Web mirror skipped", exc_info=True)
        return ok_primary

    async def send_proactive_result_checked(
        self,
        user_id: int,
        result,
        *,
        can_deliver: Callable[[], bool] | None = None,
    ) -> bool:
        ok = await self.primary.send_proactive_result_checked(
            user_id, result, can_deliver=can_deliver,
        )
        cleaned = clean_reply_markers(getattr(result, "text", "") or "")
        if ok and cleaned:
            try:
                await self.web.hub.broadcast({
                    "type": "proactive_message",
                    "content": cleaned,
                    "bubbles": split_bubbles(cleaned),
                    "created_at": datetime.now(config.TZ).isoformat(),
                })
                if not self.web.hub.has_visible_client():
                    await self.web._send_push_safe(user_id, cleaned)
            except Exception:
                log.debug("Composite proactive Web mirror skipped", exc_info=True)
        return ok
