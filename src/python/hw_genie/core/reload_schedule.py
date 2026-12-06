"""Reload schedule calculation for the userscript.

The auth server returns this schedule in the ``/auth`` response. The
userscript uses it to reload the game tab at the account's daily reset and
at the global event update time.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)

# Hero Wars event updates are announced in JST. A fixed +09:00 offset is used
# because the game itself only exposes integer timezone offsets (no DST).
JST = timezone(timedelta(hours=9))
DAY_SECONDS = 86400
# Hero Wars updates events globally at 02:00 UTC (11:00 JST). This is a
# game-side constant, not a user setting.
EVENT_UPDATE_TIME_JST = "11:00"
DEFAULT_MARGIN_SECONDS = 90
# Matches the userscript bound (2100-01-01). Corrupt per-account reset values
# beyond it are dropped without rejecting the rest of the schedule.
MAX_SCHEDULE_EPOCH = 4102444800


def _parse_hhmm(value: str) -> tuple[int, int]:
    """Parse ``HH:MM`` and validate the range."""
    parts = str(value).strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"invalid HH:MM value: {value!r}")
    try:
        hour = int(parts[0])
        minute = int(parts[1])
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid HH:MM value: {value!r}") from exc
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"invalid HH:MM value: {value!r}")
    return hour, minute


def _next_event_update_at(now: datetime, hhmm: str) -> int:
    """Return the next occurrence of ``hhmm`` JST as a Unix timestamp.

    The candidate time is inclusive only in the sense that the current instant
    is not reused: if it is at or before ``now``, it advances to the next day.
    An exact ``11:00:00`` JST therefore returns tomorrow's boundary.
    """
    hour, minute = _parse_hhmm(hhmm)
    local = now.astimezone(JST)
    candidate = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= local:
        candidate += timedelta(days=1)
    return int(candidate.timestamp())


def _next_occurrence(base_ts: int, now_ts: int, step: int = DAY_SECONDS) -> int:
    """Return ``base_ts`` itself if it is not in the past, else the next step.

    Ceiling division keeps the result at ``now_ts`` when it is an exact whole
    step past ``base_ts`` (the TypeScript userscript behaves the same way).
    """
    if base_ts >= now_ts:
        return base_ts
    delta = now_ts - base_ts
    steps = (delta + step - 1) // step
    return base_ts + steps * step


def _read_player_value(player: Any, key: str) -> Any:
    if isinstance(player, dict):
        return player.get(key)
    return getattr(player, key, None)


def _read_margin(margin_seconds: int | None) -> int:
    if margin_seconds is not None:
        return max(0, int(margin_seconds))
    raw = os.environ.get("HW_GENIE_RELOAD_MARGIN_SECONDS")
    if raw is None or not raw.strip():
        return DEFAULT_MARGIN_SECONDS
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        logger.warning(
            "invalid HW_GENIE_RELOAD_MARGIN_SECONDS=%r; using default %s",
            raw,
            DEFAULT_MARGIN_SECONDS,
        )
        return DEFAULT_MARGIN_SECONDS


def build_reload_schedule(
    player: Any,
    now: datetime | None = None,
    event_update_time: str | None = None,
    margin_seconds: int | None = None,
) -> dict[str, Any]:
    """Build the ``reload_schedule`` payload for the userscript.

    Args:
        player: ``PlayerStatus`` or a dict containing ``next_day_ts``.
        now: Override for tests. Naive values are treated as UTC.
        event_update_time: Test-only override. Production uses the game
            constant ``EVENT_UPDATE_TIME_JST``.
        margin_seconds: Override for ``HW_GENIE_RELOAD_MARGIN_SECONDS``.
    """
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    now_ts = int(current.timestamp())

    hhmm = event_update_time or EVENT_UPDATE_TIME_JST
    try:
        event_update_at = _next_event_update_at(current, hhmm)
    except ValueError:
        logger.warning(
            "invalid event_update_time=%r; using game constant %s",
            hhmm,
            EVENT_UPDATE_TIME_JST,
        )
        event_update_at = _next_event_update_at(current, EVENT_UPDATE_TIME_JST)

    raw_reset = _read_player_value(player, "next_day_ts")
    try:
        reset_ts = int(raw_reset or 0)
    except (TypeError, ValueError):
        reset_ts = 0

    game_day_reset_at = (
        _next_occurrence(reset_ts, now_ts)
        if 0 < reset_ts <= MAX_SCHEDULE_EPOCH
        else None
    )

    return {
        "game_day_reset_at": game_day_reset_at,
        "event_update_at": event_update_at,
        "margin_seconds": _read_margin(margin_seconds),
        "server_now": now_ts,
    }
