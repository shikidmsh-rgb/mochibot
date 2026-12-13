"""Credential and payload encryption at rest using Fernet.

Uses a standalone random key stored at ``data/.secret_key`` (independent of
``ADMIN_TOKEN``).  When upgrading an existing database that already contains
legacy data encrypted with ``ADMIN_TOKEN``, the legacy PBKDF2-derived key is
verified against all existing encrypted entries and persisted once to
``data/.secret_key``.  Subsequent runs use ``data/.secret_key`` exclusively.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

# Legacy key derivation parameters (used only for one-time migration).
_PBKDF2_SALT = b"mochibot-admin-key-v1"
_PBKDF2_ITERATIONS = 480_000

try:
    from cryptography.fernet import Fernet, InvalidToken
    _HAS_CRYPTO = True
except ImportError:
    _HAS_CRYPTO = False
    Fernet = None  # type: ignore[misc,assignment]
    InvalidToken = Exception  # type: ignore[misc,assignment]


class CryptoError(RuntimeError):
    """Raised when encryption, decryption, or key initialization fails."""


_lock = threading.Lock()
_fernet_instance: "Fernet | None" = None
_cached_key_path: Path | None = None


def secret_key_path() -> Path:
    """Return the path to the standalone encryption key beside the database."""
    from mochi import db
    return Path(db.DB_PATH).parent / ".secret_key"


def reset_crypto_cache() -> None:
    """Clear the cached Fernet instance (mainly for isolated tests)."""
    global _fernet_instance, _cached_key_path
    with _lock:
        _fernet_instance = None
        _cached_key_path = None


def _derive_legacy_key(admin_token: str) -> bytes:
    """Derive the legacy Fernet key from ADMIN_TOKEN via PBKDF2-HMAC-SHA256."""
    dk = hashlib.pbkdf2_hmac(
        "sha256", admin_token.encode(), _PBKDF2_SALT, _PBKDF2_ITERATIONS,
    )
    return base64.urlsafe_b64encode(dk)


def _validate_fernet_key(key_bytes: bytes, key_path: Path) -> "Fernet":
    """Validate raw key bytes and construct a Fernet instance."""
    if not key_bytes:
        raise CryptoError(
            f"加密密钥文件 {key_path} 为空，请从备份恢复；禁止自动覆盖。"
        )
    try:
        return Fernet(key_bytes)
    except (ValueError, TypeError) as exc:
        raise CryptoError(
            f"加密密钥文件 {key_path} 已损坏或格式无效，请从备份恢复；禁止自动覆盖。"
        ) from exc


def _read_key_file(key_path: Path) -> bytes:
    """Read and strip the key bytes from an existing key file."""
    if key_path.is_dir():
        raise CryptoError(
            f"加密密钥路径 {key_path} 是目录而非文件，请检查 data/ 目录；禁止自动覆盖。"
        )
    try:
        raw = key_path.read_bytes()
    except OSError as exc:
        raise CryptoError(
            f"无法读取加密密钥文件 {key_path}，请检查文件权限或完整性；禁止自动覆盖。"
        ) from exc
    return raw.strip()


def _read_key_file_with_retry(key_path: Path, attempts: int = 10, delay: float = 0.05) -> bytes:
    """Read a concurrently created key file, waiting briefly if still flushing."""
    raw = b""
    for _ in range(attempts):
        raw = _read_key_file(key_path)
        if raw:
            return raw
        time.sleep(delay)
    return raw


def _persist_secret_key(key_path: Path, key_bytes: bytes) -> bytes:
    """Atomically create key_path without ever overwriting an existing file.

    Returns the effective key bytes on disk (ours if we won the race, or the
    existing file's bytes if another process created it concurrently).
    """
    try:
        key_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise CryptoError(f"无法创建数据目录 {key_path.parent}，无法保存加密密钥。") from exc

    tmp_path = key_path.parent / f".secret_key.{os.getpid()}.{secrets.token_hex(8)}.tmp"
    try:
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError as exc:
        raise CryptoError(f"无法在 {key_path.parent} 创建临时密钥文件。") from exc

    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(key_bytes + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
        if os.name != "nt":
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
        try:
            os.link(str(tmp_path), str(key_path))
            return key_bytes
        except FileExistsError:
            return _read_key_file_with_retry(key_path)
        except OSError:
            # Fallback for filesystems without hard-link support (e.g. some NAS/FUSE mounts).
            try:
                direct_fd = os.open(
                    str(key_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600,
                )
            except FileExistsError:
                return _read_key_file_with_retry(key_path)
            except OSError as exc:
                raise CryptoError(f"无法写入加密密钥文件 {key_path}。") from exc
            try:
                with os.fdopen(direct_fd, "wb") as handle:
                    handle.write(key_bytes + b"\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                if os.name != "nt":
                    try:
                        os.chmod(key_path, 0o600)
                    except OSError:
                        pass
                return key_bytes
            except BaseException:
                try:
                    if key_path.exists() and key_path.stat().st_size == 0:
                        key_path.unlink()
                except OSError:
                    pass
                raise
    finally:
        try:
            tmp_path.unlink()
        except OSError:
            pass


def is_encrypted(value: str) -> bool:
    """Return whether *value* has the binary structure of a valid Fernet token."""
    if not isinstance(value, str) or len(value) < 100 or len(value) % 4 != 0:
        return False
    if not value.isascii():
        return False
    try:
        raw = base64.urlsafe_b64decode(value.encode("ascii"))
    except (ValueError, binascii.Error):
        return False
    # Fernet v0x80: 1B version + 8B timestamp + 16B IV + (16*k B, k>=1) ciphertext + 32B HMAC
    if len(raw) < 73 or raw[0] != 0x80 or (len(raw) - 57) % 16 != 0:
        return False
    return base64.urlsafe_b64encode(raw).decode("ascii") == value


def stored_is_encrypted(value: str) -> bool:
    """Never silently migrate a damaged Fernet envelope as legacy plaintext."""
    if is_encrypted(value):
        return True
    # The first 12 base64 characters encode the version and Unix timestamp.
    # An intact header survives truncation, including missing base64 padding.
    candidate = value.strip()
    if len(candidate) >= 12 and candidate.startswith("gA"):
        try:
            header = base64.b64decode(candidate[:12], altchars=b"-_", validate=True)
        except ValueError:
            return False
        if (
            len(header) == 9 and header[0] == 0x80
            and 946684800 <= int.from_bytes(header[1:], "big") < 4102444800  # 2000–2100
        ):
            raise CryptoError(
                "数据库中有疑似损坏的加密数据，已停止迁移。"
                "请保留原数据库和密钥，检查或恢复完整备份。"
            )
    return False


def _collect_existing_ciphertexts(db_path: Path) -> list[tuple[str, str]]:
    """Scan all database tables that store Fernet-encrypted values (read-only)."""
    if not db_path.exists():
        return []

    try:
        conn = sqlite3.connect(
            db_path.resolve().as_uri() + "?mode=ro", uri=True,
        )
    except sqlite3.Error:
        try:
            conn = sqlite3.connect(str(db_path))
        except sqlite3.Error as exc:
            raise CryptoError(
                f"无法读取数据库 {db_path} 以检查已有加密数据，请检查文件状态。"
            ) from exc

    ciphertexts: list[tuple[str, str]] = []
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "model_registry" in tables:
            for name, api_key in conn.execute(
                "SELECT name, api_key FROM model_registry "
                "WHERE api_key IS NOT NULL AND api_key != ''"
            ).fetchall():
                if isinstance(api_key, str) and stored_is_encrypted(api_key):
                    ciphertexts.append((f"model_registry:{name}", api_key))

        if "skill_config" in tables:
            for skill_name, key, value in conn.execute(
                "SELECT skill_name, key, value FROM skill_config "
                "WHERE value IS NOT NULL AND value != ''"
            ).fetchall():
                if not isinstance(value, str):
                    continue
                if stored_is_encrypted(value):
                    ciphertexts.append((f"skill_config:{skill_name}.{key}", value))
                elif skill_name == "_image_generation" and key == "config":
                    try:
                        cfg = json.loads(value)
                    except ValueError:
                        continue
                    if isinstance(cfg, dict):
                        img_key = cfg.get("api_key")
                        if isinstance(img_key, str) and stored_is_encrypted(img_key):
                            ciphertexts.append(
                                ("skill_config:_image_generation.config.api_key", img_key),
                            )
                elif skill_name == "_transport:wechat" and key == "reply_context":
                    try:
                        saved = json.loads(value)
                    except ValueError:
                        continue
                    if isinstance(saved, dict):
                        wx_token = saved.get("token")
                        if isinstance(wx_token, str) and stored_is_encrypted(wx_token):
                            ciphertexts.append(
                                ("skill_config:_transport:wechat.reply_context.token", wx_token),
                            )

        if "conversation_inputs" in tables:
            for row_id, payload in conn.execute(
                "SELECT id, payload FROM conversation_inputs "
                "WHERE payload IS NOT NULL AND payload != ''"
            ).fetchall():
                if isinstance(payload, str) and stored_is_encrypted(payload):
                    ciphertexts.append((f"conversation_inputs:{row_id}", payload))
    except sqlite3.Error as exc:
        raise CryptoError(
            f"读取数据库 {db_path} 中的已有加密数据时失败，已中止初始化以避免破坏数据。"
        ) from exc
    finally:
        conn.close()

    return ciphertexts


def _verify_ciphertexts(
    fernet: "Fernet", ciphertexts: list[tuple[str, str]],
) -> list[str]:
    """Return labels of any ciphertexts that *fernet* fails to decrypt."""
    failed: list[str] = []
    for label, token in ciphertexts:
        try:
            fernet.decrypt(token.encode("ascii"))
        except (InvalidToken, ValueError, UnicodeEncodeError):
            failed.append(label)
    return failed


def _register_key_redaction(key_bytes: bytes) -> None:
    """Register the key string with runtime_trace so it is never leaked in traces."""
    try:
        from mochi.runtime_trace import register_secret
        register_secret(key_bytes.decode("ascii"))
    except Exception:
        pass


def init_crypto(*, persist: bool = True) -> "Fernet":
    """Initialize and return the active Fernet instance.

    - Reuses ``data/.secret_key`` if present and valid (verified against any
      existing encrypted rows in the database).
    - If ``data/.secret_key`` is absent and encrypted data already exists in
      the database, performs a one-time migration using the legacy
      ``ADMIN_TOKEN`` PBKDF2 key after verifying it decrypts all existing rows.
    - If ``data/.secret_key`` is absent and no encrypted data exists, generates
      and atomically persists a fresh random Fernet key.
    - Never overwrites a corrupted/unreadable key file and never generates a
      replacement key when encrypted data already exists.
    """
    global _fernet_instance, _cached_key_path

    if not _HAS_CRYPTO:
        raise CryptoError(
            "未安装 cryptography 依赖，无法进行加密或解密。请运行 pip install cryptography。"
        )

    # Ensure .env is loaded into os.environ once without overriding later test env patches.
    import mochi.config  # noqa: F401
    from mochi import db

    db_path = Path(db.DB_PATH)
    key_path = db_path.parent / ".secret_key"
    resolved_key_path = key_path.resolve()

    with _lock:
        if _fernet_instance is not None and _cached_key_path == resolved_key_path:
            return _fernet_instance

        # Case 1: Key file already exists — load, validate, and verify.
        if os.path.lexists(key_path):
            key_bytes = _read_key_file(key_path)
            fernet = _validate_fernet_key(key_bytes, key_path)
            existing = _collect_existing_ciphertexts(db_path)
            if existing:
                failed = _verify_ciphertexts(fernet, existing)
                if failed:
                    raise CryptoError(
                        f"加密密钥文件 {key_path} 与数据库中的已加密数据不匹配"
                        f"（{len(failed)} 项无法解密）。请从备份恢复原有 data/.secret_key；"
                        "未覆盖或修改任何数据。"
                    )
            _register_key_redaction(key_bytes)
            _fernet_instance = fernet
            _cached_key_path = resolved_key_path
            return fernet

        # Case 2: Key file does not exist yet — inspect DB for existing encrypted data.
        existing = _collect_existing_ciphertexts(db_path)

        if existing:
            legacy_token = os.environ.get("ADMIN_TOKEN", "")
            if not legacy_token:
                raise CryptoError(
                    f"检测到数据库中存在 {len(existing)} 项已加密数据，但缺少加密密钥文件 {key_path}，"
                    "且未配置可用于一次性迁移的原 ADMIN_TOKEN。"
                    "请从备份恢复 data/.secret_key；若从旧版本升级，请在 .env 中保留原有 ADMIN_TOKEN 后重启。"
                    "未生成替代密钥。"
                )

            legacy_key = _derive_legacy_key(legacy_token)
            legacy_fernet = Fernet(legacy_key)
            failed = _verify_ciphertexts(legacy_fernet, existing)
            if failed:
                raise CryptoError(
                    f"检测到数据库中存在已加密数据，但缺少 {key_path}，"
                    f"且当前 ADMIN_TOKEN 无法解密已有数据（{len(failed)} 项失败）。"
                    "请恢复原有 data/.secret_key 或原 ADMIN_TOKEN；未生成替代密钥。"
                )

            if not persist:
                _register_key_redaction(legacy_key)
                return legacy_fernet

            effective_key = _persist_secret_key(key_path, legacy_key)
            fernet = _validate_fernet_key(effective_key, key_path)
            if effective_key != legacy_key:
                race_failed = _verify_ciphertexts(fernet, existing)
                if race_failed:
                    raise CryptoError(
                        f"加密密钥文件 {key_path} 与数据库中的已加密数据不匹配；未覆盖现有文件。"
                    )
            _register_key_redaction(effective_key)
            _fernet_instance = fernet
            _cached_key_path = resolved_key_path
            log.info(
                "Migrated legacy encryption key to %s (%d existing encrypted item(s) verified); "
                "ADMIN_TOKEN is now only used for remote admin authentication.",
                key_path, len(existing),
            )
            return fernet

        # Case 3: Fresh installation (no key file and no existing encrypted data).
        if not persist:
            raise CryptoError(
                f"尚未初始化加密密钥文件 {key_path}。"
            )

        new_key = Fernet.generate_key()
        effective_key = _persist_secret_key(key_path, new_key)
        fernet = _validate_fernet_key(effective_key, key_path)
        _register_key_redaction(effective_key)
        _fernet_instance = fernet
        _cached_key_path = resolved_key_path
        log.info("Initialized standalone encryption key at %s", key_path)
        return fernet


def encrypt_api_key(plaintext: str) -> str:
    """Encrypt a sensitive value for storage. Never falls back to plaintext."""
    if not plaintext:
        return ""
    f = init_crypto()
    try:
        return f.encrypt(plaintext.encode("utf-8")).decode("ascii")
    except Exception as exc:
        raise CryptoError("数据加密失败，已拒绝保存。") from exc


def decrypt_api_key(ciphertext: str) -> str:
    """Decrypt a stored sensitive value.

    Empty strings and legacy unencrypted plaintexts pass through.
    Encrypted values that fail decryption always raise ``CryptoError`` so
    decryption failures are never mistaken for missing credentials.
    """
    if not ciphertext:
        return ""
    if not stored_is_encrypted(ciphertext):
        return ciphertext
    f = init_crypto()
    try:
        return f.decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeDecodeError) as exc:
        raise CryptoError(
            "已保存的加密数据无法解密，请检查 data/.secret_key 是否完整且与数据库匹配。"
        ) from exc
