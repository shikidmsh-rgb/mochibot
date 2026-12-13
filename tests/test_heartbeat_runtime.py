import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from mochi import config, db, heartbeat, heartbeat_runtime as runtime


def test_free_time_plan_survives_restart_but_not_intervening_chat(monkeypatch):
    start = datetime(2026, 10, 4, 6, tzinfo=timezone.utc)
    options = dict(user_id=1, channel_id=1, transport="fake", now=start, max_daily=2, awake=True)
    draws = iter((0.0, 0.1, 0.0, 0.9))
    keys = runtime.ensure_daily_free_time_plan(**options, rng=SimpleNamespace(random=draws.__next__))
    assert len(keys) == 2
    assert runtime.ensure_daily_free_time_plan(**options) == []
    assert runtime.expire_abandoned_runs(now=start) == 0
    with db._connect() as conn:
        first_due = conn.execute(
            "SELECT next_attempt_at FROM heartbeat_runs ORDER BY next_attempt_at LIMIT 1",
        ).fetchone()[0]
    due = datetime.fromisoformat(first_due)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return due.astimezone(tz)

    monkeypatch.setattr(heartbeat, "datetime", Clock)
    generation = heartbeat.chat_activity_generation()
    assert heartbeat.free_time_turn_available(generation)
    with heartbeat.active_chat():
        assert not heartbeat.free_time_turn_available(generation)
    assert not heartbeat.has_active_chat()
    assert not heartbeat.free_time_turn_available(generation)
    with db._connect() as conn:
        rows = conn.execute("SELECT status,attempt_count FROM heartbeat_runs ORDER BY next_attempt_at").fetchall()
    assert sorted(tuple(row) for row in rows) == [("expired", 0), ("pending", 0)]
    heartbeat.go_to_sleep("explicit")
    heartbeat.reload_state_after_config_seed()
    assert heartbeat._state == heartbeat.SLEEPING
    assert not heartbeat.free_time_turn_available(None)
    assert runtime.get_schedulable_runs(now=due + timedelta(seconds=1)) == []

    # Idle-day gating: skip Bedtime LLM and Nightly maintenance when no new user messages arrived.
    tz = config.TZ
    day1_msg = datetime(2026, 12, 1, 14, 0, tzinfo=tz)
    day2_maint = datetime(2026, 12, 2, 3, 5, tzinfo=tz)
    day2_night = datetime(2026, 12, 2, 23, 5, tzinfo=tz)
    day3_maint = datetime(2026, 12, 3, 3, 5, tzinfo=tz)
    day3_morning = datetime(2026, 12, 3, 10, 0, tzinfo=tz)
    day4_maint = datetime(2026, 12, 4, 3, 5, tzinfo=tz)

    with db._connect() as conn:
        conn.execute(
            "INSERT INTO messages (user_id, role, content, created_at) VALUES (?, 'user', ?, ?)",
            (1, "hello", day1_msg.isoformat()),
        )
        conn.commit()

    # Day 2 03:05 has unmaintained day-1 user activity -> maintenance eligible.
    assert heartbeat._has_user_activity_for_maintenance(1, day2_maint, 3) is True
    with db._connect() as conn:
        conn.execute(
            "INSERT INTO scheduled_runs (job_name, period_key, status, attempt_count, started_at, finished_at, error) "
            "VALUES ('nightly', ?, 'success', 1, ?, ?, '')",
            (config.logical_today(day2_maint), day2_maint.isoformat(), day2_maint.isoformat()),
        )
        conn.commit()

    # Day 2 23:05 has no day-2 user messages -> Bedtime skips Main LLM, still sleeps.
    class NightClock(datetime):
        @classmethod
        def now(cls, tz_arg=None):
            return day2_night.astimezone(tz_arg) if tz_arg else day2_night

    prepare_calls = []

    async def fake_prepare(entry):
        prepare_calls.append(entry)
        return SimpleNamespace(disposition="skip", successful_effects=False)

    async def fake_deliver(*_args, **_kwargs):
        return True

    monkeypatch.setattr(heartbeat, "datetime", NightClock)
    monkeypatch.setattr(heartbeat, "_last_sleep_at", None)
    heartbeat.set_main_runtime_callbacks(fake_prepare, fake_deliver, "fake")
    heartbeat.wake_up("test")
    assert asyncio.run(heartbeat.run_silent_bedtime(1, "silence")) is False
    assert prepare_calls == []
    assert heartbeat._state == heartbeat.SLEEPING

    # Day 3 03:05 has no user messages since Day 2 nightly -> maintenance skipped.
    heartbeat._maintenance_skipped_period = None
    assert asyncio.run(heartbeat._run_maintenance_if_due(1, day3_maint)) is False
    assert db.get_scheduled_run("nightly", config.logical_today(day3_maint)) is None

    # A new user message on Day 3 morning does not trigger Day 3's already-skipped 03:00 maintenance,
    # enables Day 3 Bedtime, and makes Day 4 03:05 maintenance eligible.
    with db._connect() as conn:
        conn.execute(
            "INSERT INTO messages (user_id, role, content, created_at) VALUES (?, 'user', ?, ?)",
            (1, "morning", day3_morning.isoformat()),
        )
        conn.commit()
    assert heartbeat._has_user_activity_for_maintenance(1, day3_morning, 3) is False
    assert heartbeat._has_user_activity_for_maintenance(1, day4_maint, 3) is True
    assert heartbeat._has_user_activity_for_bedtime(1, day3_morning.replace(hour=23)) is True


def test_cross_midnight_sleep_hours_and_wake_boundaries(monkeypatch):
    import time
    from mochi.admin.admin_db import set_system_override

    tz = config.TZ

    def freeze(at: datetime):
        class Frozen(datetime):
            @classmethod
            def now(cls, tz_arg=None):
                return at.astimezone(tz_arg) if tz_arg else at

        monkeypatch.setattr(heartbeat, "datetime", Frozen)

    # Default 23:00-06:00 rest window: 23:10 message must NOT wake sleeping bot.
    set_system_override("SLEEP_AFTER_HOUR", "23")
    set_system_override("WAKE_EARLIEST_HOUR", "6")
    set_system_override("FALLBACK_WAKE_HOUR", "10")
    monkeypatch.setattr(heartbeat, "_state", heartbeat.SLEEPING)
    freeze(datetime(2026, 12, 12, 23, 10, tzinfo=tz))
    assert not heartbeat.should_wake_on_message()
    freeze(datetime(2026, 12, 13, 5, 50, tzinfo=tz))
    assert not heartbeat.should_wake_on_message()
    freeze(datetime(2026, 12, 13, 6, 5, tzinfo=tz))
    assert heartbeat.should_wake_on_message()

    # Cross-midnight rest 01:00-08:00 (awake 08:00-01:00).
    set_system_override("SLEEP_AFTER_HOUR", "1")
    set_system_override("WAKE_EARLIEST_HOUR", "8")
    set_system_override("FALLBACK_WAKE_HOUR", "10")
    # A freshly booted host may have a monotonic clock below the 60s cache TTL.
    with monkeypatch.context() as clock:
        clock.setattr(time, "monotonic", lambda: 12.0)
        assert heartbeat._is_awake_hour(0)
    assert heartbeat._is_awake_hour(8)
    assert heartbeat._is_awake_hour(23)
    assert not heartbeat._is_awake_hour(1)
    assert not heartbeat._is_awake_hour(7)

    freeze(datetime(2026, 12, 13, 0, 30, tzinfo=tz))
    assert heartbeat.should_wake_on_message()
    freeze(datetime(2026, 12, 13, 1, 30, tzinfo=tz))
    assert not heartbeat.should_wake_on_message()

    # Scheduled wake across midnight: slept early on Dec 12 22:00 must stay asleep at Dec 13 00:30.
    monkeypatch.setattr(heartbeat, "_state_changed_at", datetime(2026, 12, 12, 22, 0, tzinfo=tz))
    assert not heartbeat.should_wake_on_schedule(datetime(2026, 12, 13, 0, 30, tzinfo=tz))
    # Slept since Dec 12 02:00 wakes once past Dec 12 10:00.
    monkeypatch.setattr(heartbeat, "_state_changed_at", datetime(2026, 12, 12, 2, 0, tzinfo=tz))
    assert heartbeat.should_wake_on_schedule(datetime(2026, 12, 12, 10, 5, tzinfo=tz))
    assert not heartbeat.should_wake_on_schedule(datetime(2026, 12, 13, 1, 5, tzinfo=tz))

    # Free Time daily plan still schedules slots when sleep wraps past midnight (08:00-01:00).
    draws = iter((0.0, 0.25, 0.0, 0.75))
    keys = runtime.ensure_daily_free_time_plan(
        user_id=1, channel_id=1, transport="fake",
        now=datetime(2026, 12, 13, 9, 0, tzinfo=tz),
        max_daily=2, awake=True, wake_hour=8, sleep_hour=1,
        rng=SimpleNamespace(random=draws.__next__),
    )
    assert len(keys) == 2

    # Legacy sleep_after_hour=24 behaves identically to midnight (0).
    set_system_override("SLEEP_AFTER_HOUR", "24")
    set_system_override("WAKE_EARLIEST_HOUR", "6")
    assert heartbeat._is_awake_hour(23)
    assert not heartbeat._is_awake_hour(0)
