"""Admin portal — DB helpers for model registry, tier assignments, runtime config.

DB is the runtime source of truth. The portal exposes only product-level
preferences; internal values remain registered for typed legacy overrides.
"""

import logging
import json
import os
import re
from datetime import datetime
from urllib.parse import urlsplit

from mochi.config import (
    TZ,
    MAIN_PROVIDER, MAIN_API_PROTOCOL, MAIN_API_KEY, MAIN_MODEL, MAIN_BASE_URL,
)
from mochi.db import _connect
from mochi.admin.admin_crypto import (
    CryptoError, encrypt_api_key, decrypt_api_key, is_encrypted,
)
from mochi.llm import MODEL_PROTOCOL_PROVIDERS, VALID_AUTH_TYPES
from mochi.native_payload import NativeOptions

log = logging.getLogger(__name__)

_VALID_TIERS = frozenset({"lite", "main"})
_TIER_ORDER = ("main", "lite")
_VALID_PROVIDERS = frozenset({"openai", "anthropic", "gemini"})
_CHATGPT_OAUTH_BASE_URL = "https://api.openai.com/v1"

__KEEP__ = "__KEEP__"


def _normalize_base_url(base_url: str) -> str:
    return (base_url or "").strip().rstrip("/")


def _is_supported_model(
    provider: str, base_url: str, api_protocol: str | None = None,
    auth_type: str = "api_key",
) -> bool:
    provider = (provider or "").strip().lower()
    auth_type = (auth_type or "api_key").strip().lower()
    if auth_type not in VALID_AUTH_TYPES:
        return False
    if api_protocol is not None and MODEL_PROTOCOL_PROVIDERS.get(api_protocol) != provider:
        return False
    normalized = _normalize_base_url(base_url)
    if auth_type == "chatgpt_oauth":
        return (
            provider == "openai"
            and api_protocol in (None, "responses")
            and normalized in ("", _CHATGPT_OAUTH_BASE_URL)
        )
    if provider not in _VALID_PROVIDERS or not normalized:
        return provider in _VALID_PROVIDERS
    if re.search(r"[\x00-\x1f\x7f]", normalized):
        return False
    try:
        parsed = urlsplit(normalized)
        hostname = parsed.hostname or ""
        port = parsed.port
        path_lower = parsed.path.rstrip("/").lower()
        return (
            parsed.scheme == "https"
            and bool(hostname)
            and re.fullmatch(r"[A-Za-z0-9.:-]+", hostname) is not None
            and (port is None or 1 <= port <= 65535)
            and parsed.username is None
            and parsed.password is None
            and not parsed.query
            and not parsed.fragment
            and not path_lower.endswith(("/chat/completions", "/responses", "/messages"))
            and not (provider == "gemini" and (path_lower.endswith("/openai") or ":generatecontent" in path_lower))
        )
    except ValueError:
        return False


# ═══════════════════════════════════════════════════════════════════════════
# Model Registry
# ═══════════════════════════════════════════════════════════════════════════

def list_models(*, mask_keys: bool = True) -> list[dict]:
    """List all model registry entries."""
    from mochi.chatgpt_oauth import is_connected_and_ready
    oauth_ready = is_connected_and_ready()
    conn = _connect()
    rows = conn.execute(
        "SELECT name, provider, api_protocol, auth_type, model, api_key, base_url, native_options, created_at, updated_at "
        "FROM model_registry ORDER BY name"
    ).fetchall()
    conn.close()
    result = []
    for r in rows:
        d = dict(r)
        auth_type = (d.get("auth_type") or "api_key").strip().lower()
        d["auth_type"] = auth_type
        d["native_options"] = NativeOptions.from_dict(
            json.loads(d["native_options"]),
            api_protocol=d["api_protocol"],
            auth_type=auth_type,
        ).to_dict()
        if auth_type == "chatgpt_oauth":
            d["api_key"] = ""
            d["api_key_set"] = oauth_ready
        elif mask_keys and d.get("api_key"):
            d["api_key"] = "***"
            d["api_key_set"] = True
        elif mask_keys:
            d["api_key_set"] = False
            d["api_key"] = ""
        d["supported"] = _is_supported_model(
            d["provider"], d["base_url"], d["api_protocol"], auth_type,
        )
        result.append(d)
    return result


def get_model(name: str, *, mask_key: bool = False) -> dict | None:
    """Get a single model registry entry."""
    conn = _connect()
    row = conn.execute(
        "SELECT name, provider, api_protocol, auth_type, model, api_key, base_url, native_options, created_at, updated_at "
        "FROM model_registry WHERE name = ?",
        (name,),
    ).fetchone()
    conn.close()
    if not row:
        return None
    d = dict(row)
    auth_type = (d.get("auth_type") or "api_key").strip().lower()
    d["auth_type"] = auth_type
    d["native_options"] = NativeOptions.from_dict(
        json.loads(d["native_options"]),
        api_protocol=d["api_protocol"],
        auth_type=auth_type,
    ).to_dict()
    if auth_type == "chatgpt_oauth":
        from mochi.chatgpt_oauth import is_connected_and_ready
        d["api_key"] = ""
        d["api_key_set"] = is_connected_and_ready()
    elif mask_key:
        d["api_key_set"] = bool(d.get("api_key"))
        d["api_key"] = "***" if d.get("api_key") else ""
    else:
        d["api_key"] = decrypt_api_key(d.get("api_key", ""))
    return d


def upsert_model(name: str, provider: str, model: str,
                 api_key: str, base_url: str = "",
                 native_options: dict | None = None, *,
                 api_protocol: str, auth_type: str = "api_key") -> None:
    """Create or update a model registry entry.

    Pass api_key='__KEEP__' to preserve the existing key on update.
    Omitted native options retain the saved choices.
    """
    auth_type = (auth_type or "api_key").strip().lower()
    if auth_type not in VALID_AUTH_TYPES:
        raise ValueError(f"Invalid auth_type: {auth_type!r}")
    if provider not in _VALID_PROVIDERS:
        raise ValueError(f"Invalid provider: {provider!r}")
    if auth_type == "chatgpt_oauth":
        if provider != "openai" or api_protocol != "responses":
            raise ValueError("ChatGPT 订阅模型必须使用 OpenAI + Responses 协议。")
        normalized_url = _normalize_base_url(base_url)
        if normalized_url and normalized_url != _CHATGPT_OAUTH_BASE_URL:
            raise ValueError(
                "安全限制：ChatGPT 订阅模型不允许自定义 Base URL，只能使用官方 https://api.openai.com/v1。"
            )
        base_url = _CHATGPT_OAUTH_BASE_URL
        api_key = ""
    elif not _is_supported_model(provider, base_url, auth_type=auth_type):
        raise ValueError(
            "Invalid endpoint. Base URL must be an HTTPS API root without "
            "credentials, query, fragment, /chat/completions, /responses, or /messages."
        )
    from mochi.llm import validate_native_options
    base_url = _normalize_base_url(base_url)
    model = model.strip()
    now = datetime.now(TZ).isoformat()
    conn = _connect()
    try:
        existing = conn.execute(
            "SELECT api_key, native_options, auth_type FROM model_registry WHERE name = ?", (name,)
        ).fetchone()
        existing_same_auth = (
            existing is not None
            and (existing["auth_type"] or "api_key") == auth_type
        )
        options = NativeOptions.from_dict(
            json.loads(existing["native_options"])
            if native_options is None and existing_same_auth else native_options,
            api_protocol=api_protocol,
            auth_type=auth_type,
        )
        validate_native_options(provider, api_protocol, options, auth_type=auth_type)
        if auth_type == "chatgpt_oauth":
            api_key = ""
        elif api_key == __KEEP__:
            api_key = existing["api_key"] if existing_same_auth else ""
        elif api_key:
            try:
                encrypted = encrypt_api_key(api_key)
            except CryptoError as exc:
                raise ValueError(
                    f"API key encryption failed; the model was not saved: {exc}"
                ) from exc
            if encrypted == api_key or not is_encrypted(encrypted):
                raise ValueError("API key encryption failed; the model was not saved")
            api_key = encrypted
        else:
            api_key = ""
        conn.execute(
            "INSERT INTO model_registry "
            "(name, provider, api_protocol, auth_type, model, api_key, base_url, native_options, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(name) DO UPDATE SET "
            "provider=excluded.provider, model=excluded.model, api_key=excluded.api_key, "
            "api_protocol=excluded.api_protocol, auth_type=excluded.auth_type, "
            "base_url=excluded.base_url, native_options=excluded.native_options, updated_at=excluded.updated_at",
            (name, provider, api_protocol, auth_type, model, api_key, base_url, json.dumps(options.to_dict()), now, now),
        )
        conn.commit()
    finally:
        conn.close()
    log.info(
        "Upserted model: %s (provider=%s, protocol=%s, auth=%s, model=%s)",
        name, provider, api_protocol, auth_type, model,
    )


def delete_model(name: str) -> bool:
    """Delete a model. Returns True if existed. Raises if assigned to a tier."""
    conn = _connect()
    # Guard: cannot delete if assigned to a tier
    assigned = conn.execute(
        "SELECT tier FROM tier_assignments WHERE model_name = ?", (name,)
    ).fetchall()
    if assigned:
        conn.close()
        tiers = [r["tier"] for r in assigned]
        raise ValueError(f"Cannot delete model '{name}': assigned to tiers {tiers}")
    cur = conn.execute("DELETE FROM model_registry WHERE name = ?", (name,))
    conn.commit()
    conn.close()
    return cur.rowcount > 0


# ═══════════════════════════════════════════════════════════════════════════
# Seed from .env (first-run import)
# ═══════════════════════════════════════════════════════════════════════════

def seed_models_from_env() -> None:
    """Import MAIN_* (or resolved legacy CHAT_*) once into an empty registry."""
    if not MAIN_MODEL:
        return

    conn = _connect()
    has_models = conn.execute("SELECT 1 FROM model_registry LIMIT 1").fetchone()
    conn.close()
    if has_models:
        return

    provider = (MAIN_PROVIDER or "openai").strip().lower()
    if not _is_supported_model(provider, MAIN_BASE_URL, MAIN_API_PROTOCOL):
        log.error(
            "MAIN_PROVIDER '%s' is unsupported; configure an OpenAI-compatible "
            "or Anthropic model in the admin portal",
            provider,
        )
        return

    name = MAIN_MODEL
    upsert_model(
        name, provider, MAIN_MODEL, MAIN_API_KEY, MAIN_BASE_URL,
        api_protocol=MAIN_API_PROTOCOL,
    )
    set_tier_assignment("main", name)
    log.info("Seeded MAIN_* model '%s' for the main tier", name)


# ═══════════════════════════════════════════════════════════════════════════
# Tier Assignments
# ═══════════════════════════════════════════════════════════════════════════

def list_tier_assignments() -> dict[str, str]:
    """Return {tier: model_name} for all DB-assigned tiers."""
    conn = _connect()
    rows = conn.execute("SELECT tier, model_name FROM tier_assignments").fetchall()
    conn.close()
    return {r["tier"]: r["model_name"] for r in rows}


def set_tier_assignment(tier: str, model_name: str) -> None:
    """Assign a model registry entry to a tier."""
    if tier not in _VALID_TIERS:
        raise ValueError(f"Invalid tier: {tier!r}")
    # Verify model exists
    conn = _connect()
    entry = conn.execute(
        "SELECT provider, base_url, api_protocol, auth_type FROM model_registry WHERE name = ?", (model_name,)
    ).fetchone()
    if not entry:
        conn.close()
        raise ValueError(f"Model '{model_name}' not found in registry")
    if not _is_supported_model(
        entry["provider"], entry["base_url"], entry["api_protocol"],
        entry["auth_type"] or "api_key",
    ):
        conn.close()
        raise ValueError(
            f"Model '{model_name}' uses unsupported provider "
            f"{entry['provider']!r}; reconfigure it in the admin portal"
        )
    now = datetime.now(TZ).isoformat()
    conn.execute(
        "INSERT INTO tier_assignments (tier, model_name, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(tier) DO UPDATE SET model_name=excluded.model_name, updated_at=excluded.updated_at",
        (tier, model_name, now),
    )
    conn.commit()
    conn.close()
    log.info("Assigned tier '%s' → model '%s'", tier, model_name)


def clear_tier_assignment(tier: str) -> None:
    """Reject clearing required product tier assignments."""
    if tier not in _VALID_TIERS:
        raise ValueError(f"Invalid tier: {tier!r}")
    raise ValueError(
        f"{tier.capitalize()} is required; assign another model instead"
    )


def get_tier_effective_config() -> dict[str, dict]:
    """For each tier, return effective config from DB.

    Returns {tier: {provider, model, base_url, api_key_set, assigned_name}}.
    ``assigned_name`` is the model-registry name if assigned, empty string otherwise.
    """
    assignments = list_tier_assignments()
    result: dict[str, dict] = {}

    for tier in _TIER_ORDER:
        if tier in assignments:
            model_entry = get_model(assignments[tier], mask_key=False)
            if model_entry:
                auth_type = model_entry.get("auth_type", "api_key")
                credentials_ready = (
                    bool(model_entry.get("api_key_set"))
                    if auth_type == "chatgpt_oauth"
                    else bool(model_entry.get("api_key"))
                )
                result[tier] = {
                    "provider": model_entry["provider"],
                    "api_protocol": model_entry["api_protocol"],
                    "auth_type": auth_type,
                    "model": model_entry["model"],
                    "base_url": model_entry["base_url"],
                    "native_options": model_entry["native_options"],
                    "api_key": model_entry["api_key"],
                    "api_key_set": credentials_ready,
                    "assigned_name": assignments[tier],
                    "supported": _is_supported_model(
                        model_entry["provider"], model_entry["base_url"],
                        model_entry["api_protocol"], auth_type,
                    ),
                    "fallback_from": "",
                }
                continue

        # No DB assignment — tier is unconfigured
        result[tier] = {
            "provider": "", "api_protocol": "", "auth_type": "api_key", "model": "", "base_url": "",
            "api_key": "", "api_key_set": False, "assigned_name": "",
            "supported": False, "fallback_from": "",
        }

    return result


def is_main_tier_ready(tier_config: dict[str, dict] | None = None) -> bool:
    """Return whether the main tier has a usable explicit assignment."""
    config = tier_config if tier_config is not None else get_tier_effective_config()
    main = config.get("main", {})
    return bool(
        main.get("assigned_name")
        and main.get("supported")
        and main.get("model")
        and main.get("api_key_set")
    )


def are_required_tiers_ready(
    tier_config: dict[str, dict] | None = None,
) -> bool:
    """Return whether Main and Lite both have usable explicit assignments."""
    config = tier_config if tier_config is not None else get_tier_effective_config()
    return all(
        config.get(tier, {}).get("assigned_name")
        and config[tier].get("supported")
        and config[tier].get("model")
        and config[tier].get("api_key_set")
        for tier in _TIER_ORDER
    )


# ═══════════════════════════════════════════════════════════════════════════
# System Overrides (heartbeat config via skill_config)
# ═══════════════════════════════════════════════════════════════════════════

_SYSTEM_SKILL_NAME = "_system"

# Runtime configuration registry with (type, default_value).
# Only a small preference subset is user-facing; the rest remain here so legacy
# DB overrides keep their original types and behavior.
# Environment-only keys:
#   FREE_TIME_ENABLED, LLM_HEARTBEAT_TIMEOUT_SECONDS — internal heartbeat tuning
#   BEDTIME_ENTRY_ENABLED, BEDTIME_ENTRY_TIMEOUT_S — no dedicated settings page
#   Autonomous Main Runtime output tuning
_ENV_ONLY_SYSTEM_KEYS = frozenset({
    "FREE_TIME_ENABLED",
    "LLM_HEARTBEAT_TIMEOUT_SECONDS",
})

SYSTEM_DEFAULTS: dict[str, tuple[str, any]] = {
    # ── Heartbeat ──
    "MAX_DAILY_PROACTIVE":            ("int",   5),
    "FALLBACK_WAKE_HOUR":             ("int",   10),
    "BEDTIME_ENTRY_ENABLED":          ("bool",  True),
    "BEDTIME_ENTRY_TIMEOUT_S":        ("int",   120),
    # ── Sleep/Wake ──
    "WAKE_EARLIEST_HOUR":             ("int",   6),
    "SLEEP_AFTER_HOUR":               ("int",   23),
    "SILENCE_PAUSE_DAYS":             ("float", 3.0),
    # ── Basic ──
    "TIMEZONE_OFFSET_HOURS":          ("float", 8.0),
    "AI_CHAT_MAX_COMPLETION_TOKENS":  ("int",   4096),
    "MAINTENANCE_HOUR":               ("int",   3),
    "MAINTENANCE_ENABLED":            ("bool",  True),
    "WEEKLY_MAINTENANCE_ENABLED":     ("bool",  True),
    "WEEKLY_MAINTENANCE_MINUTE":      ("int",   15),
}


def _cast_system(raw: str, type_name: str):
    """Cast a DB string to the declared system config type."""
    if type_name == "bool":
        return raw.lower() in ("true", "1", "yes")
    if type_name == "int":
        try:
            return int(raw)
        except (ValueError, TypeError):
            return 0
    if type_name == "float":
        try:
            return float(raw)
        except (ValueError, TypeError):
            return 0.0
    return raw


# ── Cached system config reader ──────────────────────────────────────────

_system_config_cache: dict[str, str] = {}
_system_config_cache_time: float | None = None


def get_system_config(key: str):
    """Get effective system config value from DB with 60s cache.

    Priority: DB value > SYSTEM_DEFAULTS > config module fallback.
    """
    global _system_config_cache, _system_config_cache_time
    import time as _time
    now = _time.monotonic()
    cached_at = _system_config_cache_time
    if cached_at is None or now - cached_at > 60:
        try:
            _system_config_cache = get_system_overrides()
        except Exception:
            _system_config_cache = {}
        _system_config_cache_time = now

    raw = _system_config_cache.get(key)
    if raw is not None:
        type_name = SYSTEM_DEFAULTS.get(key, ("str",))[0]
        return _cast_system(raw, type_name)

    if key in SYSTEM_DEFAULTS:
        return SYSTEM_DEFAULTS[key][1]

    import mochi.config as _cfg
    if key not in _ENV_ONLY_SYSTEM_KEYS:
        log.warning("get_system_config: unknown key %r, falling back to config module", key)
    return getattr(_cfg, key, None)


def invalidate_system_config_cache() -> None:
    """Force next get_system_config() call to re-read from DB."""
    global _system_config_cache_time
    _system_config_cache_time = None


# ── Seed system config from .env ─────────────────────────────────────────

def seed_system_config_from_env() -> None:
    """Import explicit .env values only when the DB setting is missing.

    Existing DB values are authoritative. Hardcoded defaults stay in code
    rather than being copied into the database.
    """
    from mochi.admin.admin_env import read_env_file

    conn = _connect()
    placeholders = ",".join("?" for _ in _ENV_ONLY_SYSTEM_KEYS)
    deleted = conn.execute(
        f"DELETE FROM skill_config WHERE skill_name = ? AND key IN ({placeholders})",
        [_SYSTEM_SKILL_NAME] + list(_ENV_ONLY_SYSTEM_KEYS),
    ).rowcount
    conn.commit()
    conn.close()
    if deleted:
        log.info("Cleared %d env-only system overrides from DB", deleted)
        invalidate_system_config_cache()

    existing = get_system_overrides()
    env_file = read_env_file()
    seeded = 0
    for key in SYSTEM_DEFAULTS:
        env_raw = env_file.get(key)
        if env_raw is None and key in os.environ:
            env_raw = os.environ[key]
        if key not in existing and env_raw is not None:
            set_system_override(key, env_raw)
            seeded += 1

    if seeded:
        log.info("Config seed: %d explicit value(s) imported", seeded)


def get_system_overrides() -> dict[str, str]:
    """Get all system overrides from skill_config table."""
    conn = _connect()
    rows = conn.execute(
        "SELECT key, value FROM skill_config WHERE skill_name = ?",
        (_SYSTEM_SKILL_NAME,),
    ).fetchall()
    conn.close()
    return {r["key"]: r["value"] for r in rows}


def set_system_override(key: str, value: str) -> None:
    """Set a system override in skill_config."""
    now = datetime.now(TZ).isoformat()
    conn = _connect()
    conn.execute(
        "INSERT INTO skill_config (skill_name, key, value, updated_at) "
        "VALUES (?, ?, ?, ?) "
        "ON CONFLICT(skill_name, key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (_SYSTEM_SKILL_NAME, key, value, now),
    )
    conn.commit()
    conn.close()
    invalidate_system_config_cache()
