"""Reload schedule calculation tests."""

from datetime import datetime, timedelta, timezone

from hw_genie.core.client import PlayerStatus
from hw_genie.core.reload_schedule import (
    DAY_SECONDS,
    DEFAULT_MARGIN_SECONDS,
    EVENT_UPDATE_TIME_JST,
    MAX_SCHEDULE_EPOCH,
    build_reload_schedule,
)


JST = timezone(timedelta(hours=9))


def _now_utc(year=2026, month=12, day=6, hour=0, minute=0, second=0):
    return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)


def test_event_update_is_next_jst_11_before_boundary():
    now = _now_utc(hour=1, minute=59, second=59)  # 10:59:59 JST
    schedule = build_reload_schedule(PlayerStatus(next_day_ts=0), now=now)
    assert schedule["event_update_at"] == int(
        datetime(2026, 12, 6, 11, 0, 0, tzinfo=JST).timestamp()
    )


def test_event_update_rolls_to_tomorrow_after_boundary():
    now = _now_utc(hour=2, minute=0, second=1)  # 11:00:01 JST
    schedule = build_reload_schedule(PlayerStatus(next_day_ts=0), now=now)
    assert schedule["event_update_at"] == int(
        datetime(2026, 12, 7, 11, 0, 0, tzinfo=JST).timestamp()
    )


def test_event_update_time_can_be_overridden_for_tests():
    now = _now_utc(hour=1)  # 10:00 JST
    schedule = build_reload_schedule(
        PlayerStatus(next_day_ts=0), now=now, event_update_time="12:30"
    )
    assert schedule["event_update_at"] == int(
        datetime(2026, 12, 6, 12, 30, 0, tzinfo=JST).timestamp()
    )


def test_event_update_time_env_is_ignored(monkeypatch):
    monkeypatch.setenv("HW_GENIE_EVENT_UPDATE_TIME", "12:30")
    now = _now_utc(hour=1)  # 10:00 JST
    schedule = build_reload_schedule(PlayerStatus(next_day_ts=0), now=now)
    expected = int(
        datetime(2026, 12, 6, 11, 0, 0, tzinfo=JST).timestamp()
    )
    assert EVENT_UPDATE_TIME_JST == "11:00"
    assert schedule["event_update_at"] == expected


def test_invalid_event_update_time_falls_back_to_game_constant(caplog):
    now = _now_utc(hour=1)  # 10:00 JST
    schedule = build_reload_schedule(
        PlayerStatus(next_day_ts=0), now=now, event_update_time="not-a-time"
    )
    assert schedule["event_update_at"] == int(
        datetime(2026, 12, 6, 11, 0, 0, tzinfo=JST).timestamp()
    )
    assert "game constant" in caplog.text


def test_game_day_reset_keeps_future_value():
    now = _now_utc(hour=0)
    next_day = int(now.timestamp()) + 3600
    schedule = build_reload_schedule(PlayerStatus(next_day_ts=next_day), now=now)
    assert schedule["game_day_reset_at"] == next_day


def test_game_day_reset_advances_past_value_by_one_day():
    now = _now_utc(hour=0)
    past = int(now.timestamp()) - 3600
    schedule = build_reload_schedule(PlayerStatus(next_day_ts=past), now=now)
    assert schedule["game_day_reset_at"] == past + DAY_SECONDS


def test_game_day_reset_at_now_is_returned_as_is():
    now = _now_utc(hour=0)
    schedule = build_reload_schedule(
        PlayerStatus(next_day_ts=int(now.timestamp())), now=now
    )
    assert schedule["game_day_reset_at"] == int(now.timestamp())


def test_game_day_reset_exactly_one_day_past_returns_now():
    now = _now_utc(hour=0)
    past = int(now.timestamp()) - DAY_SECONDS
    schedule = build_reload_schedule(PlayerStatus(next_day_ts=past), now=now)
    assert schedule["game_day_reset_at"] == int(now.timestamp())


def test_next_day_ts_above_max_is_dropped_but_event_kept():
    now = _now_utc(hour=0)
    schedule = build_reload_schedule(
        PlayerStatus(next_day_ts=MAX_SCHEDULE_EPOCH + 1), now=now
    )
    assert schedule["game_day_reset_at"] is None
    assert schedule["event_update_at"] == int(
        datetime(2026, 12, 6, 11, 0, 0, tzinfo=JST).timestamp()
    )


def test_missing_next_day_ts_is_none():
    now = _now_utc(hour=0)
    schedule = build_reload_schedule(PlayerStatus(next_day_ts=0), now=now)
    assert schedule["game_day_reset_at"] is None
    assert build_reload_schedule({}, now=now)["game_day_reset_at"] is None


def test_accepts_dict_player():
    now = _now_utc(hour=0)
    next_day = int(now.timestamp()) + 3600
    schedule = build_reload_schedule({"next_day_ts": next_day}, now=now)
    assert schedule["game_day_reset_at"] == next_day


def test_invalid_next_day_ts_is_treated_as_missing():
    now = _now_utc(hour=0)
    schedule = build_reload_schedule({"next_day_ts": "not-a-number"}, now=now)
    assert schedule["game_day_reset_at"] is None


def test_margin_default_and_override(monkeypatch):
    now = _now_utc(hour=0)
    monkeypatch.delenv("HW_GENIE_RELOAD_MARGIN_SECONDS", raising=False)
    assert (
        build_reload_schedule(PlayerStatus(), now=now)["margin_seconds"]
        == DEFAULT_MARGIN_SECONDS
    )
    monkeypatch.setenv("HW_GENIE_RELOAD_MARGIN_SECONDS", "5")
    assert build_reload_schedule(PlayerStatus(), now=now)["margin_seconds"] == 5


def test_empty_margin_env_uses_default(monkeypatch):
    now = _now_utc(hour=0)
    for raw in ("", "   "):
        monkeypatch.setenv("HW_GENIE_RELOAD_MARGIN_SECONDS", raw)
        assert (
            build_reload_schedule(PlayerStatus(), now=now)["margin_seconds"]
            == DEFAULT_MARGIN_SECONDS
        )


def test_negative_margin_is_clamped_to_zero():
    now = _now_utc(hour=0)
    schedule = build_reload_schedule(
        PlayerStatus(), now=now, margin_seconds=-10
    )
    assert schedule["margin_seconds"] == 0


def test_server_now_is_included():
    now = _now_utc(hour=0)
    schedule = build_reload_schedule(PlayerStatus(), now=now)
    assert schedule["server_now"] == int(now.timestamp())


def test_naive_now_is_treated_as_utc():
    now = datetime(2026, 12, 6, 5, 0, 0)  # naive -> UTC = 14:00 JST
    schedule = build_reload_schedule(
        PlayerStatus(), now=now, event_update_time="11:00"
    )
    assert schedule["event_update_at"] == int(
        datetime(2026, 12, 7, 11, 0, 0, tzinfo=JST).timestamp()
    )


def test_exact_event_boundary_rolls_to_tomorrow():
    now = datetime(2026, 12, 6, 2, 0, 0, tzinfo=timezone.utc)  # 11:00:00 JST
    schedule = build_reload_schedule(
        PlayerStatus(), now=now, event_update_time="11:00"
    )
    assert schedule["event_update_at"] == int(
        datetime(2026, 12, 7, 11, 0, 0, tzinfo=JST).timestamp()
    )
