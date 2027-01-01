"""Local media & upload storage for the built-in Web PWA chat."""

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import re
import secrets
import sqlite3
import tempfile
from typing import Any

from mochi import config
from mochi.db import _connect
from mochi.transport import FileAttachment, ImageAttachment

DATA_DIR = Path(__file__).resolve().parent.parent / "data"

_MIME_TO_EXT = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
}
_SAFE_ID = re.compile(r"^[a-zA-Z0-9_-]{8,64}$")
_schema_ready_dbs: set[str] = set()


def _media_dir() -> Path:
    from mochi import db
    return Path(db.DB_PATH).parent / "web_media"


def _current_db_key() -> str:
    from mochi import db
    return str(db.DB_PATH)


def reset_media_cache() -> None:
    _schema_ready_dbs.clear()


def ensure_media_schema(conn: sqlite3.Connection | None = None) -> None:
    db_key = _current_db_key()
    if conn is None and db_key in _schema_ready_dbs:
        return
    own = conn is None
    if own:
        conn = _connect()
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS web_media (
                media_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                turn_id TEXT DEFAULT NULL,
                role TEXT NOT NULL DEFAULT 'user',
                kind TEXT NOT NULL DEFAULT 'image',
                filename TEXT NOT NULL DEFAULT '',
                mime_type TEXT NOT NULL DEFAULT 'application/octet-stream',
                rel_path TEXT NOT NULL,
                byte_size INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_web_media_turn "
            "ON web_media(user_id, turn_id)"
        )
        if own:
            conn.commit()
        _schema_ready_dbs.add(db_key)
    finally:
        if own:
            conn.close()


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".media.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def save_image(
    user_id: int,
    data: bytes,
    *,
    role: str = "user",
    turn_id: str | None = None,
    filename: str = "",
) -> dict[str, Any]:
    if len(data) > config.WEB_MEDIA_MAX_BYTES:
        raise ValueError("图片大小超过限制。")
    image = ImageAttachment.from_bytes(data)
    ext = _MIME_TO_EXT.get(image.media_type, ".jpg")
    media_id = f"img_{secrets.token_urlsafe(12)}"
    rel_path = f"{media_id}{ext}"
    full_path = _media_dir() / rel_path
    _atomic_write(full_path, data)
    ensure_media_schema()
    now = datetime.now(config.TZ).isoformat()
    conn = _connect()
    try:
        conn.execute(
            """
            INSERT INTO web_media
                (media_id, user_id, turn_id, role, kind, filename, mime_type, rel_path, byte_size, created_at)
            VALUES (?, ?, ?, ?, 'image', ?, ?, ?, ?, ?)
            """,
            (media_id, user_id, turn_id, role, filename[:120], image.media_type, rel_path, len(data), now),
        )
        conn.commit()
    finally:
        conn.close()
    return {
        "media_id": media_id,
        "kind": "image",
        "mime_type": image.media_type,
        "filename": filename[:120],
        "byte_size": len(data),
        "created_at": now,
    }


def save_file(
    user_id: int,
    data: bytes,
    *,
    filename: str,
    mime_type: str = "application/octet-stream",
    turn_id: str | None = None,
) -> dict[str, Any]:
    if len(data) > config.WEB_FILE_MAX_BYTES:
        raise ValueError("文件大小超过限制。")
    clean_name = Path(filename or "file.bin").name[:160] or "file.bin"
    media_id = f"file_{secrets.token_urlsafe(12)}"
    rel_path = f"{media_id}.bin"
    full_path = _media_dir() / rel_path
    _atomic_write(full_path, data)
    ensure_media_schema()
    now = datetime.now(config.TZ).isoformat()
    conn = _connect()
    try:
        conn.execute(
            """
            INSERT INTO web_media
                (media_id, user_id, turn_id, role, kind, filename, mime_type, rel_path, byte_size, created_at)
            VALUES (?, ?, ?, 'user', 'file', ?, ?, ?, ?, ?)
            """,
            (media_id, user_id, turn_id, clean_name, (mime_type or "application/octet-stream")[:120], rel_path, len(data), now),
        )
        conn.commit()
    finally:
        conn.close()
    return {
        "media_id": media_id,
        "kind": "file",
        "mime_type": mime_type,
        "filename": clean_name,
        "byte_size": len(data),
        "created_at": now,
    }


def attach_turn(media_ids: list[str], *, user_id: int, turn_id: str) -> None:
    if not media_ids or not turn_id:
        return
    ensure_media_schema()
    conn = _connect()
    try:
        for mid in media_ids:
            if not isinstance(mid, str) or not _SAFE_ID.fullmatch(mid):
                continue
            conn.execute(
                "UPDATE web_media SET turn_id = ? WHERE media_id = ? AND user_id = ? AND turn_id IS NULL",
                (turn_id, mid, user_id),
            )
        conn.commit()
    finally:
        conn.close()


def get_media(media_id: str, *, user_id: int | None = None) -> tuple[dict[str, Any], Path] | None:
    if not isinstance(media_id, str) or not _SAFE_ID.fullmatch(media_id):
        return None
    ensure_media_schema()
    conn = _connect()
    try:
        if user_id is None:
            row = conn.execute("SELECT * FROM web_media WHERE media_id = ?", (media_id,)).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM web_media WHERE media_id = ? AND user_id = ?", (media_id, user_id),
            ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    root = _media_dir().resolve()
    target = (root / row["rel_path"]).resolve()
    if not target.is_relative_to(root) or not target.is_file():
        return None
    return dict(row), target


def load_image_attachment(media_id: str, *, user_id: int) -> ImageAttachment | None:
    found = get_media(media_id, user_id=user_id)
    if found is None:
        return None
    meta, path = found
    if meta["kind"] != "image":
        return None
    return ImageAttachment.from_bytes(path.read_bytes())


def load_file_attachment(media_id: str, *, user_id: int) -> FileAttachment | None:
    found = get_media(media_id, user_id=user_id)
    if found is None:
        return None
    meta, path = found
    if meta["kind"] != "file":
        return None
    return FileAttachment(name=meta["filename"] or "file", data=path.read_bytes())


def list_media_for_turns(user_id: int, turn_ids: list[str]) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Return ``{(turn_id, role): [media_meta, ...]}`` for chat timeline hydration."""
    clean_ids = [t for t in dict.fromkeys(turn_ids) if t]
    if not clean_ids:
        return {}
    ensure_media_schema()
    placeholders = ",".join("?" for _ in clean_ids)
    conn = _connect()
    try:
        rows = conn.execute(
            f"SELECT media_id, turn_id, role, kind, filename, mime_type, byte_size, created_at "
            f"FROM web_media WHERE user_id = ? AND turn_id IN ({placeholders}) ORDER BY created_at ASC",
            (user_id, *clean_ids),
        ).fetchall()
    finally:
        conn.close()
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in rows:
        key = (row["turn_id"], row["role"])
        grouped.setdefault(key, []).append(dict(row))
    return grouped


def list_recent_user_uploads(user_id: int, *, limit: int = 6) -> list[tuple[str, Path]]:
    """Return up to ``limit`` recent user-uploaded files/images as ``(display_name, path)``."""
    if not user_id or limit < 1:
        return []
    ensure_media_schema()
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT media_id, filename, rel_path FROM web_media "
            "WHERE user_id = ? AND role = 'user' ORDER BY created_at DESC LIMIT ?",
            (user_id, limit),
        ).fetchall()
    finally:
        conn.close()
    root = _media_dir().resolve()
    found: list[tuple[str, Path]] = []
    for row in rows:
        target = (root / row["rel_path"]).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            continue
        name = Path(row["filename"] or row["rel_path"]).name
        found.append((name, target))
    return found
