"""Heartbeat schedules sovereign Main entries and owns no semantic judgment."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import contextmanager
from datetime import datetime, time, timedelta
from pathlib import Path

from mochi.config import (
    SILENCE_THRESHOLD_HOURS,
    TZ,
    logical_today,
)
from mochi.db import (
    _connect,
    get_last_user_message_time,
    log_heartbeat,
)
from mochi.heartbeat_runtime import (
    begin_delivery,
    checkpoint_text_delivery,
    checkpoint_visible_delivery,
    claim_run,
    complete_delivery,
    complete_without_delivery,
    delivery_lease_valid,
    ensure_daily_free_time_plan,
    entry_from_claim,
    expire_abandoned_runs,
    expire_unusable_free_time_runs,
    get_schedulable_runs,
    record_failure,
    recover_prior_tool_attempt,
    remove_delivered_component,
    store_delivery_progress,
    store_prepared_result,
)
from mochi.main_runtime import DurableChatResult, MainRuntimeEntry


log = logging.getLogger(__name__)
_STATE_FILE = Path(__file__).resolve().parent.parent / "data" / ".heartbeat_state"

SLEEPING = "SLEEPING"
AWAKE = "AWAKE"
TRANSITIONING = "TRANSITIONING"
RESLEEP_WINDOW_HOURS = 6
HEARTBEAT_TICK_SECONDS = 30


def _effective(key: str):
    from mochi.admin.admin_db import get_system_config

    return get_system_config(key)


def _wake_earliest_hour() -> int:
    return int(_effective("WAKE_EARLIEST_HOUR"))


def _sleep_after_hour() -> int:
    return int(_effective("SLEEP_AFTER_HOUR"))


def hour_in_half_open(hour: int, start: int, end: int) -> bool:
    """Return True when ``hour`` falls in ``[start, end)`` on a 24-hour clock.

    ``end == 24`` is treated as midnight (``0``). When ``end < start``, the
    range wraps past midnight (e.g. awake 08:00–01:00).
    """
    hour %= 24
    start %= 24
    end %= 24
    if start == end:
        return False
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


def _current_window_start(now: datetime, start_hour: int, end_hour: int) -> datetime:
    local_now = now.astimezone(TZ) if now.tzinfo else now.replace(tzinfo=TZ)
    start_h = start_hour % 24
    end_h = end_hour % 24
    wraps = start_h > end_h
    day = (
        local_now.date() - timedelta(days=1)
        if wraps and local_now.hour < end_h
        else local_now.date()
    )
    return datetime.combine(day, time(start_h, 0), tzinfo=TZ)


def _is_awake_hour(hour: int) -> bool:
    return hour_in_half_open(hour, _wake_earliest_hour(), _sleep_after_hour())


def _is_rest_hour(hour: int) -> bool:
    return not _is_awake_hour(hour)


def _persist_state(state: str, changed_at: datetime | None = None) -> None:
    try:
        _STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        ts = (changed_at or datetime.now(TZ)).isoformat()
        _STATE_FILE.write_text(
            json.dumps({"state": state, "at": ts}),
            encoding="utf-8",
        )
    except Exception as exc:
        log.debug("Failed to persist heartbeat state: %s", exc)


def _init_state() -> tuple[str, datetime]:
    now = datetime.now(TZ)
    try:
        if _STATE_FILE.exists():
            data = json.loads(_STATE_FILE.read_text(encoding="utf-8"))
            saved = data.get("state")
            saved_at = datetime.fromisoformat(data["at"])
            if saved_at.tzinfo is None:
                saved_at = saved_at.replace(tzinfo=TZ)
            if saved in {SLEEPING, TRANSITIONING}:
                return SLEEPING, saved_at
            if saved == AWAKE and (now - saved_at).total_seconds() < 12 * 3600:
                return AWAKE, saved_at
    except Exception as exc:
        log.debug("Failed to read persisted heartbeat state: %s", exc)
    return (AWAKE if _is_awake_hour(now.hour) else SLEEPING), now


_state, _state_changed_at = _init_state()
_wake_reason: str | None = None
_last_sleep_at: datetime | None = (
    _state_changed_at if _state == SLEEPING else None
)
_silent_pause = False
_maintenance_skipped_period: str | None = None

_dream_callback = None
_runtime_prepare_callback = None
_runtime_delivery_callback = None
_runtime_transport = ""
_active_chat_tokens: set[object] = set()
_chat_activity_generation = 0


def reload_state_after_config_seed() -> None:
    """Resolve initial state again after .env settings enter the DB."""
    global _state, _state_changed_at, _last_sleep_at, _maintenance_skipped_period
    _state, _state_changed_at = _init_state()
    _last_sleep_at = _state_changed_at if _state == SLEEPING else None
    _maintenance_skipped_period = None


def set_dream_callback(callback) -> None:
    global _dream_callback
    _dream_callback = callback


def set_main_runtime_callbacks(prepare_callback, delivery_callback, transport: str) -> None:
    global _runtime_prepare_callback, _runtime_delivery_callback, _runtime_transport
    _runtime_prepare_callback = prepare_callback
    _runtime_delivery_callback = delivery_callback
    _runtime_transport = transport


def begin_active_chat() -> object:
    """Begin one owner-message handling scope, independent of polling-task life."""
    global _chat_activity_generation
    token = object()
    _active_chat_tokens.add(token)
    _chat_activity_generation += 1
    return token


def end_active_chat(token: object) -> None:
    try:
        # Short conversations can start and finish between heartbeat ticks.
        expire_unusable_free_time_runs(
            now=datetime.now(TZ), active_chat=True, awake=_state == AWAKE,
        )
    finally:
        _active_chat_tokens.remove(token)


@contextmanager
def active_chat():
    """Keep the scope open through the transport's final outgoing component."""
    token = begin_active_chat()
    try:
        yield token
    finally:
        end_active_chat(token)


def has_active_chat() -> bool:
    return bool(_active_chat_tokens)


def chat_activity_generation() -> int:
    return _chat_activity_generation


def free_time_turn_available(
    chat_generation: int | None, state_changed_at: str | None = None,
) -> bool:
    return (
        _state == AWAKE and not _silent_pause
        and bool(_effective("FREE_TIME_ENABLED"))
        and int(_effective("MAX_DAILY_PROACTIVE")) > 0
        and not has_active_chat()
        and (
            chat_generation is None
            or chat_generation == _chat_activity_generation
        )
        and (
            state_changed_at is None
            or state_changed_at == _state_changed_at.isoformat()
        )
    )


def _claim_available(claimed: dict) -> bool:
    return free_time_turn_available(
        claimed.get("_chat_generation"), claimed.get("_state_changed_at"),
    ) and delivery_lease_valid(claimed)


def _finish_unavailable_claim(claimed: dict, durable: DurableChatResult) -> None:
    generation = claimed.get("_chat_generation")
    interrupted_by_chat = has_active_chat() or (
        generation is not None and generation != chat_activity_generation()
    )
    outcome = "active_chat" if interrupted_by_chat else "expired"
    complete_without_delivery(claimed, durable, outcome)
    log_heartbeat(_state, f"free_time_{outcome}", "turn no longer available")


def wake_up(reason: str = "unknown") -> None:
    global _state, _state_changed_at, _wake_reason
    if _state == SLEEPING:
        _state = AWAKE
        _state_changed_at = datetime.now(TZ)
        _wake_reason = reason
        _persist_state(AWAKE, _state_changed_at)


def go_to_sleep(reason: str = "unknown") -> None:
    global _state, _state_changed_at, _wake_reason, _last_sleep_at
    if _state in {AWAKE, TRANSITIONING}:
        _state = SLEEPING
        _state_changed_at = datetime.now(TZ)
        _last_sleep_at = _state_changed_at
        _wake_reason = None
        _persist_state(SLEEPING, _state_changed_at)
        log.info("SLEEPING - reason: %s", reason)


def claim_sleep_transition(trigger: str) -> bool:
    global _state, _state_changed_at
    if _state != AWAKE:
        return False
    _state = TRANSITIONING
    _state_changed_at = datetime.now(TZ)
    _persist_state(TRANSITIONING, _state_changed_at)
    log.info("Sleep transition claimed: %s", trigger)
    return True


def cancel_sleep_transition() -> None:
    global _state, _state_changed_at
    if _state == TRANSITIONING:
        _state = AWAKE
        _state_changed_at = datetime.now(TZ)
        _persist_state(AWAKE, _state_changed_at)


def should_wake_on_message() -> bool:
    return _state == SLEEPING and _is_awake_hour(datetime.now(TZ).hour)


def should_wake_on_schedule(now: datetime) -> bool:
    fallback_hour = int(_effective("FALLBACK_WAKE_HOUR"))
    sleep_hour = _sleep_after_hour()
    return (
        _state == SLEEPING
        and hour_in_half_open(now.hour, fallback_hour, sleep_hour)
        and _state_changed_at < _current_window_start(now, fallback_hour, sleep_hour)
    )


def bedtime_tool_available() -> bool:
    return _state == AWAKE and bedtime_entry_enabled()


def bedtime_entry_enabled() -> bool:
    return bool(_effective("BEDTIME_ENTRY_ENABLED"))


def bedtime_entry_timeout() -> float:
    return float(_effective("BEDTIME_ENTRY_TIMEOUT_S"))


def _parse_ts(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
        return parsed.replace(tzinfo=TZ) if parsed.tzinfo is None else parsed.astimezone(TZ)
    except (TypeError, ValueError):
        return None


def _last_user_message_at(user_id: int) -> datetime | None:
    return _parse_ts(get_last_user_message_time(user_id))


def _has_user_activity_for_bedtime(user_id: int, now: datetime) -> bool:
    last = _last_user_message_at(user_id)
    if last is None or logical_today(last) != logical_today(now):
        return False
    if _last_sleep_at is not None and last <= _last_sleep_at:
        return False
    return True


def _has_user_activity_for_maintenance(
    user_id: int,
    now: datetime,
    maintenance_hour: int,
) -> bool:
    day_start = now.replace(
        hour=maintenance_hour, minute=0, second=0, microsecond=0,
    )
    conn = _connect()
    try:
        last_run = conn.execute(
            "SELECT started_at FROM scheduled_runs "
            "WHERE job_name = 'nightly' AND status = 'success' "
            "ORDER BY period_key DESC LIMIT 1",
        ).fetchone()
        since = _parse_ts(last_run["started_at"]) if last_run else None
        cursor = conn.execute(
            "SELECT created_at FROM messages "
            "WHERE user_id = ? AND role = 'user' "
            "ORDER BY id DESC",
            (user_id,),
        )
        for row in cursor:
            ts = _parse_ts(row["created_at"])
            if ts is None or ts >= day_start:
                continue
            return since is None or ts > since
    finally:
        conn.close()
    return False


async def run_silent_bedtime(user_id: int, trigger: str) -> bool:
    from mochi.transport import DeliveryError

    if not claim_sleep_transition(trigger):
        return False
    timeout = bedtime_entry_timeout()
    try:
        if not bedtime_entry_enabled():
            return False
        if not _has_user_activity_for_bedtime(user_id, datetime.now(TZ)):
            log_heartbeat(_state, "bedtime_skipped", f"{trigger}; no_user_messages")
            return False
        if _runtime_prepare_callback is None or _runtime_delivery_callback is None:
            raise RuntimeError("Bedtime Main callbacks are not registered")
        entry = MainRuntimeEntry.bedtime(
            trigger=trigger, user_id=user_id, channel_id=user_id,
            transport=_runtime_transport,
        )
        result = await asyncio.wait_for(
            _runtime_prepare_callback(entry),
            timeout=timeout,
        )
        if result.disposition in {"skip", "handled"}:
            log_heartbeat(
                _state,
                "bedtime_tools_only" if result.successful_effects else "bedtime_entry",
                trigger,
            )
            return True
        if not result.text and not result.stickers:
            raise ValueError("Bedtime Main returned no valid outcome")
        delivered = await _runtime_delivery_callback(
            user_id, result, can_deliver=lambda: _state == TRANSITIONING,
        )
        if not delivered:
            raise DeliveryError(
                "Bedtime transport did not confirm delivery",
                outcome="delivery_unknown",
            )
        result.confirm_delivered()
        from mochi.runtime_trace import record_delivery
        record_delivery(result, "delivered")
        log_heartbeat(_state, "bedtime_entry", trigger)
        return True
    except DeliveryError as exc:
        log.warning("Bedtime %s: %s", exc.outcome, exc)
        log_heartbeat(_state, f"bedtime_{exc.outcome}", str(exc)[:200])
        return False
    except asyncio.TimeoutError:
        log.warning(
            "Bedtime preparation timed out after %.1fs (trigger=%s)",
            timeout, trigger,
        )
        log_heartbeat(
            _state, "bedtime_timeout", f"{trigger}; preparation_timeout_s={timeout:g}",
        )
        return False
    except Exception as exc:
        log.error("Bedtime entry failed: %s", exc, exc_info=True)
        log_heartbeat(_state, "bedtime_failure", str(exc)[:200])
        return False
    finally:
        go_to_sleep(f"{trigger}_detected")


def check_silence_sleep() -> dict | None:
    if _state != AWAKE:
        return None
    now = datetime.now(TZ)
    if not _is_rest_hour(now.hour):
        return None
    from mochi.config import OWNER_USER_ID as user_id

    if user_id is None:
        return None
    raw = get_last_user_message_time(user_id)
    if not raw:
        return None
    try:
        last = datetime.fromisoformat(raw)
        if last.tzinfo is None:
            last = last.replace(tzinfo=TZ)
        silence_hours = (now - last).total_seconds() / 3600
    except (TypeError, ValueError):
        return None
    if silence_hours < SILENCE_THRESHOLD_HOURS:
        return None
    is_resleep = bool(
        _last_sleep_at
        and (now - _last_sleep_at).total_seconds() < RESLEEP_WINDOW_HOURS * 3600
    )
    return {
        "context_hint": "re_sleep" if is_resleep else "first_sleep",
        "silence_hours": round(silence_hours, 1),
    }


def enter_silent_pause() -> None:
    global _silent_pause
    _silent_pause = True


def clear_silent_pause() -> None:
    global _silent_pause
    _silent_pause = False


def _check_silence_pause() -> None:
    from mochi.config import OWNER_USER_ID as user_id

    if user_id is None:
        return
    raw = get_last_user_message_time(user_id)
    if not raw:
        return
    try:
        last = datetime.fromisoformat(raw)
        if last.tzinfo is None:
            last = last.replace(tzinfo=TZ)
        silence_hours = (datetime.now(TZ) - last).total_seconds() / 3600
    except (TypeError, ValueError):
        return
    if silence_hours >= float(_effective("SILENCE_PAUSE_DAYS")) * 24:
        enter_silent_pause()
    elif _silent_pause:
        clear_silent_pause()


def get_stats() -> dict:
    now = datetime.now(TZ)
    conn = _connect()
    try:
        count = conn.execute(
            "SELECT COUNT(*) FROM heartbeat_runs WHERE entry_kind = 'free_time' "
            "AND run_key LIKE ? AND attempt_count > 0",
            (f"free_time:{now.date().isoformat()}:%",),
        ).fetchone()[0]
    finally:
        conn.close()
    return {
        "state": _state,
        "state_changed_at": _state_changed_at.isoformat(),
        "proactive_today": count,
        "proactive_limit": max(0, min(10, int(_effective("MAX_DAILY_PROACTIVE")))),
        "wake_reason": _wake_reason,
    }


async def _run_maintenance_if_due(
    user_id: int,
    now: datetime | None = None,
) -> bool:
    global _maintenance_skipped_period
    if not _effective("MAINTENANCE_ENABLED"):
        return False
    now = now or datetime.now(TZ)
    period = logical_today(now)
    maintenance_hour = int(_effective("MAINTENANCE_HOUR"))
    if now.hour < maintenance_hour:
        return False
    if _maintenance_skipped_period == period:
        return False
    if not _has_user_activity_for_maintenance(user_id, now, maintenance_hour):
        _maintenance_skipped_period = period
        log_heartbeat(_state, "maintenance_skipped", "no_user_messages")
        return False
    from mochi.db import claim_scheduled_run, finish_scheduled_run

    if not claim_scheduled_run("nightly", period):
        return False
    try:
        import mochi.skills as skill_registry
        from mochi.skills.base import SkillContext

        skill = skill_registry.get_skill("maintenance")
        if skill is None:
            raise RuntimeError("Maintenance skill not found")
        result = await skill.run(SkillContext(trigger="cron", user_id=user_id))
        if not result.success:
            raise RuntimeError(result.output or "Maintenance skill failed")
    except Exception as exc:
        finish_scheduled_run("nightly", period, success=False, error=str(exc))
        log_heartbeat(_state, "maintenance_error", str(exc)[:200])
        return True
    finish_scheduled_run("nightly", period, success=True)
    log_heartbeat(_state, "maintenance", result.output[:200])
    return True


async def _run_dream_if_due(
    user_id: int,
    now: datetime | None = None,
) -> bool:
    if not _effective("WEEKLY_MAINTENANCE_ENABLED"):
        return False
    now = now or datetime.now(TZ)
    logical_date = logical_today(now)
    maintenance_hour = _effective("MAINTENANCE_HOUR")
    dream_minute = _effective("WEEKLY_MAINTENANCE_MINUTE")
    if now.hour < maintenance_hour or (
        now.hour == maintenance_hour and now.minute < dream_minute
    ):
        return False
    from mochi.db import (
        claim_scheduled_run,
        finish_scheduled_run,
        get_scheduled_run,
    )

    nightly = get_scheduled_run("nightly", logical_date)
    if not nightly or nightly["status"] != "success":
        return False
    if has_active_chat() or _state == TRANSITIONING:
        return False
    from mochi.dream_store import claim_attempt, complete_batch, inspect_pressure, prepare_batch
    from mochi.config import DREAM_TIMEOUT_SECONDS

    pressure = await asyncio.to_thread(inspect_pressure, user_id, now)
    if not pressure["eligible"] or pressure["last_attempt_day"] == logical_date:
        return False
    if _dream_callback is None:
        log.error("Dream Main callback is not registered")
        return False
    generation = chat_activity_generation()
    batch_id = await asyncio.to_thread(prepare_batch, user_id, now)
    if not batch_id or has_active_chat() or generation != chat_activity_generation():
        return False
    if not claim_attempt(user_id, logical_date):
        return False
    claim_scheduled_run("dream", logical_date)
    try:
        result = await asyncio.wait_for(
            _dream_callback(user_id, logical_date, batch_id, generation),
            timeout=DREAM_TIMEOUT_SECONDS,
        )
        if result.disposition not in {"handled", "skip"}:
            raise RuntimeError("Dream did not reach a complete terminal state")
        complete_batch(user_id, batch_id)
    except Exception as exc:
        finish_scheduled_run("dream", logical_date, success=False, error=str(exc))
        log_heartbeat(_state, "dream_error", str(exc)[:200])
        return True
    finish_scheduled_run("dream", logical_date, success=True)
    remaining = inspect_pressure(user_id)
    log_heartbeat(_state, "dream", f"{batch_id}; remaining={remaining['total']}")
    return True


async def _prepare_autonomous(claimed: dict) -> DurableChatResult | None:
    recovered = recover_prior_tool_attempt(claimed)
    if recovered is not None:
        complete_without_delivery(claimed, recovered, "tools_only")
        log_heartbeat(_state, f"{claimed['entry_kind']}_tools_only", "recovered")
        return None
    if _runtime_prepare_callback is None:
        record_failure(claimed, "Main runtime callback is not registered")
        return None
    try:
        result = await asyncio.wait_for(
            _runtime_prepare_callback(entry_from_claim(claimed)),
            timeout=_effective("LLM_HEARTBEAT_TIMEOUT_SECONDS"),
        )
        durable = result.to_durable()
    except asyncio.TimeoutError:
        record_failure(claimed, "Main runtime timed out")
        log_heartbeat(_state, f"{claimed['entry_kind']}_timeout")
        return None
    except Exception as exc:
        record_failure(claimed, f"Main failed: {exc}")
        log_heartbeat(
            _state, f"{claimed['entry_kind']}_failure", str(exc)[:200],
        )
        return None
    if not _claim_available(claimed):
        _finish_unavailable_claim(claimed, durable)
        return None
    if durable.disposition == "skip" and not durable.successful_effects:
        complete_without_delivery(claimed, durable, "skip")
        log_heartbeat(_state, f"{claimed['entry_kind']}_skip")
        return None
    if durable.disposition == "handled" and durable.successful_effects:
        complete_without_delivery(claimed, durable, "tools_only")
        log_heartbeat(_state, f"{claimed['entry_kind']}_tools_only")
        return None
    if durable.disposition != "deliver" or not (
        durable.text or durable.stickers
    ):
        record_failure(claimed, "Main returned no valid outcome")
        log_heartbeat(_state, f"{claimed['entry_kind']}_failure", "invalid")
        return None
    if not store_prepared_result(claimed, durable):
        return None
    claimed["status"] = "ready"
    claimed["result_json"] = durable.to_json()
    claimed["last_error"] = ""
    return durable


async def _deliver_autonomous(
    claimed: dict,
    durable: DurableChatResult,
) -> bool:
    if _runtime_delivery_callback is None:
        record_failure(claimed, "Runtime delivery callback is not registered")
        return False
    if not _claim_available(claimed) or not begin_delivery(claimed):
        _finish_unavailable_claim(claimed, durable)
        return False
    from mochi.ai_client import ChatResult
    from mochi.transport import DeliveryError

    def can_deliver() -> bool:
        return _claim_available(claimed)

    remaining = durable
    components = []
    if remaining.text:
        components.append(("text", remaining.text))
    components.extend(("sticker", item) for item in remaining.stickers)
    for kind, value in components:
        if not can_deliver():
            _finish_unavailable_claim(claimed, remaining)
            return False
        component = (
            ChatResult(text=value, _trace_id=durable.trace_id, _trace_component=True)
            if kind == "text"
            else ChatResult(
                stickers=[value], _trace_id=durable.trace_id, _trace_component=True,
            )
        )
        try:
            delivered = await _runtime_delivery_callback(
                claimed["channel_id"], component, can_deliver=can_deliver,
            )
        except DeliveryError as exc:
            if exc.outcome == "expired":
                _finish_unavailable_claim(claimed, remaining)
            else:
                record_failure(claimed, str(exc), outcome=exc.outcome)
                log_heartbeat(
                    _state, f"{claimed['entry_kind']}_{exc.outcome}", str(exc),
                )
            return False
        except Exception as exc:
            record_failure(
                claimed, f"transport exception: {type(exc).__name__}",
                outcome="delivery_unknown",
            )
            log_heartbeat(
                _state, f"{claimed['entry_kind']}_delivery_unknown",
                type(exc).__name__,
            )
            return False
        if not delivered:
            record_failure(
                claimed, "transport did not confirm delivery",
                outcome="delivery_unknown",
            )
            log_heartbeat(_state, f"{claimed['entry_kind']}_delivery_failure")
            return False
        if kind == "text":
            checkpointed = checkpoint_text_delivery(
                claimed,
                content=value,
                entry_kind=claimed["entry_kind"],
            )
        else:
            checkpointed = checkpoint_visible_delivery(claimed)
        if not checkpointed:
            return False
        if kind == "text" and durable.pending_history:
            if not ChatResult.from_durable(durable).confirm_delivered():
                record_failure(claimed, "delivered text history was not confirmed")
                return False
        remaining = remove_delivered_component(remaining, kind, value)
        if not store_delivery_progress(claimed, remaining):
            return False

    if not complete_delivery(claimed):
        return False
    log_heartbeat(
        _state, f"{claimed['entry_kind']}_delivered", durable.text[:100],
    )
    return True


async def _run_claimed_entry(claimed: dict) -> None:
    if not _claim_available(claimed):
        _finish_unavailable_claim(claimed, DurableChatResult())
        return
    durable = await _prepare_autonomous(claimed)
    if durable is None:
        return
    if not _claim_available(claimed):
        _finish_unavailable_claim(claimed, durable)
        return
    await _deliver_autonomous(claimed, durable)


async def run_main_runtime_tick(
    user_id: int,
    *,
    now: datetime | None = None,
) -> list[str]:
    """Refresh observer caches and claim at most one present-time opportunity."""
    fixed_now = now
    now = fixed_now or datetime.now(TZ)
    expire_abandoned_runs(now=now)
    enabled = bool(_effective("FREE_TIME_ENABLED"))
    created = []
    awake = _state == AWAKE and not _silent_pause
    if enabled:
        created = ensure_daily_free_time_plan(
            user_id=user_id,
            channel_id=user_id,
            transport=_runtime_transport,
            now=now,
            max_daily=int(_effective("MAX_DAILY_PROACTIVE")),
            awake=awake,
            wake_hour=_wake_earliest_hour(),
            sleep_hour=_sleep_after_hour(),
        )
    expire_unusable_free_time_runs(
        now=now, active_chat=has_active_chat(), awake=awake, enabled=enabled,
    )
    if not awake:
        return []
    from mochi.observers import collect_all

    await collect_all()
    try:
        from mochi.diary import refresh_diary_status

        refresh_diary_status(user_id)
    except Exception as exc:
        log.warning("Diary status refresh failed: %s", exc)
    now = fixed_now or datetime.now(TZ)
    expire_unusable_free_time_runs(
        now=now, active_chat=has_active_chat(),
        awake=_state == AWAKE and not _silent_pause,
        enabled=bool(_effective("FREE_TIME_ENABLED")),
    )
    if not free_time_turn_available(None):
        return created
    for row in get_schedulable_runs(now=now):
        claimed = claim_run(
            row["run_key"], now=now,
            max_daily=int(_effective("MAX_DAILY_PROACTIVE")),
        )
        if claimed is not None:
            claimed["_chat_generation"] = chat_activity_generation()
            claimed["_state_changed_at"] = _state_changed_at.isoformat()
            await _run_claimed_entry(claimed)
            break
    return created


async def heartbeat_loop() -> None:
    log.info(
        "Heartbeat started: internal_tick=%ds, state=%s",
        HEARTBEAT_TICK_SECONDS,
        _state,
    )
    while True:
        interval = HEARTBEAT_TICK_SECONDS
        try:
            from mochi.config import OWNER_USER_ID as user_id

            if user_id is None:
                await asyncio.sleep(interval)
                continue
            now = datetime.now(TZ)
            await _run_maintenance_if_due(user_id, now)
            await _run_dream_if_due(user_id, now)
            from mochi.conversation_summary import maybe_schedule_idle_summary
            if not has_active_chat():
                maybe_schedule_idle_summary(user_id)
            now = datetime.now(TZ)
            enabled = bool(_effective("FREE_TIME_ENABLED"))
            expire_abandoned_runs(now=now)
            expire_unusable_free_time_runs(
                now=now, active_chat=has_active_chat(),
                awake=_state == AWAKE and not _silent_pause,
                enabled=enabled,
            )
            if _state == TRANSITIONING:
                log_heartbeat(_state, "sleep_transition")
                await asyncio.sleep(interval)
                continue
            if _state == SLEEPING:
                fallback_hour = int(_effective("FALLBACK_WAKE_HOUR"))
                if should_wake_on_schedule(now):
                    wake_up(f"fallback_{fallback_hour}:00")
                else:
                    log_heartbeat(_state, "sleeping")
                    await asyncio.sleep(interval)
                    continue
            sleep_action = check_silence_sleep()
            if sleep_action:
                trigger = (
                    "resleep"
                    if sleep_action["context_hint"] == "re_sleep"
                    else "silence"
                )
                await run_silent_bedtime(user_id, trigger)
                await asyncio.sleep(interval)
                continue
            _check_silence_pause()
            if _silent_pause:
                log_heartbeat(_state, "silent_pause")
                await asyncio.sleep(interval)
                continue
            await run_main_runtime_tick(user_id)
        except Exception as exc:
            log.error("Heartbeat error: %s", exc, exc_info=True)
            log_heartbeat(_state, "error", str(exc)[:200])
        await asyncio.sleep(interval)
