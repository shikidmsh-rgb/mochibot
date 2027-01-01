"""Rollback-safe file & state storage for Mochi's customizable Room page.

Room files live under ``data/room/`` (Git-ignored, surviving framework updates):
- ``default``: read-only built-in template shipped in ``mochi/web/default_room/``
- ``draft``: Agent's staging copy for edits
- ``current``: active published custom Room (when ``current/index.html`` exists)
- ``previous``: automatic backup of the prior ``current`` for instant rollback
- ``assets``: persistent static assets (images/SVGs/JSON) served at ``/room/assets/``
- ``state.json``: lightweight JSON key-value store for Room widgets
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import threading

from mochi.config import TZ

log = logging.getLogger(__name__)

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
DEFAULT_ROOM_DIR = Path(__file__).resolve().parent / "web" / "default_room"

MAX_FILE_BYTES = 256 * 1024
MAX_ROOM_BYTES = 4 * 1024 * 1024
MAX_ROOM_FILES = 64
MAX_STATE_BYTES = 256 * 1024
MAX_READ_CHARS = 32000
MAX_LIST_RESULTS = 100
MAX_SEARCH_RESULTS = 20
MAX_SEARCH_QUERY_CHARS = 512
MAX_SEARCH_EXCERPT_CHARS = 240

_ALLOWED_TEXT_SUFFIXES = frozenset({
    ".html", ".htm", ".css", ".js", ".mjs", ".json", ".svg", ".md", ".txt",
})
_SERVABLE_MIME: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
}
_AREAS = frozenset({"default", "draft", "current", "previous"})
_RESERVED = re.compile(r"(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", re.I)
_LOCK = threading.RLock()


class RoomError(ValueError):
    def __init__(
        self, code: str, message: str, *, state_changed: bool = False,
        state_change_unknown: bool = False,
    ):
        super().__init__(message)
        self.code = code
        self.state_changed = state_changed
        self.state_change_unknown = state_change_unknown


@contextmanager
def _operation():
    with _LOCK:
        try:
            yield
        except RoomError:
            raise
        except (OSError, UnicodeError) as exc:
            raise RoomError("io_error", str(exc)) from exc


def _safe_path(path: Path) -> Path:
    path = Path(os.path.abspath(path))
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise RoomError("unsafe_path", f"Links/reparse points are not supported: {part}")
        if part != path and not stat.S_ISDIR(info.st_mode):
            raise RoomError("invalid_path", f"Not a directory: {part}")
    return path


def room_root() -> Path:
    return _safe_path(Path(DATA_DIR) / "room")


def default_room_root() -> Path:
    return _safe_path(Path(DEFAULT_ROOM_DIR))


def assets_root() -> Path:
    return _safe_path(room_root() / "assets")


def state_file() -> Path:
    return _safe_path(room_root() / "state.json")


def _relative(path: str) -> tuple[str, ...]:
    if not isinstance(path, str) or not path or len(path) > 240:
        raise RoomError("invalid_path", "Expected a relative file path of at most 240 characters.")
    if "\\" in path or path.startswith("/") or ":" in path:
        raise RoomError("invalid_path", "Use relative POSIX '/' paths without drive letters.")
    parts = path.split("/")
    if len(parts) > 8 or any(
        not part or part in {".", ".."} or part.startswith(".")
        or part[-1:] in {".", " "}
        or re.search(r'[<>:"|?*\x00-\x1f]', part)
        or _RESERVED.match(part)
        for part in parts
    ):
        raise RoomError("invalid_path", f"Invalid relative room path: {path!r}")
    return tuple(parts)


def _area_dir(area: str, *, required: bool = True) -> Path:
    if area not in _AREAS:
        raise RoomError("invalid_area", "Room area must be default, draft, current, or previous.")
    path = default_room_root() if area == "default" else _safe_path(room_root() / area)
    if path.exists() and not path.is_dir():
        raise RoomError("invalid_path", f"Room area is not a directory: {area}")
    if required and not path.exists():
        raise RoomError("not_found", f"Room area does not exist: {area}")
    return path


def _file_in(root: Path, rel: str) -> Path:
    root = _safe_path(root)
    target = _safe_path(root.joinpath(*_relative(rel)))
    if not target.is_relative_to(root):
        raise RoomError("unsafe_path", "Path escapes the room directory.")
    return target


def _check_text_suffix(rel: str) -> None:
    suffix = Path(rel).suffix.lower()
    if suffix not in _ALLOWED_TEXT_SUFFIXES:
        allowed = ", ".join(sorted(_ALLOWED_TEXT_SUFFIXES))
        raise RoomError("invalid_file_type", f"Room text files must use one of: {allowed}")


def _encode_text(content: str) -> bytes:
    if not isinstance(content, str):
        raise RoomError("invalid_arguments", "content must be a string")
    encoded = content.encode("utf-8")
    if len(encoded) > MAX_FILE_BYTES:
        raise RoomError("quota_exceeded", f"File exceeds the {MAX_FILE_BYTES} byte limit.")
    return encoded


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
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


def _walk_files(root: Path) -> list[tuple[str, Path, int]]:
    if not root.is_dir():
        return []
    found: list[tuple[str, Path, int]] = []
    for current, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        base = Path(current)
        for name in sorted(files):
            if name.startswith("."):
                continue
            full = _safe_path(base / name)
            rel = full.relative_to(root).as_posix()
            found.append((rel, full, full.stat().st_size))
    return found


def _check_draft_quota(draft: Path, *, replacing: Path | None = None, new_size: int = 0) -> None:
    files = _walk_files(draft)
    total_count = len(files)
    total_bytes = sum(size for _, _, size in files)
    if replacing is not None and replacing.is_file():
        total_bytes -= replacing.stat().st_size
    else:
        total_count += 1
    total_bytes += new_size
    if total_count > MAX_ROOM_FILES:
        raise RoomError("quota_exceeded", f"Room draft cannot exceed {MAX_ROOM_FILES} files.")
    if total_bytes > MAX_ROOM_BYTES:
        raise RoomError("quota_exceeded", f"Room draft cannot exceed {MAX_ROOM_BYTES} bytes total.")


def _copy_tree(src: Path, dst: Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    for rel, full, _ in _walk_files(src):
        target = _file_in(dst, rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(full, target)


def _replace_tree(target: Path, staging: Path) -> None:
    backup = target.parent / f".{target.name}.old.{os.getpid()}"
    if backup.exists():
        shutil.rmtree(backup, ignore_errors=True)
    had_target = target.exists()
    if had_target:
        os.replace(target, backup)
    try:
        os.replace(staging, target)
    except Exception:
        if had_target and backup.exists() and not target.exists():
            os.replace(backup, target)
        raise
    finally:
        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)


# ── Edit permission flag ─────────────────────────────────────────────────────


def room_edit_enabled() -> bool:
    from mochi.db import get_skill_config
    raw = get_skill_config("_web_room").get("edit_enabled", "true")
    return str(raw).strip().lower() not in {"0", "false", "no", "off"}


def set_room_edit_enabled(enabled: bool) -> bool:
    if type(enabled) is not bool:
        raise ValueError("enabled must be a boolean")
    from mochi.db import set_skill_config
    changed = room_edit_enabled() != enabled
    if changed:
        set_skill_config("_web_room", "edit_enabled", "true" if enabled else "false")
    return changed


def require_room_edit() -> None:
    if not room_edit_enabled():
        raise RoomError(
            "room_edit_disabled",
            "Room customization is paused in Settings; read-only inspection remains available.",
        )


# ── Inspection & status ──────────────────────────────────────────────────────


def active_room_dir() -> tuple[str, Path]:
    """Return ``(mode, root_path)`` where mode is ``'custom'`` or ``'default'``."""
    with _operation():
        current = _area_dir("current", required=False)
        if (current / "index.html").is_file():
            return "custom", current
        return "default", default_room_root()


def resolve_served_file(relative_path: str = "index.html") -> tuple[str, Path, str]:
    """Resolve a file in the active Room directory -> ``(mode, path, mime_type)``."""
    with _operation():
        parts = _relative(relative_path)
        mode, root = active_room_dir()
        target = _safe_path(root.joinpath(*parts))
        if not target.is_relative_to(root) or not target.is_file():
            raise RoomError("not_found", f"Room file not found: {relative_path}")
        mime = _SERVABLE_MIME.get(target.suffix.lower())
        if not mime:
            raise RoomError("invalid_file_type", "Unsupported room asset type.")
        return mode, target, mime


def resolve_asset_file(relative_path: str) -> tuple[Path, str]:
    """Resolve a file inside ``data/room/assets/`` -> ``(path, mime_type)``."""
    with _operation():
        parts = _relative(relative_path)
        root = assets_root()
        target = _safe_path(root.joinpath(*parts))
        if not target.is_relative_to(root) or not target.is_file():
            raise RoomError("not_found", f"Room asset not found: {relative_path}")
        mime = _SERVABLE_MIME.get(target.suffix.lower())
        if not mime:
            raise RoomError("invalid_file_type", "Unsupported room asset type.")
        return target, mime


def status() -> dict:
    with _operation():
        mode, active = active_room_dir()
        draft = _area_dir("draft", required=False)
        current = _area_dir("current", required=False)
        previous = _area_dir("previous", required=False)
        assets = assets_root()
        updated_at = None
        if mode == "custom" and (current / "index.html").is_file():
            updated_at = datetime.fromtimestamp(
                (current / "index.html").stat().st_mtime, tz=TZ,
            ).isoformat()
        return {
            "mode": mode,
            "edit_enabled": room_edit_enabled(),
            "has_draft": draft.is_dir() and bool(_walk_files(draft)),
            "has_current": (current / "index.html").is_file(),
            "has_previous": (previous / "index.html").is_file(),
            "updated_at": updated_at,
            "assets": [rel for rel, _, _ in _walk_files(assets)],
            "source_areas": [
                area for area, present in (
                    ("default", (default_room_root() / "index.html").is_file()),
                    ("draft", draft.is_dir() and bool(_walk_files(draft))),
                    ("current", (current / "index.html").is_file()),
                    ("previous", (previous / "index.html").is_file()),
                ) if present
            ],
        }


def list_files(
    *, area: str = "current", path: str | None = None, offset: int = 0, limit: int = MAX_LIST_RESULTS,
) -> dict:
    with _operation():
        root = _area_dir(area, required=True)
        files = _walk_files(root)
        if path:
            prefix = "/".join(_relative(path))
            files = [
                item for item in files
                if item[0] == prefix or item[0].startswith(prefix + "/")
            ]
        total = len(files)
        sliced = files[offset:offset + limit]
        end = offset + len(sliced)
        return {
            "files": [{"path": rel, "bytes": size} for rel, _, size in sliced],
            "offset": offset,
            "count": len(sliced),
            "total": total,
            "complete": end >= total,
            "next_offset": end if end < total else None,
        }


def search_files(
    query: str, *, area: str = "current", path: str | None = None,
    offset: int = 0, limit: int = MAX_SEARCH_RESULTS,
) -> dict:
    if not isinstance(query, str) or not query or len(query) > MAX_SEARCH_QUERY_CHARS:
        raise RoomError("invalid_arguments", "query must be a nonempty string up to 512 chars.")
    with _operation():
        root = _area_dir(area, required=True)
        files = _walk_files(root)
        if path:
            prefix = "/".join(_relative(path))
            files = [
                item for item in files
                if item[0] == prefix or item[0].startswith(prefix + "/")
            ]
        needle = query.casefold()
        matches: list[dict] = []
        skipped: list[str] = []
        for rel, full, _ in files:
            if full.suffix.lower() not in _ALLOWED_TEXT_SUFFIXES:
                skipped.append(rel)
                continue
            try:
                text = full.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                skipped.append(rel)
                continue
            for line_no, line in enumerate(text.splitlines(), 1):
                if needle in line.casefold():
                    matches.append({
                        "path": rel,
                        "line": line_no,
                        "excerpt": line[:MAX_SEARCH_EXCERPT_CHARS],
                    })
        total = len(matches)
        sliced = matches[offset:offset + limit]
        end = offset + len(sliced)
        return {
            "matches": sliced,
            "skipped_non_text_paths": skipped,
            "offset": offset,
            "count": len(sliced),
            "total": total,
            "complete": end >= total,
            "next_offset": end if end < total else None,
        }


def read_file(
    rel_path: str, *, area: str = "current", offset: int = 0, limit: int = MAX_READ_CHARS,
) -> dict:
    with _operation():
        root = _area_dir(area, required=True)
        target = _file_in(root, rel_path)
        if not target.is_file():
            raise RoomError("not_found", f"Room file does not exist: {area}/{rel_path}")
        if target.suffix.lower() not in _ALLOWED_TEXT_SUFFIXES:
            raise RoomError("non_text_file", f"File is not UTF-8 text: {rel_path}")
        text = target.read_text(encoding="utf-8")
        chunk = text[offset:offset + limit]
        end = offset + len(chunk)
        return {
            "path": "/".join(_relative(rel_path)),
            "content": chunk,
            "bytes": len(text.encode("utf-8")),
            "total_chars": len(text),
            "offset": offset,
            "truncated": end < len(text),
            "complete": end >= len(text),
            "next_offset": end if end < len(text) else None,
        }


# ── Draft editing ────────────────────────────────────────────────────────────


def seed_draft(*, source: str = "auto", overwrite: bool = False) -> dict:
    """Copy ``current`` (or ``default``) into ``draft`` as a starting point."""
    with _operation():
        require_room_edit()
        draft = _area_dir("draft", required=False)
        if draft.is_dir() and _walk_files(draft) and not overwrite:
            return {
                "action": "seed_draft",
                "seeded": False,
                "source": "existing_draft",
                "files": [rel for rel, _, _ in _walk_files(draft)],
                "state_changed": False,
            }
        if source == "auto":
            src_mode, src_root = active_room_dir()
        elif source in {"default", "current", "previous"}:
            src_mode = source
            src_root = _area_dir(source, required=True)
        else:
            raise RoomError("invalid_arguments", "source must be auto, default, current, or previous")
        staging = room_root() / f".draft.seed.{os.getpid()}"
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        try:
            _copy_tree(src_root, staging)
            _replace_tree(draft, staging)
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
        return {
            "action": "seed_draft",
            "seeded": True,
            "source": src_mode,
            "files": [rel for rel, _, _ in _walk_files(draft)],
            "state_changed": True,
        }


def scaffold_draft(files: dict[str, str]) -> dict:
    """Replace or create multiple files in ``draft/`` atomically."""
    if not isinstance(files, dict) or not files:
        raise RoomError("invalid_arguments", "files must contain at least one file")
    with _operation():
        require_room_edit()
        if len(files) > MAX_ROOM_FILES:
            raise RoomError("quota_exceeded", f"Room draft cannot exceed {MAX_ROOM_FILES} files.")
        prepared: dict[str, bytes] = {}
        total_bytes = 0
        for rel, content in files.items():
            norm = "/".join(_relative(rel))
            _check_text_suffix(norm)
            encoded = _encode_text(content)
            total_bytes += len(encoded)
            prepared[norm] = encoded
        if total_bytes > MAX_ROOM_BYTES:
            raise RoomError("quota_exceeded", f"Room draft cannot exceed {MAX_ROOM_BYTES} bytes total.")
        draft = _area_dir("draft", required=False)
        draft.mkdir(parents=True, exist_ok=True)
        written: list[str] = []
        for norm, data in prepared.items():
            target = _file_in(draft, norm)
            _atomic_write_bytes(target, data)
            written.append(norm)
        return {"created_paths": sorted(written), "state_changed": True}


def create_file(rel_path: str, content: str) -> dict:
    with _operation():
        require_room_edit()
        norm = "/".join(_relative(rel_path))
        _check_text_suffix(norm)
        encoded = _encode_text(content)
        draft = _area_dir("draft", required=False)
        draft.mkdir(parents=True, exist_ok=True)
        target = _file_in(draft, norm)
        if target.exists():
            raise RoomError("already_exists", f"Draft file already exists: {norm}")
        _check_draft_quota(draft, new_size=len(encoded))
        _atomic_write_bytes(target, encoded)
        return {"bytes": len(encoded), "state_changed": True}


def write_file(rel_path: str, content: str) -> dict:
    with _operation():
        require_room_edit()
        norm = "/".join(_relative(rel_path))
        _check_text_suffix(norm)
        encoded = _encode_text(content)
        draft = _area_dir("draft", required=False)
        draft.mkdir(parents=True, exist_ok=True)
        target = _file_in(draft, norm)
        _check_draft_quota(draft, replacing=target, new_size=len(encoded))
        _atomic_write_bytes(target, encoded)
        return {"bytes": len(encoded), "state_changed": True}


def append_file(rel_path: str, content: str) -> dict:
    with _operation():
        require_room_edit()
        norm = "/".join(_relative(rel_path))
        _check_text_suffix(norm)
        draft = _area_dir("draft", required=True)
        target = _file_in(draft, norm)
        if not target.is_file():
            raise RoomError("not_found", f"Draft file does not exist: {norm}")
        existing = target.read_text(encoding="utf-8")
        encoded = _encode_text(existing + content)
        _check_draft_quota(draft, replacing=target, new_size=len(encoded))
        _atomic_write_bytes(target, encoded)
        return {"bytes": len(encoded), "state_changed": True}


def edit_file(rel_path: str, old_text: str, new_text: str) -> dict:
    return edit_file_batch(rel_path, [(old_text, new_text)])


def edit_file_batch(rel_path: str, edits: list[tuple[str, str]]) -> dict:
    if not isinstance(edits, list) or not edits:
        raise RoomError("invalid_arguments", "edits must be a nonempty list")
    for idx, pair in enumerate(edits):
        if not isinstance(pair, (tuple, list)) or len(pair) != 2:
            raise RoomError("invalid_arguments", f"edit #{idx + 1} must contain old_text and new_text")
        old_text, new_text = pair
        if not isinstance(old_text, str) or not old_text:
            raise RoomError("invalid_arguments", f"edit #{idx + 1}: old_text must be a nonempty string")
        if not isinstance(new_text, str):
            raise RoomError("invalid_arguments", f"edit #{idx + 1}: new_text must be a string")
    with _operation():
        require_room_edit()
        norm = "/".join(_relative(rel_path))
        _check_text_suffix(norm)
        draft = _area_dir("draft", required=True)
        target = _file_in(draft, norm)
        if not target.is_file():
            raise RoomError("not_found", f"Draft file does not exist: {norm}")
        existing = target.read_text(encoding="utf-8")
        updated = existing
        for idx, (old_text, new_text) in enumerate(edits):
            first = updated.find(old_text)
            if first == -1 or updated.find(old_text, first + 1) != -1:
                prefix = f"edit #{idx + 1}: " if len(edits) > 1 else ""
                raise RoomError("edit_mismatch", f"{prefix}old_text must occur exactly once in the file.")
            updated = updated[:first] + new_text + updated[first + len(old_text):]
        encoded = _encode_text(updated)
        _check_draft_quota(draft, replacing=target, new_size=len(encoded))
        _atomic_write_bytes(target, encoded)
        res = {"bytes": len(encoded), "state_changed": updated != existing}
        if len(edits) > 1:
            res["edits_applied"] = len(edits)
        return res


def remove_file(rel_path: str) -> dict:
    with _operation():
        require_room_edit()
        norm = "/".join(_relative(rel_path))
        draft = _area_dir("draft", required=True)
        target = _file_in(draft, norm)
        if not target.is_file():
            raise RoomError("not_found", f"Draft file does not exist: {norm}")
        target.unlink()
        return {"removed": norm, "state_changed": True}


# ── Publish / Rollback / Reset ───────────────────────────────────────────────


_HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->")
_SCRIPT_OPEN_RE = re.compile(r"<script\b(?![^>]*/>)[^>]*>", re.I)
_SCRIPT_CLOSE_RE = re.compile(r"</script\s*>", re.I)
_STYLE_OPEN_RE = re.compile(r"<style\b(?![^>]*/>)[^>]*>", re.I)
_STYLE_CLOSE_RE = re.compile(r"</style\s*>", re.I)
_LOCAL_REF_RE = re.compile(
    r"""<(?:script|link)\b[^>]*?\b(?:src|href)\s*=\s*["']([^"'#?]+)["']""",
    re.I,
)
_EXT_REF_RE = re.compile(
    r"""<(?:script|link|img)\b[^>]*?\b(?:src|href)\s*=\s*["'](https?://[^"']+)["']""",
    re.I,
)
_ASSET_REF_RE = re.compile(
    r"""(?:assetsBase[^"'`]{0,12}|["'./])assets/([A-Za-z0-9._-]+)""",
)


def _validate_room_draft(draft: Path) -> list[str]:
    """Run fast structural checks (failing on broken HTML) and return advisory warnings."""
    warnings: list[str] = []
    draft_files = {rel for rel, _, _ in _walk_files(draft)}
    existing_assets = {rel for rel, _, _ in _walk_files(assets_root())}

    for rel, full, _ in _walk_files(draft):
        if full.suffix.lower() not in {".html", ".htm"}:
            continue
        try:
            raw = full.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise RoomError("invalid_entry", f"room/draft/{rel} must be valid UTF-8.") from exc
        stripped = _HTML_COMMENT_RE.sub("", raw)
        if len(_SCRIPT_OPEN_RE.findall(stripped)) != len(_SCRIPT_CLOSE_RE.findall(stripped)):
            raise RoomError(
                "invalid_entry",
                f"room/draft/{rel} has mismatched <script> / </script> tags.",
            )
        if len(_STYLE_OPEN_RE.findall(stripped)) != len(_STYLE_CLOSE_RE.findall(stripped)):
            raise RoomError(
                "invalid_entry",
                f"room/draft/{rel} has mismatched <style> / </style> tags.",
            )
        for ref in _LOCAL_REF_RE.findall(stripped):
            clean = ref.strip()
            if (
                not clean
                or clean.startswith(("/", "http://", "https://", "//", "data:", "blob:", "../", "assets/", "./assets/"))
                or "${" in clean
            ):
                continue
            rel_ref = clean[2:] if clean.startswith("./") else clean
            if rel_ref not in draft_files:
                raise RoomError(
                    "invalid_entry",
                    f"room/draft/{rel} references missing draft file: {clean}",
                )
        for ext_url in _EXT_REF_RE.findall(stripped):
            warnings.append(f"External URL blocked by Room CSP ('self' only): {ext_url[:100]}")
        for asset_name in dict.fromkeys(_ASSET_REF_RE.findall(stripped)):
            if asset_name not in existing_assets and f"assets/{asset_name}" not in draft_files:
                warnings.append(f"Referenced room asset not found in data/room/assets/: {asset_name}")
    return warnings[:12]


def publish(*, require_edit_permission: bool = True) -> dict:
    """Publish ``draft/`` -> ``current/``, backing up prior ``current/`` to ``previous/``."""
    with _operation():
        if require_edit_permission:
            require_room_edit()
        draft = _area_dir("draft", required=True)
        index = draft / "index.html"
        if not index.is_file():
            raise RoomError("missing_entry", "room/draft/index.html is required before publishing.")
        try:
            html_text = index.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise RoomError("invalid_entry", "room/draft/index.html must be valid UTF-8.") from exc
        if not html_text.strip():
            raise RoomError("invalid_entry", "room/draft/index.html cannot be empty.")
        warnings = _validate_room_draft(draft)

        root = room_root()
        current = _area_dir("current", required=False)
        previous = _area_dir("previous", required=False)
        staging = root / f".current.stage.{os.getpid()}"
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        try:
            _copy_tree(draft, staging)
            if (current / "index.html").is_file():
                prev_stage = root / f".previous.stage.{os.getpid()}"
                if prev_stage.exists():
                    shutil.rmtree(prev_stage, ignore_errors=True)
                try:
                    _copy_tree(current, prev_stage)
                    _replace_tree(previous, prev_stage)
                finally:
                    if prev_stage.exists():
                        shutil.rmtree(prev_stage, ignore_errors=True)
            _replace_tree(current, staging)
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)

        _notify_room_updated()
        result = {
            "action": "publish",
            "mode": "custom",
            "files": [rel for rel, _, _ in _walk_files(current)],
            "has_previous": (previous / "index.html").is_file(),
            "state_changed": True,
        }
        if warnings:
            result["warnings"] = warnings
        return result


def rollback() -> dict:
    """Restore ``previous/`` as ``current/`` (swapping current into previous)."""
    with _operation():
        root = room_root()
        current = _area_dir("current", required=False)
        previous = _area_dir("previous", required=False)
        if not (previous / "index.html").is_file():
            raise RoomError("not_found", "No previous room version is available to roll back to.")
        next_current = root / f".rollback.cur.{os.getpid()}"
        next_previous = root / f".rollback.prev.{os.getpid()}"
        for p in (next_current, next_previous):
            if p.exists():
                shutil.rmtree(p, ignore_errors=True)
        try:
            _copy_tree(previous, next_current)
            had_current = (current / "index.html").is_file()
            if had_current:
                _copy_tree(current, next_previous)
            _replace_tree(current, next_current)
            if had_current:
                _replace_tree(previous, next_previous)
            else:
                shutil.rmtree(previous, ignore_errors=True)
        finally:
            for p in (next_current, next_previous):
                if p.exists():
                    shutil.rmtree(p, ignore_errors=True)
        _notify_room_updated()
        return {"action": "rollback", "mode": "custom", "state_changed": True}


def reset_to_default() -> dict:
    """Switch back to built-in default Room, preserving current as ``previous/``."""
    with _operation():
        root = room_root()
        current = _area_dir("current", required=False)
        previous = _area_dir("previous", required=False)
        if not (current / "index.html").is_file():
            return {"action": "reset_default", "mode": "default", "state_changed": False}
        prev_stage = root / f".reset.prev.{os.getpid()}"
        if prev_stage.exists():
            shutil.rmtree(prev_stage, ignore_errors=True)
        try:
            _copy_tree(current, prev_stage)
            _replace_tree(previous, prev_stage)
            shutil.rmtree(current, ignore_errors=True)
        finally:
            if prev_stage.exists():
                shutil.rmtree(prev_stage, ignore_errors=True)
        _notify_room_updated()
        return {
            "action": "reset_default",
            "mode": "default",
            "has_previous": (previous / "index.html").is_file(),
            "state_changed": True,
        }


def save_asset(filename: str, data: bytes) -> dict:
    """Persist a binary or text asset under ``data/room/assets/``."""
    with _operation():
        norm = "/".join(_relative(filename))
        suffix = Path(norm).suffix.lower()
        if suffix not in _SERVABLE_MIME:
            raise RoomError("invalid_file_type", f"Unsupported room asset extension: {suffix}")
        if len(data) > 5 * 1024 * 1024:
            raise RoomError("quota_exceeded", "Room asset cannot exceed 5 MB.")
        root = assets_root()
        root.mkdir(parents=True, exist_ok=True)
        target = _file_in(root, norm)
        _atomic_write_bytes(target, data)
        return {"path": norm, "bytes": len(data)}


# ── Lightweight Room KV state ────────────────────────────────────────────────


def read_state() -> dict:
    with _operation():
        sf = state_file()
        if not sf.is_file():
            return {}
        try:
            parsed = json.loads(sf.read_text(encoding="utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}


def write_state(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise RoomError("invalid_arguments", "Room state must be a JSON object.")
    encoded = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    if len(encoded) > MAX_STATE_BYTES:
        raise RoomError("quota_exceeded", f"Room state exceeds {MAX_STATE_BYTES} bytes.")
    with _operation():
        _atomic_write_bytes(state_file(), encoded)
        return payload


def patch_state(updates: dict) -> dict:
    if not isinstance(updates, dict):
        raise RoomError("invalid_arguments", "Room state patch must be a JSON object.")
    with _operation():
        current = read_state()
        merged = dict(current)
        for key, value in updates.items():
            if not isinstance(key, str) or not key or len(key) > 120:
                raise RoomError("invalid_arguments", "State keys must be 1-120 character strings.")
            if value is None:
                merged.pop(key, None)
            else:
                merged[key] = value
        return write_state(merged)


def _notify_room_updated() -> None:
    """Best-effort broadcast to connected WebSocket clients so the Room iframe refreshes."""
    try:
        from mochi.transport.web import notify_room_updated
        notify_room_updated()
    except Exception:
        log.debug("Room update WS notification skipped", exc_info=True)
