"""Checkup core — lightweight system health report.

Aggregates diagnostics from prompt, memory, database, and error modules.
Lives at engine level because skills cannot import these modules directly.

Both the checkup skill handler and admin API call run_checkup().
"""

import logging
import os
from datetime import datetime, timedelta

from mochi.token_estimator import estimate_tokens

log = logging.getLogger(__name__)

# Identity prompts that are always injected into the system prompt
_IDENTITY_PROMPTS = [
    "system_chat/agent",
    "system_chat/runtime_context",
]


def _check_prompt_size() -> dict:
    """Check identity prompt sizes and core memory token usage."""
    from mochi.prompt_loader import get_prompt
    from mochi.core_store import get_core_hygiene_status, get_core_stats

    identity = {}
    total_tokens = 0
    for name in _IDENTITY_PROMPTS:
        content = get_prompt(name)
        chars = len(content)
        tokens = estimate_tokens(content)
        identity[name] = {"chars": chars, "tokens": tokens}
        total_tokens += tokens

    core_stats = get_core_stats()

    return {
        "identity_prompts": identity,
        "identity_total_tokens": total_tokens,
        "core_memory": {
            "tokens": core_stats["tokens"],
            "max_tokens": core_stats["max_tokens"],
            "over_budget": core_stats["tokens"] > core_stats["max_tokens"],
            **get_core_hygiene_status(),
        },
    }


def _check_database() -> dict:
    """Check database file size, integrity, and key table row counts."""
    from mochi.config import DB_PATH
    from mochi.db import _connect

    file_size = 0
    if DB_PATH.exists():
        file_size = os.path.getsize(DB_PATH)

    conn = _connect()
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]

        table_counts = {}
        for table in ("messages", "memory_items", "kg_entities", "kg_triples"):
            try:
                row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()  # noqa: S608
                table_counts[table] = row[0]
            except Exception:
                table_counts[table] = -1
    finally:
        conn.close()

    return {
        "file_size_bytes": file_size,
        "integrity_ok": integrity == "ok",
        "table_counts": table_counts,
    }


def _check_memory(user_id: int) -> dict:
    """Check memory system stats: items, KG, and trash."""
    from mochi.db import get_memory_stats, _connect
    from mochi.knowledge_graph import get_kg_stats

    stats = get_memory_stats(user_id)
    kg = get_kg_stats(user_id)

    conn = _connect()
    try:
        trash_count = conn.execute(
            "SELECT COUNT(*) FROM memory_trash WHERE user_id = ?",
            (user_id,),
        ).fetchone()[0]
    except Exception:
        trash_count = 0
    finally:
        conn.close()

    return {
        "total": stats.get("total", 0),
        "kg_entities": kg.get("entities", 0),
        "kg_active_triples": kg.get("active_triples", 0),
        "trash_count": trash_count,
    }


def _check_usage(now: datetime) -> dict:
    """Count logged calls. An unreported cache read is distinct from a miss."""
    from mochi.db import _connect

    conn = _connect()
    try:
        return {
            period: dict(conn.execute(
                """SELECT COUNT(*) AS calls, COALESCE(SUM(total_tokens), 0) AS total_tokens,
                          SUM(cached_prompt_tokens) AS cache_read_tokens,
                          COUNT(cached_prompt_tokens) AS cache_reported_calls,
                          AVG(cached_prompt_tokens > 0) AS cache_hit_rate
                   FROM usage_log WHERE created_at >= ? AND created_at <= ?""",
                ((now - duration).isoformat(), now.isoformat()),
            ).fetchone())
            for period, duration in (("24h", timedelta(hours=24)), ("7d", timedelta(days=7)))
        }
    finally:
        conn.close()


def _check_reminders(user_id: int) -> dict:
    from mochi.skills.reminder.queries import recent_reminder_outcomes

    return {"recent": recent_reminder_outcomes(user_id)}


def _check_runtime() -> dict:
    """Check recent errors."""
    from mochi.error_buffer import get_recent_errors

    errors = get_recent_errors(hours=24)

    return {"error_count_24h": len(errors)}


def run_checkup(user_id: int = 0) -> dict:
    """Run a lightweight system health check.

    Each category is independently try/excepted so one failure
    does not block the others.

    Usage windows share the same cutoff as checked_at.
    """
    from mochi.config import OWNER_USER_ID, TZ
    uid = user_id or OWNER_USER_ID
    now = datetime.now(TZ)

    result = {}

    for key, fn, args in [
        ("prompt_size", _check_prompt_size, ()),
        ("database", _check_database, ()),
        ("memory", _check_memory, (uid,)),
        ("runtime", _check_runtime, ()),
        ("usage", _check_usage, (now,)),
        ("reminders", _check_reminders, (uid,)),
    ]:
        try:
            result[key] = fn(*args)
        except Exception as e:
            log.error("Checkup section '%s' failed: %s", key, e, exc_info=True)
            result[key] = {"error": str(e)}

    result["checked_at"] = now.isoformat(timespec="seconds")

    return result
