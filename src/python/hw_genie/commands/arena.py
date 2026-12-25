"""Arena v1: status, ranking, team presets, and targeted attacks.

Scope: normal Arena only. Grand Arena can be described by the private
``_GRAND_MODE`` scaffold, but every runner rejects it until a later release.

Safety rules:
- Only players ranked *above* the current account can be attacked.
- A live attack is accepted only for players in the latest
  ``arenaFindEnemies`` candidate list (range-check ``true`` alone is not
  enough). The list rotates, so it is refreshed up to
  ``DEFAULT_CANDIDATE_RETRIES`` extra times while waiting for the target.
  There is no fixed "N ranks above" cutoff: candidates may include players
  farther than the roughly 13 ranks observed so far.
- ``--dry-run`` performs the same candidate preflight and
  ``arenaCheckTargetRange`` call, but never calls ``arenaAttack``.
- Experimental exception: ``--from-snapshot`` skips
  ``arenaFindEnemies`` and attacks a saved candidate directly. The upper-only
  rule is still always enforced from a fresh ``topGet`` (the target must be in
  the current top 50 so its current rank can be verified), and a false
  ``arenaCheckTargetRange`` stops the attack unless ``--force`` is given.
  ``--force`` is only valid together with ``--from-snapshot``.
- ``arenaCheckTargetRange`` accepts at most 3 IDs per request; callers are
  batched accordingly.
- ``arena auto`` builds its plan only from this account's own attacks in the
  battle corpus (filtered by the player id), so another account's lineup is
  never sent. Automated runners hand an exclusion loader to the attack
  functions, which is called after the range check and immediately before the
  dry-run result or the send: a target that joined the guild mid-run is
  skipped at the last possible moment.
- ``arenaAttack`` is sent exactly once (``max_retries=0``): a timeout after the
  server accepted the request must not trigger a second attack.

The verified API shapes live in ``docs/api/ARENA_API.md``, together with the
empirical rank-window observations. That window is rank/league-dependent (not
a fixed ±21 rule); the ``*CheckTargetRange`` response is authoritative.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Iterator

from hw_genie.core.client import (
    ApiAction,
    Emojis,
    ErrorName,
    HWClient,
    HWResponse,
    ResponseStatus,
)
from hw_genie.core.battle_log import PlanCandidate, lineup_key_from_ids, query_plans
from hw_genie.core.library import id_label
from hw_genie.core.utils import display_width, pad

# Re-exported: the parser default for ``arena target-watch --min-gap`` lives in
# the lightweight ``battle.engine`` module so ``main`` does not need to import
# this module (and its dependencies) for every subcommand.
from hw_genie.battle.engine import DEFAULT_CANDIDATE_RETRIES, DEFAULT_WATCH_MIN_GAP

# Arena attack attempts / cooldown live in ``userGetInfo.refillable``.
ARENA_ATTACK_REFILLABLE_ID = 6
ARENA_COOLDOWN_REFILLABLE_ID = 5
ARENA_MAX_ATTEMPTS = 5

# ``*CheckTargetRange`` rejects 4+ ids with ERROR TooMany.
MAX_RANGE_IDS = 3
# ``*Attack`` only accepts players in the latest ``*FindEnemies`` list. The
# list rotates, so refresh it ``DEFAULT_CANDIDATE_RETRIES`` extra times while
# waiting for the requested target to appear (defined in
# ``battle.engine`` and re-exported here).

# Shared dry-run completion line, so every runner reports the same
# "verified but not sent" state to the operator. ``arena attack`` has no
# ``--execute`` flag (only ``--dry-run``), so the wording stays neutral.
_DRY_RUN_VERIFIED = "Dry-run: preflight passed; no arenaAttack was sent."

# Config key in account_configs: {"arena": {name: {heroes, pet?, favor, banners?}}}
ARENA_TEAM_PRESETS_KEY = "arena_team_presets"
# Config key in account_configs: {"team": name} (default preset for --team omitted)
ARENA_DEFAULTS_KEY = "arena_defaults"
# Config key in account_configs for the manual-verification snapshot.
ARENA_SNAPSHOT_KEY = "arena_snapshot"

_PRESET_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")

# Kinds of ``*FindEnemies`` list wrappers seen/expected across modes.
_CANDIDATE_LIST_KEYS = ("enemies", "list", "candidates", "targets", "items")


class ArenaError(Exception):
    """User-facing Arena error (validation, target resolution, API rejection)."""


class ArenaAttackUncertain(ArenaError):
    """The attack was sent but its outcome could not be determined.

    Callers must abort instead of retrying or moving to another target: the
    server may have consumed an attempt and started a battle.
    """


class ArenaAttackRejected(ArenaError):
    """The attack was sent but the server explicitly refused it.

    ``arenaAttack`` can return ``NotAvailable`` (e.g. the target is no longer a
    valid candidate) after the request reached the server. This is *not* a
    preflight failure: the attempt may already be consumed, so callers must
    record a warning and stop instead of retrying or claiming nothing was sent.
    """


@dataclass(frozen=True)
class ArenaMode:
    """Method/field names for Arena or Grand Arena."""

    key: str
    get_all: ApiAction
    find_enemies: ApiAction
    check_range: ApiAction
    attack: ApiAction
    top_type: str
    place_field: str
    team_field: str


ARENA_MODE = ArenaMode(
    key="arena",
    get_all=ApiAction.ARENA_GET_ALL,
    find_enemies=ApiAction.ARENA_FIND_ENEMIES,
    check_range=ApiAction.ARENA_CHECK_TARGET_RANGE,
    attack=ApiAction.ARENA_ATTACK,
    top_type="arena",
    place_field="arenaPlace",
    team_field="arena",
)

_GRAND_MODE = ArenaMode(
    key="grand",
    get_all=ApiAction.ARENA_GET_ALL,
    find_enemies=ApiAction.GRAND_FIND_ENEMIES,
    check_range=ApiAction.GRAND_CHECK_TARGET_RANGE,
    attack=ApiAction.GRAND_ATTACK,
    top_type="grand",
    place_field="grandPlace",
    team_field="grand",
)


def _require_arena_mode(mode: ArenaMode) -> None:
    """Reject non-Arena modes until the 3-team GA shape is implemented."""
    if mode.key != ARENA_MODE.key:
        raise ArenaError("Grand Arena is not implemented yet.")


def _normalize_banner(value: Any) -> int | None:
    """Return a banner ID, treating the ``0`` sentinel (and gaps) as absent."""
    banner = _safe_int(value, None)
    if banner is None or banner <= 0:
        return None
    return banner


def _normalize_hero_ids(values: Any) -> list[int]:
    """Hero IDs below the pet floor, dropping absent/non-numeric entries."""
    if not isinstance(values, list):
        return []
    heroes: list[int] = []
    for value in values:
        hero_id = _safe_int(value.get("id") if isinstance(value, dict) else value, None)
        if hero_id is None or hero_id <= 0 or hero_id >= 6000:
            continue
        heroes.append(hero_id)
    return heroes


def _normalize_pet_id(value: Any) -> int | None:
    """Return a pet ID (>= 6000), or None when absent/below the pet floor."""
    pet = _safe_int(value, None)
    if pet is None or pet < 6000:
        return None
    return pet


def _split_team_ids(values: Any) -> tuple[list[int], int | None]:
    """Split an API ``heroes`` list into hero IDs and the first pet ID."""
    heroes: list[int] = []
    pet: int | None = None
    if isinstance(values, list):
        for value in values:
            team_id = _safe_int(
                value.get("id") if isinstance(value, dict) else value, None
            )
            if team_id is None or team_id <= 0:
                continue
            if team_id >= 6000:
                if pet is None:
                    pet = team_id
            else:
                heroes.append(team_id)
    return heroes, pet


@dataclass
class ArenaTeam:
    """A normalized Arena team (heroes + optional pet/favor/banner)."""

    heroes: list[int] = field(default_factory=list)
    pet: int | None = None
    favor: dict[int, int] = field(default_factory=dict)
    banners: list[int] = field(default_factory=list)

    @property
    def banner(self) -> int | None:
        return next((b for b in self.banners if b), None)


@dataclass
class ArenaTarget:
    user_id: int
    place: int
    name: str | None = None
    power: int | None = None
    # Candidate entry captured while resolving the target, so the attack step
    # does not have to re-run the rotating-list retry loop.
    candidate: ArenaTopEntry | None = field(default=None, compare=False, repr=False)
    # topGet entry captured while resolving the target. Kept separate from
    # ``candidate`` so the attack path's semantics (candidate == live
    # *FindEnemies hit) stay unchanged.
    top_entry: ArenaTopEntry | None = field(default=None, compare=False, repr=False)


@dataclass
class ArenaTopEntry:
    place: int
    user_id: int
    name: str | None = None
    power: int | None = None
    heroes: list[int] = field(default_factory=list)
    pet: int | None = None
    banner: int | None = None


@dataclass
class ArenaSnapshot:
    """A saved ``*FindEnemies`` response for manual verification."""

    own_place: int
    candidates: list[ArenaTopEntry] = field(default_factory=list)
    saved_at: str = ""


@dataclass
class ArenaTop:
    entries: list[ArenaTopEntry] = field(default_factory=list)
    own_place: int | None = None
    raw: dict | None = None


@dataclass
class ArenaStatus:
    place: int
    grand_place: int
    user_id: int | None
    name: str | None
    attempts: int | None
    cooldown: int | None
    saved_team: ArenaTeam | None
    defense_team: ArenaTeam | None = None


@dataclass
class ArenaAttackResult:
    dry_run: bool
    accepted: bool
    win: bool | None = None
    old_place: int | None = None
    new_place: int | None = None
    warning: str | None = None


# ---------------------------------------------------------------------------
# Small parsing helpers
# ---------------------------------------------------------------------------


def _safe_int(value: Any, default: int | None = 0) -> int | None:
    """int conversion that rejects bools and returns ``default`` on failure."""
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return default


def _human_int(value: int | None) -> str:
    """Render an optional int for the tables; ``None`` (unknown) becomes ``"?"``."""
    return "?" if value is None else str(value)


def _unwrap_item(item: Any) -> Any:
    """Unwrap ``{"result": {"response": X}}`` / ``{"response": X}`` to X."""
    if not isinstance(item, dict):
        return item
    if "result" in item:
        result = item.get("result")
        if isinstance(result, dict) and "response" in result:
            return result.get("response")
        return result
    if "response" in item:
        return item.get("response")
    return item


def _response_map(detail: Any) -> dict[str, Any]:
    """Map ``ident`` -> response body for single- and multi-call responses."""
    if not isinstance(detail, dict):
        return {}
    if "response" in detail:
        return {"body": detail.get("response")}
    return {str(ident): _unwrap_item(item) for ident, item in detail.items()}


def _parse_top_entry(item: Any, users: dict[Any, Any]) -> ArenaTopEntry | None:
    if not isinstance(item, dict):
        return None
    place = _safe_int(item.get("place"), None)
    user_id = _safe_int(item.get("userId"), None)
    if place is None or place <= 0 or user_id is None or user_id <= 0:
        return None

    user = item.get("user")
    if not isinstance(user, dict):
        user = users.get(str(user_id)) or users.get(user_id)
        if not isinstance(user, dict):
            user = {}

    heroes, pet = _split_team_ids(item.get("heroes"))

    banner: int | None = None
    raw_banners = item.get("banners")
    if isinstance(raw_banners, list):
        for entry in raw_banners:
            banner = _normalize_banner(entry.get("id") if isinstance(entry, dict) else entry)
            if banner is not None:
                break
    elif isinstance(raw_banners, dict):
        banner = _normalize_banner(raw_banners.get("id"))

    return ArenaTopEntry(
        place=place,
        user_id=user_id,
        name=user.get("name") if isinstance(user.get("name"), str) else None,
        power=_safe_int(item.get("power"), None),
        heroes=heroes,
        pet=pet,
        banner=banner,
    )


def parse_top_response(response: Any) -> ArenaTop:
    """Parse a ``topGet`` response body (``{top, place, users}``)."""
    if not isinstance(response, dict):
        return ArenaTop()
    users = response.get("users")
    if not isinstance(users, dict):
        users = {}
    raw_top = response.get("top")
    entries: list[ArenaTopEntry] = []
    if isinstance(raw_top, list):
        entries = [
            entry
            for entry in (_parse_top_entry(item, users) for item in raw_top)
            if entry is not None
        ]
    return ArenaTop(
        entries=entries,
        own_place=_safe_int(response.get("place"), None),
        raw=response,
    )


def _candidate_items(response: Any) -> list[Any]:
    if isinstance(response, list):
        return response
    if not isinstance(response, dict):
        return []
    for key in _CANDIDATE_LIST_KEYS:
        value = response.get(key)
        if isinstance(value, list):
            return value
    # Fallback: first list of dict-like entries carrying userId/place.
    for value in response.values():
        if (
            isinstance(value, list)
            and value
            and all(isinstance(v, dict) for v in value)
            and any("userId" in v or "place" in v for v in value)
        ):
            return value
    return []


def parse_candidates_response(response: Any) -> list[ArenaTopEntry]:
    """Parse an ``arenaFindEnemies`` / ``grandFindEnemies`` response body."""
    return [
        entry
        for entry in (_parse_top_entry(item, {}) for item in _candidate_items(response))
        if entry is not None
    ]


def parse_range_response(detail: Any) -> dict[int, bool]:
    """Parse ``*CheckTargetRange`` into ``{userId: bool}``."""
    if not isinstance(detail, dict):
        return {}
    payload = detail.get("response", detail)
    if not isinstance(payload, dict):
        return {}
    parsed: dict[int, bool] = {}
    for key, value in payload.items():
        user_id = _safe_int(key, None)
        if user_id is None:
            continue
        if isinstance(value, bool):
            parsed[user_id] = value
        elif isinstance(value, (int, float)):
            parsed[user_id] = bool(value)
        elif isinstance(value, str) and value.strip().lower() in ("true", "false"):
            parsed[user_id] = value.strip().lower() == "true"
    return parsed


# ---------------------------------------------------------------------------
# Validation / team resolution
# ---------------------------------------------------------------------------


def _validate_hero_ids(heroes: list[int]) -> None:
    if len(heroes) != 5:
        raise ArenaError(f"Arena team must have exactly 5 heroes (got {len(heroes)}).")
    for hero_id in heroes:
        if isinstance(hero_id, bool) or not isinstance(hero_id, int) or not (1 <= hero_id < 6000):
            raise ArenaError(f"Invalid hero ID {hero_id!r}: heroes must be integers below 6000.")
    if len(set(heroes)) != len(heroes):
        raise ArenaError("Arena team heroes must be unique.")


def _validate_pet_id(pet: int) -> None:
    if isinstance(pet, bool) or not isinstance(pet, int) or pet < 6000:
        raise ArenaError(f"Invalid pet ID {pet!r}: pets must be integers >= 6000.")


def _validate_favor_map(favor: dict[int, int], heroes: list[int] | None) -> None:
    for hero_id, patron_id in favor.items():
        if heroes is not None and hero_id not in heroes:
            raise ArenaError(
                f"Favor hero {hero_id} is not part of the selected team ({heroes})."
            )
        if isinstance(patron_id, bool) or not isinstance(patron_id, int) or patron_id <= 0:
            raise ArenaError(f"Invalid patron pet ID {patron_id!r} for hero {hero_id}.")


def _validate_banners(banners: list[int]) -> None:
    selected = [banner for banner in banners if banner != 0]
    if len(selected) > 1:
        raise ArenaError(f"Arena team accepts at most 1 banner (got {len(selected)}).")
    for banner in selected:
        if isinstance(banner, bool) or not isinstance(banner, int) or banner < 1:
            raise ArenaError(f"Invalid banner ID {banner!r}: banners must be positive.")


def validate_team(team: ArenaTeam) -> None:
    """Validate an Arena team before any attack-related API call."""
    if not isinstance(team, ArenaTeam):
        raise ArenaError("Arena team is invalid.")
    heroes = list(team.heroes or [])
    _validate_hero_ids(heroes)
    if team.pet is not None:
        _validate_pet_id(team.pet)
    _validate_favor_map(team.favor or {}, heroes)
    _validate_banners(team.banners or [])


def validate_partial_team(
    *,
    heroes: list[int] | None = None,
    pet: int | None = None,
    banner: int | None = None,
    favor: dict[int, int] | None = None,
) -> None:
    """Validate only the fields supplied on the command line, before any API call.

    Favor hero membership needs the resolved heroes, so it is skipped when
    ``heroes`` is None and re-checked by :func:`validate_team` after the team
    is resolved. Patron IDs are always checked.
    """
    hero_ids = list(heroes) if heroes is not None else None
    if hero_ids is not None:
        _validate_hero_ids(hero_ids)
    if pet is not None:
        _validate_pet_id(pet)
    if favor is not None:
        _validate_favor_map(favor, hero_ids)
    if banner is not None:
        _validate_banners([banner])


def parse_favor_args(raw: list[str] | None) -> dict[int, int] | None:
    """Parse repeatable ``--favor HERO=PATRON`` values (None when omitted)."""
    if raw is None:
        return None
    favor: dict[int, int] = {}
    for value in raw:
        text = str(value).strip()
        parts = text.split("=")
        if len(parts) != 2:
            raise ArenaError(f"Invalid --favor value {value!r}; expected HERO=PATRON.")
        try:
            hero_id = int(parts[0])
            patron_id = int(parts[1])
        except ValueError as exc:
            raise ArenaError(f"Invalid --favor value {value!r}; expected HERO=PATRON.") from exc
        if hero_id <= 0 or patron_id <= 0:
            raise ArenaError(f"Invalid --favor value {value!r}; IDs must be positive.")
        if hero_id in favor:
            raise ArenaError(f"Duplicate --favor for hero {hero_id}.")
        favor[hero_id] = patron_id
    return favor


def resolve_team(
    *,
    heroes: list[int] | None = None,
    pet: int | None = None,
    banner: int | None = None,
    favor: dict[int, int] | None = None,
    preset: ArenaTeam | None = None,
    saved: ArenaTeam | None = None,
) -> tuple[ArenaTeam, list[int]]:
    """Resolve a team with direct flags > preset > saved team, field by field.

    Each field falls back independently: a preset that only defines heroes
    still inherits the saved team's pet/banner. Favor precedence is explicit
    ``--favor`` > preset favor > saved favor for the selected heroes. Missing
    entries are returned as hero IDs for a warning.
    """
    if heroes is not None:
        selected_heroes = [int(h) for h in heroes]
    elif preset is not None and preset.heroes:
        selected_heroes = list(preset.heroes)
    elif saved is not None:
        selected_heroes = list(saved.heroes)
    else:
        selected_heroes = []
    if not selected_heroes:
        raise ArenaError(
            "No Arena team selected and no saved Arena team was found. "
            "Pass --heroes (and optionally --pet/--banner/--favor) or use --team."
        )

    if pet is not None:
        selected_pet: int | None = pet
    elif preset is not None and preset.pet is not None:
        selected_pet = preset.pet
    else:
        selected_pet = saved.pet if saved is not None else None

    if banner is not None:
        # 0 is the game's "no banner" sentinel: an explicit 0 suppresses the
        # preset/saved banner instead of falling back to it.
        selected_banner = None if banner == 0 else banner
    elif preset is not None and preset.banner is not None:
        selected_banner = preset.banner
    else:
        selected_banner = saved.banner if saved is not None else None

    merged_favor: dict[int, int] = {}
    if favor is not None:
        merged_favor = dict(favor)
    else:
        if preset is not None:
            merged_favor.update(
                {h: p for h, p in preset.favor.items() if h in selected_heroes}
            )
        if saved is not None:
            for hero_id in selected_heroes:
                if hero_id not in merged_favor and hero_id in saved.favor:
                    merged_favor[hero_id] = saved.favor[hero_id]

    team = ArenaTeam(
        heroes=selected_heroes,
        pet=selected_pet,
        favor=merged_favor,
        banners=[selected_banner] if selected_banner is not None else [],
    )
    validate_team(team)
    missing = [h for h in selected_heroes if h not in team.favor]
    return team, missing


def build_attack_args(user_id: int, team: ArenaTeam) -> dict[str, Any]:
    """Build the ``arenaAttack.args`` payload (omit absent optional fields)."""
    args: dict[str, Any] = {
        "userId": int(user_id),
        "heroes": [int(h) for h in team.heroes],
    }
    if team.pet is not None:
        args["pet"] = int(team.pet)
    if team.favor:
        args["favor"] = {str(h): int(p) for h, p in team.favor.items()}
    banners = [int(b) for b in team.banners[:1] if b]
    if banners:
        args["banners"] = banners
    return args


def parse_attack_result(detail: Any) -> ArenaAttackResult | None:
    """Parse ``response.battles[0].result``; None when the shape is unknown."""
    if not isinstance(detail, dict):
        return None
    response = detail.get("response", detail)
    if not isinstance(response, dict):
        return None
    battles = response.get("battles")
    if not isinstance(battles, list) or not battles:
        return None
    first = battles[0]
    if not isinstance(first, dict):
        return None
    result = first.get("result")
    if not isinstance(result, dict) or not result:
        return None
    win = result.get("win")
    if not isinstance(win, bool):
        return None
    return ArenaAttackResult(
        dry_run=False,
        accepted=True,
        win=win,
        old_place=_safe_int(result.get("oldPlace"), None),
        new_place=_safe_int(result.get("newPlace"), None),
    )


# ---------------------------------------------------------------------------
# Read APIs
# ---------------------------------------------------------------------------


def _refillable_amount(user: dict, refillable_id: int) -> int | None:
    raw = user.get("refillable")
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict) and _safe_int(item.get("id"), None) == refillable_id:
                return _safe_int(item.get("amount"), None)
        return None
    if isinstance(raw, dict):
        for key in (str(refillable_id), refillable_id):
            if key in raw:
                return _safe_int(raw[key], None)
    return None


def fetch_saved_team(
    client: HWClient, mode: ArenaMode = ARENA_MODE
) -> ArenaTeam | None:
    """Fetch the saved team/favor/banner for the mode (None when unavailable)."""
    _require_arena_mode(mode)
    res = client.call(
        {
            "calls": [
                {"name": ApiAction.TEAM_GET_ALL, "args": {}, "ident": "team"},
                {"name": ApiAction.TEAM_GET_FAVOR, "args": {}, "ident": "favor"},
                {"name": ApiAction.TEAM_GET_BANNERS, "args": {}, "ident": "banner"},
            ]
        }
    )
    client.sleep()
    if not res.is_success:
        return None

    responses = _response_map(res.detail)
    team_body = responses.get("team")
    saved = team_body.get(mode.team_field) if isinstance(team_body, dict) else None
    if not isinstance(saved, list) or len(saved) < 5:
        return None

    heroes: list[int] = []
    for value in saved[:5]:
        hero_id = _safe_int(value, None)
        if hero_id is None or hero_id <= 0:
            return None
        heroes.append(hero_id)

    pet: int | None = None
    if len(saved) >= 6:
        pet = _normalize_pet_id(saved[5])

    favor: dict[int, int] = {}
    favor_body = responses.get("favor")
    raw_favor = favor_body.get(mode.team_field) if isinstance(favor_body, dict) else None
    if isinstance(raw_favor, dict):
        for hero_key, patron in raw_favor.items():
            hero_id = _safe_int(hero_key, None)
            patron_id = _safe_int(patron, None)
            # Ignore stale favor entries for heroes outside the saved team.
            if hero_id in heroes and patron_id is not None:
                favor[hero_id] = patron_id

    banners: list[int] = []
    banner_body = responses.get("banner")
    raw_banner = banner_body.get(mode.team_field) if isinstance(banner_body, dict) else None
    if isinstance(raw_banner, list):
        raw_banner = raw_banner[0] if raw_banner else None
    banner = _normalize_banner(raw_banner)
    if banner is not None:
        banners.append(banner)

    team = ArenaTeam(heroes=heroes, pet=pet, favor=favor, banners=banners)
    try:
        validate_team(team)
    except ArenaError:
        return None
    return team


def _parse_defense_team(arena: dict[str, Any]) -> ArenaTeam | None:
    """Parse ``arenaGetAll.arenaHeroes`` (defense heroes + pet)."""
    raw = arena.get("arenaHeroes")
    if not isinstance(raw, list):
        return None
    heroes, pet = _split_team_ids(raw)
    if len(heroes) != 5 or len(set(heroes)) != 5:
        return None
    return ArenaTeam(heroes=heroes, pet=pet, banners=[])


def _defense_signature(team: ArenaTeam | None) -> tuple[frozenset[int], int | None] | None:
    if team is None:
        return None
    return frozenset(team.heroes), team.pet


def fetch_arena_status(
    client: HWClient, mode: ArenaMode = ARENA_MODE
) -> ArenaStatus:
    """Resolve own rank, attempts/cooldown, and the saved team."""
    _require_arena_mode(mode)
    res = client.call(
        {
            "calls": [
                {"name": ApiAction.USER_GET_INFO, "args": {}, "ident": "user"},
                {"name": mode.get_all, "args": {}, "ident": "arena"},
            ]
        }
    )
    client.sleep()
    if not res.is_success:
        raise ArenaError(
            f"Could not read Arena status ({res.error_name or res.status.value})."
        )

    responses = _response_map(res.detail)
    user = responses.get("user") or {}
    arena = responses.get("arena") or {}
    if not isinstance(user, dict):
        user = {}
    if not isinstance(arena, dict):
        arena = {}

    place = _safe_int(arena.get(mode.place_field), None)
    if place is None or place <= 0:
        raise ArenaError(
            f"Could not read your {mode.key} rank from {mode.get_all.value}; "
            "refusing to continue."
        )
    grand_place = _safe_int(arena.get("grandPlace"), 0) or 0

    user_id = _safe_int(user.get("id"), None)
    name = user.get("name") if isinstance(user.get("name"), str) else None
    saved_team = fetch_saved_team(client, mode)

    return ArenaStatus(
        place=place,
        grand_place=grand_place,
        user_id=user_id,
        name=name,
        attempts=_refillable_amount(user, ARENA_ATTACK_REFILLABLE_ID),
        cooldown=_refillable_amount(user, ARENA_COOLDOWN_REFILLABLE_ID),
        saved_team=saved_team,
        defense_team=_parse_defense_team(arena),
    )


def fetch_own_place(client: HWClient, mode: ArenaMode = ARENA_MODE) -> int:
    """Read only ``arenaGetAll`` and return the mode's own rank.

    Used before an attack (so a rank change between the earlier status fetch
    and the attack cannot widen the upper-only boundary) and by the read-only
    ``arena snapshot`` view as the ``topGet`` fallback.
    """
    _require_arena_mode(mode)
    res = client.call(
        {"calls": [{"name": mode.get_all, "args": {}, "ident": "arena"}]}
    )
    client.sleep()
    if not res.is_success:
        raise ArenaError(
            f"Could not read your {mode.key} rank from {mode.get_all.value} "
            f"({res.error_name or res.status.value}); refusing to attack."
        )
    responses = _unwrap_item(res.detail)
    place = (
        _safe_int(responses.get(mode.place_field), None)
        if isinstance(responses, dict)
        else None
    )
    if place is None or place <= 0:
        raise ArenaError(
            f"Could not read your {mode.key} rank from {mode.get_all.value}; "
            "refusing to attack."
        )
    return place


def _resolve_own_place(
    top_place: int | None, fallback: Callable[[], int | None]
) -> int:
    """Return a positive own rank, preferring the fresher ``topGet`` value.

    ``topGet`` has been observed to report ``place: 0`` when the own rank is
    unavailable. ``None`` and non-positive values are therefore treated as
    missing so the upper-only rule never compares against an invalid rank.
    ``fallback`` is only called when ``top_place`` is unusable. Read-only
    callers that only need to display the rank may pass ``fallback=lambda: None``
    and handle the raised error, so every resolution path shares this rule.
    """
    if top_place is not None and top_place > 0:
        return top_place
    place = fallback()
    if place is None or place <= 0:
        raise ArenaError(
            "Could not determine your current arena rank; refusing to resolve "
            "or attack a target. Refresh the ranking and try again."
        )
    return place


def fetch_arena_top(client: HWClient, mode: ArenaMode = ARENA_MODE) -> ArenaTop:
    _require_arena_mode(mode)
    res = client.call(
        {
            "calls": [
                {
                    "name": ApiAction.TOP_GET,
                    "args": {"type": mode.top_type, "extraId": 0},
                    "ident": "body",
                }
            ]
        }
    )
    client.sleep()
    if not res.is_success:
        raise ArenaError(f"topGet failed ({res.error_name or res.status.value}).")
    response = _unwrap_item(res.detail)
    return parse_top_response(response)


def fetch_arena_candidates(
    client: HWClient, mode: ArenaMode = ARENA_MODE
) -> list[ArenaTopEntry]:
    _require_arena_mode(mode)
    res = client.call(
        {"calls": [{"name": mode.find_enemies, "args": {}, "ident": "body"}]}
    )
    client.sleep()
    if not res.is_success:
        raise ArenaError(
            f"{mode.find_enemies.value} failed ({res.error_name or res.status.value})."
        )
    return parse_candidates_response(_unwrap_item(res.detail))


def _validate_candidate_retries(retries: int) -> int:
    if isinstance(retries, bool) or not isinstance(retries, int) or retries < 0:
        raise ArenaError(
            f"candidate_retries must be a non-negative integer (got {retries!r})."
        )
    return retries


def fetch_candidate(
    client: HWClient,
    *,
    user_id: int | None = None,
    place: int | None = None,
    retries: int = DEFAULT_CANDIDATE_RETRIES,
    mode: ArenaMode = ARENA_MODE,
    quiet: bool = False,
) -> ArenaTopEntry | None:
    """Return the target's current ``*FindEnemies`` entry.

    ``*Attack`` only accepts players present in the most recent candidate list,
    and the list rotates between calls. ``retries`` counts refreshes *after*
    the first call, so up to ``retries + 1`` requests are made. Identify the
    target by ``user_id`` (stable) or ``place`` (for ``--rank`` resolution).
    ``quiet`` suppresses the per-refresh status line (used by ``arena plan``
    JSON output so stdout stays machine-parseable).

    There is deliberately no fixed "N ranks above" limit here: the candidate
    window observed so far is roughly 1-13 ranks above, but a higher-ranked
    player can appear as a candidate. Membership in this list is the only
    extra requirement beyond a ``*CheckTargetRange`` result of ``true``.
    """
    _require_arena_mode(mode)
    if (user_id is None) == (place is None):
        raise ArenaError("fetch_candidate requires exactly one of user_id or place.")
    retries = _validate_candidate_retries(retries)
    for attempt in range(retries + 1):
        candidates = fetch_arena_candidates(client, mode)
        for entry in candidates:
            if user_id is not None and entry.user_id == user_id:
                return entry
            if place is not None and entry.place == place:
                return entry
        if attempt < retries and not quiet:
            label = f"userId {user_id}" if user_id is not None else f"rank {place}"
            print(
                f"{Emojis.INFO}Target ({label}) is not in the current candidates; "
                f"refreshing ({attempt + 1}/{retries})."
            )
    return None


def _chunked(items: list[int], size: int) -> Iterator[list[int]]:
    for index in range(0, len(items), size):
        yield items[index : index + size]


def check_target_range(
    client: HWClient, ids: list[int], mode: ArenaMode = ARENA_MODE
) -> dict[int, bool]:
    """Check attackability, splitting IDs into API-sized chunks (max 3)."""
    _require_arena_mode(mode)
    wanted = [int(i) for i in ids]
    result: dict[int, bool] = {}
    for chunk in _chunked(wanted, MAX_RANGE_IDS):
        res = client.call(
            {
                "calls": [
                    {
                        "name": mode.check_range,
                        "args": {"ids": chunk},
                        "ident": "body",
                    }
                ]
            }
        )
        client.sleep()
        if not res.is_success:
            error = res.error_name or res.status.value
            if error == ErrorName.TOO_MANY.value:
                raise ArenaError(
                    "TooMany: target range check accepts at most "
                    f"{MAX_RANGE_IDS} ids per request."
                )
            raise ArenaError(f"{mode.check_range.value} failed ({error}).")
        result.update(parse_range_response(res.detail))
    return result


# ---------------------------------------------------------------------------
# Target resolution
# ---------------------------------------------------------------------------


def _find_entry(
    entries: list[ArenaTopEntry], *, rank: int | None = None, user_id: int | None = None
) -> ArenaTopEntry | None:
    for entry in entries:
        if rank is not None and entry.place == rank:
            return entry
        if user_id is not None and entry.user_id == user_id:
            return entry
    return None


def resolve_target(
    client: HWClient,
    status: ArenaStatus,
    *,
    rank: int | None = None,
    user_id: int | None = None,
    candidate_retries: int = DEFAULT_CANDIDATE_RETRIES,
    mode: ArenaMode = ARENA_MODE,
    quiet: bool = False,
) -> ArenaTarget:
    """Resolve ``--rank`` / ``--user-id`` to a target ranked above the player.

    The own rank from ``topGet`` (``ArenaTop.own_place``) is preferred over the
    earlier ``status.place`` because it is fresher; the earlier value is only a
    fallback when ``topGet`` omits ``place`` or reports 0/negative. If neither
    yields a positive rank, resolution stops with a clear error. Targets outside
    the top 50 are resolved from the rotating candidate list, retrying up to
    ``candidate_retries`` extra times. A candidate-resolved target keeps its
    entry in ``ArenaTarget.candidate`` so the attack step reuses it; a topGet
    hit keeps its entry in ``ArenaTarget.top_entry`` instead. ``quiet``
    suppresses candidate-refresh status lines (used by ``arena plan`` so stdout
    stays machine-parseable).
    """
    _require_arena_mode(mode)
    if (rank is None) == (user_id is None):
        raise ArenaError("Specify exactly one of --rank or --user-id.")
    _validate_candidate_retries(candidate_retries)

    if rank is not None:
        if isinstance(rank, bool) or rank < 1:
            raise ArenaError(f"--rank must be a positive integer (got {rank!r}).")
        top = fetch_arena_top(client, mode)
        own_place = _resolve_own_place(top.own_place, lambda: status.place)
        if rank >= own_place:
            raise ArenaError(
                f"Target rank {rank} is not above your current rank {own_place}; "
                "only players ranked above you can be attacked."
            )
        entry = _find_entry(top.entries, rank=rank)
        candidate = None
        if entry is None:
            candidate = fetch_candidate(
                client,
                place=rank,
                retries=candidate_retries,
                mode=mode,
                quiet=quiet,
            )
            entry = candidate
        if entry is None:
            raise ArenaError(
                f"Rank {rank} was not found in the top 50 or the current candidate "
                f"list after {candidate_retries + 1} attempt(s). The ranking API "
                "only returns the top 50; other players must appear in "
                "arenaFindEnemies. Retry later or raise --candidate-retries."
            )
        return ArenaTarget(
            user_id=entry.user_id,
            place=entry.place,
            name=entry.name,
            power=entry.power,
            candidate=candidate,
            top_entry=entry if candidate is None else None,
        )

    target_id = int(user_id)  # type: ignore[arg-type]
    if status.user_id is not None and target_id == status.user_id:
        raise ArenaError("Refusing to attack yourself.")

    top = fetch_arena_top(client, mode)
    own_place = _resolve_own_place(top.own_place, lambda: status.place)
    entry = _find_entry(top.entries, user_id=target_id)
    candidate = None
    if entry is None:
        candidate = fetch_candidate(
            client,
            user_id=target_id,
            retries=candidate_retries,
            mode=mode,
            quiet=quiet,
        )
        entry = candidate
    if entry is None:
        raise ArenaError(
            f"Could not resolve place for userId {target_id} after "
            f"{candidate_retries + 1} candidate attempt(s). It is not in the top 50 "
            "or the current candidate list; use --rank for a known rank."
        )
    if entry.place >= own_place:
        raise ArenaError(
            f"{_format_user_id(entry.user_id, entry.name)} is ranked "
            f"{entry.place}, which is not above your current rank {own_place}; "
            "only players ranked above you can be attacked."
        )
    return ArenaTarget(
        user_id=entry.user_id,
        place=entry.place,
        name=entry.name,
        power=entry.power,
        candidate=candidate,
        top_entry=entry if candidate is None else None,
    )


# ---------------------------------------------------------------------------
# Attack
# ---------------------------------------------------------------------------


def _format_hero_ids(heroes: Any, *, sep: str = ", ") -> str:
    return sep.join(id_label("hero", hero) for hero in heroes)


def _format_id_list(category: str, ids: list[int]) -> str:
    return "[" + ", ".join(id_label(category, item_id) for item_id in ids) + "]"


def _format_heroes_summary(summary: str) -> str:
    tokens = [token.strip() for token in summary.split(",") if token.strip()]
    if not tokens or not all(token.isdigit() for token in tokens):
        return summary
    return _format_hero_ids(tokens, sep=",")


def _format_team(team: ArenaTeam | None) -> str:
    if team is None:
        return "not available"
    parts = [f"heroes [{_format_hero_ids(team.heroes)}]"]
    if team.pet is not None:
        parts.append(f"pet {id_label('pet', team.pet)}")
    if team.banner is not None:
        parts.append(f"banner {id_label('banner', team.banner)}")
    if team.favor:
        favor = ", ".join(
            f"{id_label('hero', h)}->{id_label('pet', p)}"
            for h, p in sorted(team.favor.items())
        )
        parts.append(f"favor {favor}")
    else:
        parts.append("favor none")
    return ", ".join(parts)


def arena_max_attack_gap(rank: int) -> int:
    """Estimated maximum number of ranks above ``rank`` that Arena allows.

    Derived from the community range table (1-14: own-1, 15-49: 13, 50-99: 33,
    100+: 55). This is a guide only: the server's ``*CheckTargetRange`` result
    is authoritative and may allow a wider window for the current rank/league.
    """
    if rank <= 1:
        return 0
    if rank <= 14:
        return rank - 1
    if rank <= 49:
        return 13
    if rank <= 99:
        return 33
    return 55


def _format_user_id(user_id: int, name: str | None) -> str:
    """Human-readable player label: name first, userId as context."""
    label = (name or "").strip() or "unknown"
    return f"{label} (userId {user_id})"


def _complete_lineup(heroes_summary: str) -> list[int] | None:
    """Return the hero ids of a complete plan lineup, or ``None``.

    A sendable Arena lineup is exactly 5 distinct heroes. Both ``arena plan``
    and ``arena auto`` refuse to recommend anything else, because a partial or
    duplicated summary cannot be built into an attack team.
    """
    try:
        heroes = [int(part) for part in heroes_summary.split(",") if part.strip()]
    except (AttributeError, TypeError, ValueError):
        return None
    if len(heroes) != 5 or len(set(heroes)) != 5:
        return None
    return heroes


def _format_target(target: ArenaTarget) -> str:
    return f"rank {target.place} - {_format_user_id(target.user_id, target.name)}"


def _error_text(res: HWResponse) -> str:
    """Flatten an ``HWResponse`` error payload into searchable text."""
    parts: list[str] = []
    detail = res.detail
    if isinstance(detail, dict):
        for key in ("name", "description", "message"):
            value = detail.get(key)
            if isinstance(value, str):
                parts.append(value)
    elif isinstance(detail, str):
        parts.append(detail)
    if res.error_name:
        parts.append(str(res.error_name))
    return " ".join(parts)


def _classify_attack_error(res: HWResponse) -> str | None:
    """Return ``ErrorName.NOT_ENOUGH`` / ``ErrorName.REFILLABLE`` or None.

    The server reports cooldown/attempt exhaustion as either
    ``error_name == "Refillable"`` or ``NotEnough`` with a description like
    ``"Refillable 5"`` (cooldown) / ``"Refillable 6"`` (attack attempts).
    """
    name = res.error_name or ""
    text = _error_text(res).lower()
    match = re.search(r"refillable\D{0,12}(\d+)", text)
    refillable_id = int(match.group(1)) if match else None

    if name == ErrorName.REFILLABLE.value:
        return (
            ErrorName.NOT_ENOUGH.value
            if refillable_id == ARENA_ATTACK_REFILLABLE_ID
            else ErrorName.REFILLABLE.value
        )
    if name == ErrorName.NOT_ENOUGH.value:
        if "refillable" in text and refillable_id == ARENA_COOLDOWN_REFILLABLE_ID:
            return ErrorName.REFILLABLE.value
        return ErrorName.NOT_ENOUGH.value
    return None


def _cooldown_suffix(status: ArenaStatus) -> str:
    if status.cooldown is None:
        return ""
    return f" Cooldown: {status.cooldown}s."


def _print_dry_run_verified(
    status: ArenaStatus, message: str = _DRY_RUN_VERIFIED
) -> None:
    """Report a passed dry-run preflight, warning about an active cooldown.

    A positive cooldown means the live send would be rejected, so the operator
    must not read "preflight passed" as "the attack will go out right now".
    ``message`` is the completion line; the snapshot path passes one that also
    states what the forced range check returned, because a dry-run never sends
    regardless of that result.
    """
    if status.cooldown is not None and status.cooldown > 0:
        print(
            f"{Emojis.WARNING}Cooldown: {status.cooldown}s; no arenaAttack "
            "would be sent until it expires."
        )
    print(f"{Emojis.INFO}{message}")


def _report_attack_outcome(outcome: ArenaAttackResult) -> None:
    """Print one attack outcome line.

    ``_send_arena_attack`` only returns values; this is the single reporter for
    every caller (unit ``arena attack``, snapshot attacks, and the automated
    auto / target-watch runners), so the win flag and the rank change are
    formatted in one place. An accepted attack whose response carried no win
    flag is reported as "unknown" rather than as a ``None->None`` rank change.
    """
    if not outcome.accepted:
        if outcome.warning:
            print(f"{Emojis.WARNING}{outcome.warning}")
        return
    rank = ""
    if outcome.old_place is not None and outcome.new_place is not None:
        rank = f" rank {outcome.old_place}->{outcome.new_place}"
    if outcome.win is None:
        print(f"{Emojis.WARNING}Attack result: win=unknown{rank}")
        return
    print(
        f"{Emojis.SUCCESS if outcome.win else Emojis.WARNING}"
        f"Attack result: win={outcome.win}{rank}"
    )


def run_arena_attack(
    client: HWClient,
    status: ArenaStatus,
    target: ArenaTarget,
    team: ArenaTeam,
    *,
    dry_run: bool = False,
    candidate_retries: int = DEFAULT_CANDIDATE_RETRIES,
    min_gap: int | None = None,
    excluded_user_ids: set[int] | None = None,
    excluded_loader: Callable[[], set[int]] | None = None,
    report: bool = True,
    mode: ArenaMode = ARENA_MODE,
) -> ArenaAttackResult:
    """Verify the target and attack (unless ``dry_run``).

    A live attack is only accepted for players present in the latest
    ``*FindEnemies`` response, so the candidate list is refreshed up to
    ``candidate_retries`` extra times until the target appears. Both dry-run
    and live attacks require candidate membership, keeping the dry-run
    prediction accurate. When ``resolve_target`` already captured the entry in
    ``target.candidate``, it is reused instead of re-running the retry loop.
    ``min_gap`` re-checks the rank gap against the fresh own rank immediately
    before the range check.

    ``excluded_loader`` is the own/guild exclusion gate. It is called *after*
    ``*CheckTargetRange`` and immediately before the dry-run result or the
    send, so the set is at most one request old when the decision is made: a
    guild invite accepted during the preflight still stops the attack.
    ``excluded_user_ids`` is only the fallback used when no loader is given.
    This is the same gate ``run_arena_attack_from_snapshot`` applies.

    ``report`` controls the final outcome line (result or warning). It defaults
    to True for the unit ``arena attack`` command; the automated runners pass
    False because they print the outcome themselves from the returned result.
    """
    _require_arena_mode(mode)
    candidate_retries = _validate_candidate_retries(candidate_retries)
    if min_gap is not None and min_gap < 0:
        raise ArenaError("min_gap must be >= 0")
    validate_team(team)

    # Re-read the own rank immediately before the checks: a rank change since
    # ``status`` was fetched must not let a same/lower-ranked target through
    # (``*CheckTargetRange`` is also true for below-ranked opponents).
    fresh_place = fetch_own_place(client, mode)
    if target.place >= fresh_place:
        raise ArenaError(
            f"Target {_format_target(target)} is not above your current rank "
            f"{fresh_place}; only players ranked above you can be attacked "
            "(upper-only). Re-run after checking the ranking."
        )

    candidate = target.candidate
    if candidate is None:
        candidate = fetch_candidate(
            client, user_id=target.user_id, retries=candidate_retries, mode=mode
        )
        if candidate is None:
            raise ArenaError(
                f"Target {_format_target(target)} did not appear in the candidate list "
                f"after {candidate_retries + 1} attempt(s). arenaAttack only accepts "
                "players currently returned by arenaFindEnemies (the observed window is "
                "roughly 1-13 ranks above, but higher ranks can appear); no attack was "
                "sent. Retry later or raise --candidate-retries."
            )
        # The retry loop can span many requests, so re-read the own rank before
        # the upper-only check and the range-window message.
        fresh_place = fetch_own_place(client, mode)

    # The candidate entry carries the target's current place, which may have
    # shifted since ``resolve_target``. Re-apply the upper-only rule to it.
    target = ArenaTarget(
        user_id=target.user_id,
        place=candidate.place,
        name=candidate.name or target.name,
        power=candidate.power if candidate.power is not None else target.power,
        candidate=candidate,
    )
    if target.place >= fresh_place:
        raise ArenaError(
            f"Target {_format_target(target)} is not above your current rank "
            f"{fresh_place}; only players ranked above you can be attacked "
            "(upper-only). Re-run after checking the ranking."
        )
    if min_gap is not None and fresh_place - target.place < min_gap:
        raise ArenaError(
            f"Target {_format_target(target)} is only {fresh_place - target.place} "
            f"rank(s) above your current rank {fresh_place}; --min-gap {min_gap} "
            "is not met. No attack was sent."
        )

    allowed = check_target_range(client, [target.user_id], mode)
    if allowed.get(target.user_id) is not True:
        raise ArenaError(
            f"Target {_format_target(target)} is outside the attack range reported "
            f"by {mode.check_range.value} for your rank {fresh_place}. The window "
            "is rank/league-dependent and that check result is authoritative; "
            "no attack was sent."
        )

    print(f"{Emojis.INFO}Target: {_format_target(target)}")
    print(f"{Emojis.INFO}Team:   {_format_team(team)}")
    print(f"{Emojis.SUCCESS}Range check: allowed")

    # Last gate before any send. The loader is called here, after the range
    # check, so the own/guild set is as fresh as one request: a target that
    # joined the guild during the preflight is stopped instead of attacked.
    excluded = (
        excluded_loader() if excluded_loader is not None else excluded_user_ids
    )
    if excluded and target.user_id in excluded:
        raise ArenaError(
            f"Target {_format_user_id(target.user_id, target.name)} is now an "
            "own/guild account; skipping. No attack was sent."
        )

    if dry_run:
        _print_dry_run_verified(status)
        return ArenaAttackResult(dry_run=True, accepted=False)

    outcome = _send_arena_attack(client, status, target, team, mode)
    if report:
        _report_attack_outcome(outcome)
    return outcome


def _send_arena_attack(
    client: HWClient,
    status: ArenaStatus,
    target: ArenaTarget,
    team: ArenaTeam,
    mode: ArenaMode = ARENA_MODE,
) -> ArenaAttackResult:
    """Send exactly one attack and classify the response.

    Prints nothing: the returned :class:`ArenaAttackResult` carries the warning
    or battle result and the caller displays it once (``report`` in the attack
    runners).
    """
    # The status read that preceded this call already reports the cooldown;
    # sending while it is positive would only burn an attempt on a Refillable
    # rejection, so stop and let the operator decide when to rerun.
    if status.cooldown is not None and status.cooldown > 0:
        warning = (
            "Arena attack not sent: Arena is on cooldown "
            f"({status.cooldown}s). Rerun after it expires."
        )
        return ArenaAttackResult(
            dry_run=False, accepted=False, warning=warning
        )

    args = build_attack_args(target.user_id, team)
    # Never retry an attack: a timeout after the server accepted the request
    # would double-attack and consume another attempt.
    res = client.call(
        {
            "calls": [
                {
                    "name": mode.attack,
                    "args": args,
                    "context": {"actionTs": 0},
                    "ident": "body",
                }
            ]
        },
        max_retries=0,
    )
    client.sleep()

    if not res.is_success:
        error = res.error_name or res.status.value
        if res.status == ResponseStatus.UNEXPECTED or error == "network_or_parse_error":
            raise ArenaAttackUncertain(
                "The arena attack request was sent but its outcome is unknown "
                f"({error}). Check the game client before retrying; the attack may "
                "have consumed an attempt."
            )
        error_kind = _classify_attack_error(res)
        if error_kind == ErrorName.NOT_ENOUGH.value:
            warning = "Arena attack not sent: not enough attack attempts (NotEnough)."
            return ArenaAttackResult(dry_run=False, accepted=False, warning=warning)
        if error_kind == ErrorName.REFILLABLE.value:
            warning = (
                "Arena attack not sent: Arena is on cooldown (Refillable)."
                + _cooldown_suffix(status)
            )
            return ArenaAttackResult(dry_run=False, accepted=False, warning=warning)
        raise ArenaAttackRejected(
            f"{mode.attack.value} was sent but the server rejected it ({error})."
        )

    parsed = parse_attack_result(res.detail)
    if parsed is None:
        warning = (
            "Attack was accepted but the battle result could not be parsed; "
            "check the game client before retrying (a retry may consume another attempt)."
        )
        return ArenaAttackResult(dry_run=False, accepted=True, warning=warning)

    return parsed


# ---------------------------------------------------------------------------
# Presets (account_configs.arena_team_presets)
# ---------------------------------------------------------------------------


def validate_preset_name(name: str) -> str:
    value = str(name or "").strip()
    if not _PRESET_NAME_RE.fullmatch(value):
        raise ArenaError(
            f"Invalid preset name {name!r}: use 1-40 characters "
            "([A-Za-z0-9._-], starting with a letter or digit)."
        )
    return value


def serialize_team(team: ArenaTeam) -> dict[str, Any]:
    data: dict[str, Any] = {
        "heroes": [int(h) for h in team.heroes],
        "favor": {str(h): int(p) for h, p in team.favor.items()},
    }
    if team.pet is not None:
        data["pet"] = int(team.pet)
    if team.banners and team.banners[0] > 0:
        data["banners"] = [int(team.banners[0])]
    return data


def deserialize_team(data: Any) -> ArenaTeam:
    if not isinstance(data, dict):
        raise ArenaError("Stored Arena team is not an object.")
    raw_heroes = data.get("heroes")
    if not isinstance(raw_heroes, list):
        raise ArenaError("Stored Arena team is missing heroes.")
    heroes = [int(h) for h in raw_heroes]
    pet = _safe_int(data.get("pet"), None)
    if pet == 0:
        pet = None
    raw_favor = data.get("favor")
    favor: dict[int, int] = {}
    if isinstance(raw_favor, dict):
        for hero_key, patron in raw_favor.items():
            hero_id = _safe_int(hero_key, None)
            patron_id = _safe_int(patron, None)
            if hero_id is not None and patron_id is not None:
                favor[hero_id] = patron_id
    raw_banners = data.get("banners")
    banners: list[int] = []
    if isinstance(raw_banners, list):
        banners = [int(b) for b in raw_banners if _normalize_banner(b) is not None]
    elif raw_banners is not None:
        banner = _normalize_banner(raw_banners)
        if banner is not None:
            banners = [banner]

    team = ArenaTeam(heroes=heroes, pet=pet, favor=favor, banners=banners)
    validate_team(team)
    return team


def load_arena_presets(account: str, mode: ArenaMode = ARENA_MODE) -> dict[str, ArenaTeam]:
    from hw_genie.core.session_manager import SessionManager

    data = SessionManager.load(account) or {}
    root = data.get(ARENA_TEAM_PRESETS_KEY)
    if not isinstance(root, dict):
        return {}
    section = root.get(mode.key)
    if not isinstance(section, dict):
        return {}

    presets: dict[str, ArenaTeam] = {}
    for name, raw in section.items():
        try:
            safe_name = validate_preset_name(name)
            presets[safe_name] = deserialize_team(raw)
        except (ArenaError, TypeError, ValueError):
            continue
    return presets


def save_arena_preset(
    account: str, name: str, team: ArenaTeam, mode: ArenaMode = ARENA_MODE
) -> ArenaTeam:
    from hw_genie.core.session_manager import SessionManager

    safe_name = validate_preset_name(name)
    validate_team(team)

    def _merge(existing: Any) -> dict[str, Any]:
        root = existing if isinstance(existing, dict) else {}
        section = root.get(mode.key)
        if not isinstance(section, dict):
            section = {}
        section[safe_name] = serialize_team(team)
        root[mode.key] = section
        return root

    SessionManager.repo.update_config_merged(account, ARENA_TEAM_PRESETS_KEY, _merge)
    return team


def remove_arena_preset(account: str, name: str, mode: ArenaMode = ARENA_MODE) -> None:
    from hw_genie.core.session_manager import SessionManager

    safe_name = validate_preset_name(name)

    def _merge(existing: Any) -> dict[str, Any]:
        root = existing if isinstance(existing, dict) else {}
        section = root.get(mode.key)
        if not isinstance(section, dict) or safe_name not in section:
            raise ArenaError(f"Arena team preset '{safe_name}' not found.")
        del section[safe_name]
        root[mode.key] = section
        return root

    SessionManager.repo.update_config_merged(account, ARENA_TEAM_PRESETS_KEY, _merge)


def load_arena_defaults(account: str, mode: ArenaMode = ARENA_MODE) -> dict[str, Any]:
    """Read ``account_configs.arena_defaults`` (``{"team": name}``)."""
    from hw_genie.core.session_manager import SessionManager

    _require_arena_mode(mode)
    data = SessionManager.load(account) or {}
    raw = data.get(ARENA_DEFAULTS_KEY)
    return dict(raw) if isinstance(raw, dict) else {}


def get_default_team_name(account: str, mode: ArenaMode = ARENA_MODE) -> str | None:
    """Return the stored default preset name, or ``None`` when unset/invalid."""
    raw = load_arena_defaults(account, mode).get("team")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return validate_preset_name(raw)
    except ArenaError:
        return None


def set_default_team_name(
    account: str, name: str, mode: ArenaMode = ARENA_MODE
) -> str:
    """Store ``name`` as the default preset used when ``--team`` is omitted."""
    from hw_genie.core.session_manager import SessionManager

    _require_arena_mode(mode)
    safe_name = validate_preset_name(name)

    def _merge(existing: Any) -> dict[str, Any]:
        current = dict(existing) if isinstance(existing, dict) else {}
        current["team"] = safe_name
        return current

    SessionManager.repo.update_config_merged(account, ARENA_DEFAULTS_KEY, _merge)
    return safe_name


def clear_default_team_name(
    account: str, name: str | None = None, mode: ArenaMode = ARENA_MODE
) -> None:
    """Clear the default preset; with ``name`` only when it is the current default."""
    from hw_genie.core.session_manager import SessionManager

    _require_arena_mode(mode)
    safe_name = validate_preset_name(name) if name is not None else None

    def _merge(existing: Any) -> dict[str, Any]:
        current = dict(existing) if isinstance(existing, dict) else {}
        if safe_name is not None and current.get("team") != safe_name:
            return current
        current.pop("team", None)
        return current

    SessionManager.repo.update_config_merged(account, ARENA_DEFAULTS_KEY, _merge)


def resolve_team_name(
    account: str, team_name: str | None, mode: ArenaMode = ARENA_MODE
) -> str:
    """Resolve the preset used by ``--team``-omitted commands.

    Order: explicit ``team_name`` > ``arena_defaults.team`` > the only preset.
    Raises ``ArenaError`` when no preset exists or several exist and the default
    is unset.
    """
    _require_arena_mode(mode)
    if team_name is not None:
        return team_name

    presets = load_arena_presets(account, mode)
    default = get_default_team_name(account, mode)
    if default is not None:
        if default in presets:
            return default
        raise ArenaError(
            f"The default Arena team preset {default!r} no longer exists for "
            f"{account!r}. Set another default with "
            f"`hw-genie arena team set <name> --default` or pass --team."
        )
    names = sorted(presets)
    if len(names) == 1:
        return names[0]
    if not names:
        raise ArenaError(
            f"No Arena team presets for {account!r}. Create one with "
            f"`hw-genie arena team set <name> --from-saved`."
        )
    listed = ", ".join(names)
    raise ArenaError(
        f"Several Arena team presets exist for {account!r} ({listed}) and no "
        "default is set. Pass --team <name> or set one with "
        "`hw-genie arena team set <name> --default`."
    )


# ---------------------------------------------------------------------------
# Snapshots (account_configs.arena_snapshot)
# ---------------------------------------------------------------------------


def serialize_snapshot(snapshot: ArenaSnapshot) -> dict[str, Any]:
    return {
        "saved_at": snapshot.saved_at,
        "own_place": int(snapshot.own_place),
        "candidates": [
            {
                "user_id": int(entry.user_id),
                "place": int(entry.place),
                "name": entry.name,
                "power": entry.power,
                "heroes": [int(hero) for hero in entry.heroes],
                "pet": entry.pet,
                "banner": entry.banner,
            }
            for entry in snapshot.candidates
        ],
    }


def deserialize_snapshot(data: Any) -> ArenaSnapshot | None:
    if not isinstance(data, dict):
        return None
    own_place = _safe_int(data.get("own_place"), None)
    if own_place is None or own_place <= 0:
        return None
    raw_candidates = data.get("candidates")
    candidates: list[ArenaTopEntry] = []
    if isinstance(raw_candidates, list):
        for item in raw_candidates:
            if not isinstance(item, dict):
                continue
            user_id = _safe_int(item.get("user_id"), None)
            place = _safe_int(item.get("place"), None)
            if user_id is None or user_id <= 0 or place is None or place <= 0:
                continue
            name = item.get("name")
            heroes = _normalize_hero_ids(item.get("heroes"))
            pet = _normalize_pet_id(item.get("pet"))
            candidates.append(
                ArenaTopEntry(
                    place=place,
                    user_id=user_id,
                    name=name if isinstance(name, str) else None,
                    power=_safe_int(item.get("power"), None),
                    heroes=heroes,
                    pet=pet,
                    banner=_normalize_banner(item.get("banner")),
                )
            )
    saved_at = data.get("saved_at")
    return ArenaSnapshot(
        own_place=own_place,
        candidates=candidates,
        saved_at=saved_at if isinstance(saved_at, str) else "",
    )


def save_arena_snapshot(
    account: str, snapshot: ArenaSnapshot, mode: ArenaMode = ARENA_MODE
) -> ArenaSnapshot:
    from hw_genie.core.session_manager import SessionManager

    _require_arena_mode(mode)

    def _merge(existing: Any) -> dict[str, Any]:
        root = existing if isinstance(existing, dict) else {}
        root[mode.key] = serialize_snapshot(snapshot)
        return root

    SessionManager.repo.update_config_merged(account, ARENA_SNAPSHOT_KEY, _merge)
    return snapshot


def load_arena_snapshot(
    account: str, mode: ArenaMode = ARENA_MODE
) -> ArenaSnapshot | None:
    from hw_genie.core.session_manager import SessionManager

    _require_arena_mode(mode)
    data = SessionManager.load(account) or {}
    root = data.get(ARENA_SNAPSHOT_KEY)
    section = root.get(mode.key) if isinstance(root, dict) else None
    return deserialize_snapshot(section)


def capture_arena_snapshot(
    client: HWClient, mode: ArenaMode = ARENA_MODE
) -> ArenaSnapshot:
    _require_arena_mode(mode)
    own_place = fetch_own_place(client, mode)
    candidates = fetch_arena_candidates(client, mode)
    return ArenaSnapshot(
        own_place=own_place,
        candidates=candidates,
        saved_at=datetime.now().astimezone().isoformat(timespec="seconds"),
    )


def resolve_snapshot_target(
    snapshot: ArenaSnapshot,
    *,
    rank: int | None = None,
    user_id: int | None = None,
) -> ArenaTarget:
    if (rank is None) == (user_id is None):
        raise ArenaError("Specify exactly one of --rank or --user-id.")
    entry = _find_entry(snapshot.candidates, rank=rank, user_id=user_id)
    if entry is None:
        label = f"rank {rank}" if rank is not None else f"userId {user_id}"
        raise ArenaError(
            f"{label} is not in the saved Arena snapshot. "
            "Run `hw-genie arena find-enemies` to take a new snapshot."
        )
    return ArenaTarget(
        user_id=entry.user_id,
        place=entry.place,
        name=entry.name,
        power=entry.power,
    )


def _snapshot_age(saved_at: str) -> str:
    try:
        saved = datetime.fromisoformat(saved_at)
    except (TypeError, ValueError):
        return "unknown"
    now = datetime.now(saved.tzinfo) if saved.tzinfo else datetime.now()
    seconds = max(0, int((now - saved).total_seconds()))
    if seconds < 120:
        return f"{seconds}s ago"
    minutes = seconds // 60
    if minutes < 120:
        return f"{minutes}m ago"
    return f"{minutes // 60}h ago"


def run_arena_find_enemies(
    client: HWClient,
    account: str,
    *,
    raw: bool = False,
    mode: ArenaMode = ARENA_MODE,
) -> ArenaSnapshot:
    snapshot = capture_arena_snapshot(client, mode)
    save_arena_snapshot(account, snapshot, mode)
    if raw:
        print(
            json.dumps(
                {mode.key: serialize_snapshot(snapshot)},
                indent=2,
                ensure_ascii=False,
            )
        )
        return snapshot

    print(f"{Emojis.SUCCESS}Saved {mode.key} snapshot at {snapshot.saved_at}")
    print(f"  {Emojis.INFO}Own rank: {snapshot.own_place}")
    if not snapshot.candidates:
        print(f"  {Emojis.INFO}No candidates returned by {mode.find_enemies.value}.")
    for entry in snapshot.candidates:
        print(
            f"  {Emojis.INFO}rank {entry.place} - "
            f"{_format_user_id(entry.user_id, entry.name)}, "
            f"delta {entry.place - snapshot.own_place:+d}"
        )
    return snapshot


def run_arena_snapshot(
    client: HWClient, account: str, mode: ArenaMode = ARENA_MODE
) -> ArenaSnapshot:
    snapshot = load_arena_snapshot(account, mode)
    if snapshot is None:
        raise ArenaError(
            "No saved Arena snapshot. Run `hw-genie arena find-enemies` first."
        )

    top = fetch_arena_top(client, mode)
    current_own = _resolve_own_place(
        top.own_place, lambda: fetch_own_place(client, mode)
    )
    current_by_uid = {entry.user_id: entry for entry in top.entries}
    ids = [entry.user_id for entry in snapshot.candidates]
    checks = check_target_range(client, ids, mode) if ids else {}

    print(f"\n{Emojis.STEP}--- Arena snapshot ({account}) ---")
    print(
        f"  {Emojis.INFO}Saved at: {snapshot.saved_at or 'unknown'} "
        f"({_snapshot_age(snapshot.saved_at)})"
    )
    print(f"  {Emojis.INFO}Own rank: {snapshot.own_place} -> {current_own}")
    if not snapshot.candidates:
        print(f"  {Emojis.INFO}No candidates in the snapshot.")
        return snapshot

    max_gap = arena_max_attack_gap(current_own)
    header = (
        f"{'Name':<16} {'UserID':>12} "
        f"{'Snapshot':>8} {'Current':>7} {'Delta':>6} {'OOB':>4} {'Range':>5}"
    )
    print(header)
    print("-" * len(header))
    for entry in snapshot.candidates:
        current = current_by_uid.get(entry.user_id)
        current_place = current.place if current is not None else None
        delta = current_place - current_own if current_place is not None else None
        oob = "-" if delta is None else ("yes" if -delta > max_gap else "no")
        range_value = checks.get(entry.user_id)
        range_text = "?" if range_value is None else ("true" if range_value else "false")
        print(
            f"{(entry.name or '?')[:16]:<16} {entry.user_id:>12} "
            f"{entry.place:>8} {_human_int(current_place):>7} "
            f"{_human_int(delta):>6} {oob:>4} {range_text:>5}"
        )
    print(
        f"{Emojis.INFO}topGet covers the top 50 only; the snapshot itself is not refreshed."
    )
    return snapshot


def run_arena_attack_from_snapshot(
    client: HWClient,
    status: ArenaStatus,
    target: ArenaTarget,
    team: ArenaTeam,
    *,
    dry_run: bool = False,
    force: bool = False,
    min_gap: int | None = None,
    required_heroes: frozenset[int] | None = None,
    excluded_user_ids: set[int] | None = None,
    excluded_loader: Callable[[], set[int]] | None = None,
    require_out_of_band: bool = False,
    report: bool = True,
    mode: ArenaMode = ARENA_MODE,
) -> ArenaAttackResult:
    """Attack a saved-snapshot target without calling ``*FindEnemies``.

    Experimental path for verifying whether the server still accepts a
    snapshot candidate after ranks have drifted. The target must be in the
    current top 50 so its current rank can be verified; the upper-only rule is
    always enforced from that fresh rank, and a false ``*CheckTargetRange``
    stops unless ``force`` is set. ``required_heroes`` and ``min_gap`` are
    re-checked against the fresh topGet entry before sending.
    ``require_out_of_band`` rejects targets that are still within the current
    max attack width; the snapshot watcher pairs it with ``force=True``.

    ``excluded_loader`` is the own/guild exclusion gate, called after
    ``*CheckTargetRange`` and immediately before the dry-run result or the
    send; ``excluded_user_ids`` is only the fallback for callers without a
    loader.

    ``report`` controls the final outcome line, like :func:`run_arena_attack`;
    the snapshot watcher passes False because it prints the outcome itself.
    """
    _require_arena_mode(mode)
    validate_team(team)
    if min_gap is not None and min_gap < 0:
        raise ArenaError("min_gap must be >= 0")

    if status.user_id is not None and target.user_id == status.user_id:
        raise ArenaError("Refusing to attack yourself.")

    # The snapshot place is stale, so it is never used for the upper-only
    # check: ``topGet`` (current rank) is authoritative. Fall back to
    # ``arenaGetAll`` only when ``topGet`` omits the own rank or reports 0.
    top = fetch_arena_top(client, mode)
    fresh_place = _resolve_own_place(
        top.own_place, lambda: fetch_own_place(client, mode)
    )
    current = _find_entry(top.entries, user_id=target.user_id)
    if current is None:
        raise ArenaError(
            f"Target {_format_target(target)} is not in the current top 50; "
            "its current rank cannot be verified, so the upper-only rule cannot "
            "be enforced. No attack was sent."
        )
    target = ArenaTarget(
        user_id=target.user_id,
        place=current.place,
        name=current.name or target.name,
        power=current.power if current.power is not None else target.power,
    )
    if target.place >= fresh_place:
        raise ArenaError(
            f"Target {_format_target(target)} is not above your current rank "
            f"{fresh_place}; only players ranked above you can be attacked "
            "(upper-only). Re-run after checking the ranking."
        )
    if min_gap is not None and fresh_place - target.place < min_gap:
        raise ArenaError(
            f"Target {_format_target(target)} is only {fresh_place - target.place} "
            f"rank(s) above your current rank {fresh_place}; --min-gap {min_gap} "
            "is not met. No attack was sent."
        )
    if require_out_of_band:
        max_gap = arena_max_attack_gap(fresh_place)
        if fresh_place - target.place <= max_gap:
            raise ArenaError(
                f"Target {_format_target(target)} is {fresh_place - target.place} "
                f"rank(s) above you, within the current max {max_gap}; not "
                "out-of-band. No attack was sent."
            )
    if required_heroes is not None:
        if len(current.heroes) != 5 or frozenset(current.heroes) != required_heroes:
            raise ArenaError(
                f"Target {_format_target(target)} no longer has the required "
                "defense lineup; no attack was sent."
            )

    allowed = check_target_range(client, [target.user_id], mode)
    range_ok = allowed.get(target.user_id) is True
    if range_ok:
        # A true check is not "forced": it is the same result a live attack
        # would get, so the label stays plain even with ``force`` set.
        range_line = f"{Emojis.INFO}Range check: allowed"
    elif force:
        # ``force`` only matters here: the check said no, and the snapshot
        # watcher ignores it. Say so explicitly instead of implying success,
        # but never claim a send on a dry-run: nothing is sent there.
        consequence = (
            "would be sent on a live run" if dry_run else "sending anyway"
        )
        range_line = (
            f"{Emojis.WARNING}Range check: not allowed "
            f"(forced: snapshot mode; {consequence})"
        )
    else:
        range_line = f"{Emojis.INFO}Range check: not allowed"
    print(f"{Emojis.INFO}Target: {_format_target(target)}")
    print(f"{Emojis.INFO}Team:   {_format_team(team)}")
    print(range_line)

    if not range_ok and not force:
        raise ArenaError(
            "CheckTargetRange returned false (or no result). The snapshot attack "
            "stopped without consuming an attempt; use --force to send it anyway "
            "(upper-only is still enforced)."
        )

    # Last gate before any send (same rule as ``run_arena_attack``): the
    # loader is read after the range check, so a target that joined the
    # own/guild set during the preflight is stopped here.
    excluded = (
        excluded_loader() if excluded_loader is not None else excluded_user_ids
    )
    if excluded and target.user_id in excluded:
        raise ArenaError(
            f"Target {_format_user_id(target.user_id, target.name)} is now an "
            "own/guild account; skipping. No attack was sent."
        )

    if dry_run:
        if force:
            # ``force`` is why a false range check is ignored, but the missing
            # send here is the dry-run: reflect what the check returned instead
            # of implying that force itself suppressed the attack.
            if range_ok:
                message = (
                    "Dry-run: snapshot preflight passed; the range check "
                    "returned true and is not enforced in snapshot mode "
                    "(force). No arenaAttack was sent (dry-run)."
                )
            else:
                message = (
                    "Dry-run: snapshot preflight passed; the range check "
                    "returned false (or no result) but is ignored in snapshot "
                    "mode (force), so a live run would send it. No arenaAttack "
                    "was sent (dry-run)."
                )
            _print_dry_run_verified(status, message)
        else:
            _print_dry_run_verified(status)
        return ArenaAttackResult(dry_run=True, accepted=False)

    outcome = _send_arena_attack(client, status, target, team, mode)
    if report:
        _report_attack_outcome(outcome)
    return outcome


# ---------------------------------------------------------------------------
# CLI-facing runners
# ---------------------------------------------------------------------------


def run_arena_status(
    client: HWClient, account_alias: str | None = None, mode: ArenaMode = ARENA_MODE
) -> ArenaStatus:
    prefix = f"[{account_alias}] " if account_alias else ""
    status = fetch_arena_status(client, mode)

    print(f"\n{Emojis.STEP}{prefix}--- Arena status ---")
    print(f"  {Emojis.INFO}Rank: {status.place} (Grand Arena: {status.grand_place})")
    if status.attempts is not None:
        print(f"  {Emojis.INFO}Attack attempts: {status.attempts} / {ARENA_MAX_ATTEMPTS}")
    else:
        print(f"  {Emojis.WARNING}Attack attempts: unavailable")
    if status.cooldown is not None:
        cooldown = f"{status.cooldown}s" if status.cooldown else "none"
        print(f"  {Emojis.INFO}Cooldown: {cooldown}")
    print(f"  {Emojis.INFO}Defense team: {_format_team(status.defense_team)}")
    print(f"  {Emojis.INFO}Saved attack team: {_format_team(status.saved_team)}")
    print(
        f"  {Emojis.INFO}Attack window: rank/league-dependent; "
        "use `hw-genie arena attack --dry-run` to check a target"
    )
    return status


def run_arena_top(
    client: HWClient,
    *,
    limit: int | None = None,
    raw: bool = False,
    mode: ArenaMode = ARENA_MODE,
) -> ArenaTop:
    top = fetch_arena_top(client, mode)
    if raw:
        print(json.dumps(top.raw or {}, indent=2, ensure_ascii=False))
        return top
    if not top.entries:
        print(f"{Emojis.INFO}No ranking entries returned by topGet.")
        return top

    entries = top.entries
    if limit is not None:
        entries = entries[: max(1, int(limit))]

    header = f"{'Place':>5}  {'Name':<20} {'UserID':>12} {'Power':>10}  Heroes"
    print("\n" + header)
    print("-" * len(header))
    for entry in entries:
        name = (entry.name or "?")[:20]
        heroes = _format_hero_ids(entry.heroes, sep=",")
        if entry.pet is not None:
            pet_text = id_label("pet", entry.pet)
            heroes = f"{heroes} + pet {pet_text}" if heroes else f"pet {pet_text}"
        print(
            f"{entry.place:>5}  {name:<20} {entry.user_id:>12} "
            f"{_human_int(entry.power):>10}  {heroes}"
        )
    shown = len(entries)
    total = len(top.entries)
    suffix = f" (showing {shown}/{total})" if shown != total else ""
    try:
        own_place = _resolve_own_place(top.own_place, lambda: None)
    except ArenaError:
        # Display-only path: an unknown rank is reported as "-" rather than
        # aborting the ranking view (no attack decision is derived here).
        own_place = None
    print(
        f"{Emojis.INFO}Your rank: {_human_int(own_place)}; "
        f"topGet returns at most 50 entries{suffix}"
    )
    return top


def run_arena_plan(
    client: HWClient,
    *,
    rank: int | None = None,
    user_id: int | None = None,
    min_samples: int = 3,
    min_win_rate: float = 1.0,
    limit: int = 10,
    candidate_retries: int | None = None,
    game_version: str | None = None,
    as_json: bool = False,
    mode: ArenaMode = ARENA_MODE,
) -> list[PlanCandidate]:
    """Recommend attacker lineups against the target's current defense.

    Read-only: this never calls ``*Attack``. Recommendations come from the
    battle corpus (``hw-genie battle import``), aggregated across all accounts;
    the output labels the attacker side as corpus-wide so it is clear that the
    lineup may not be owned by the current account. Same-defender history is
    preferred when it has enough samples; otherwise same-lineup history from
    other defenders/accounts is used.
    ``game_version`` (None = all versions) restricts the corpus to one version.
    """
    _require_arena_mode(mode)
    if not 0.0 <= min_win_rate <= 1.0:
        raise ArenaError("--min-win-rate must be between 0.0 and 1.0.")
    retries = (
        DEFAULT_CANDIDATE_RETRIES
        if candidate_retries is None
        else _validate_candidate_retries(candidate_retries)
    )

    status = fetch_arena_status(client, mode)
    target = resolve_target(
        client,
        status,
        rank=rank,
        user_id=user_id,
        candidate_retries=retries,
        mode=mode,
        quiet=True,
    )
    # ``resolve_target`` keeps the topGet hit in ``top_entry`` and a rotating
    # *FindEnemies hit in ``candidate``. Planning needs a complete 5-hero
    # lineup, and a topGet entry can lack one, so fall back to the candidate
    # list (quietly, to keep `--json` output machine-parseable).
    entry = target.top_entry or target.candidate
    if entry is None or len(entry.heroes) != 5:
        entry = fetch_candidate(
            client, user_id=target.user_id, retries=retries, mode=mode, quiet=True
        )
    if entry is None or len(entry.heroes) != 5:
        raise ArenaError(
            "Could not read the target's current 5-hero lineup from "
            f"{mode.find_enemies.value} or topGet; cannot plan."
        )

    defender_key = lineup_key_from_ids(entry.heroes, entry.pet, entry.banner)
    plans = query_plans(
        defender_lineup_key=defender_key,
        defender_id=str(target.user_id),
        battle_type=mode.key,
        game_version=game_version,
        min_samples=min_samples,
        min_win_rate=min_win_rate,
        limit=limit,
    )

    if as_json:
        print(
            json.dumps(
                {
                    "target": {
                        "user_id": target.user_id,
                        "place": entry.place,
                        "name": target.name,
                        "heroes": entry.heroes,
                        "pet": entry.pet,
                        "banner": entry.banner,
                    },
                    "min_samples": min_samples,
                    "min_win_rate": min_win_rate,
                    "attacker_scope": "all_accounts",
                    "plans": [
                        {
                            "heroes": plan.heroes_summary,
                            "pet": plan.pet_id,
                            "banner": plan.banner_id,
                            # Attacker id observed on the grouped corpus rows
                            # (None when the corpus has none for this lineup).
                            "attacker_player_id": plan.attacker_player_id,
                            "favor": {
                                str(hero_id): int(patron_id)
                                for hero_id, patron_id in plan.favor.items()
                            },
                            "battles": plan.battles,
                            "wins": plan.wins,
                            "win_rate": round(plan.win_rate, 4),
                            "wilson_low": round(plan.wilson_low, 4),
                            "tier": plan.tier,
                            # Gate flag only (unchanged meaning); ``sendable``
                            # is the separate 5-distinct-hero check.
                            "recommended": plan.recommended,
                            "sendable": _complete_lineup(plan.heroes_summary)
                            is not None,
                            "last_seen": plan.last_seen.isoformat()
                            if plan.last_seen
                            else None,
                        }
                        for plan in plans
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return plans

    print(
        f"{Emojis.INFO}Target: rank {entry.place} - "
        f"{_format_user_id(target.user_id, target.name)}"
    )
    pet_text = id_label("pet", entry.pet) if entry.pet is not None else "-"
    banner_text = id_label("banner", entry.banner) if entry.banner is not None else "-"
    print(
        f"{Emojis.INFO}Defender lineup: {_format_hero_ids(entry.heroes, sep=',')} "
        f"pet {pet_text} banner {banner_text}"
    )
    if entry.pet is None or entry.banner is None:
        missing_parts = [
            name
            for name, value in (("pet", entry.pet), ("banner", entry.banner))
            if value is None
        ]
        print(
            f"{Emojis.WARNING}The live candidate did not return a defense "
            f"{' / '.join(missing_parts)}; the corpus stores defender pets and "
            "banners, so exact lineup matching may miss."
        )
    print(f"{Emojis.INFO}Gate: n >= {min_samples} and win rate >= {min_win_rate:.0%}")
    print(
        f"{Emojis.INFO}Attacker history: every account in the battle corpus "
        "(`arena auto` uses only this account's attacks)."
    )

    if not plans:
        print(
            f"{Emojis.WARNING}No matching battles in the corpus for this defender lineup."
        )
        print(
            "  Import more logs with `hw-genie battle import -a <account>`, "
            "or simulate a matchup with `hw-genie battle simulate`."
        )
        return plans

    table_rows = []
    for index, plan in enumerate(plans, 1):
        sendable = _complete_lineup(plan.heroes_summary) is not None
        mark = "REC" if plan.recommended and sendable else "   "
        last_seen = plan.last_seen.strftime("%Y-%m-%d") if plan.last_seen else "-"
        pet = id_label("pet", plan.pet_id) if plan.pet_id is not None else "-"
        banner = id_label("banner", plan.banner_id) if plan.banner_id is not None else "-"
        heroes = _format_heroes_summary(plan.heroes_summary)
        table_rows.append((mark, index, heroes, pet, banner, plan, last_seen))

    hero_width = max(
        [display_width("heroes"), *(display_width(row[2]) for row in table_rows)]
    )
    pet_width = max(
        [display_width("pet"), *(display_width(row[3]) for row in table_rows)]
    )
    banner_width = max(
        [display_width("bnr"), *(display_width(row[4]) for row in table_rows)]
    )
    tier_width = max(
        [display_width("tier"), *(display_width(str(row[5].tier)) for row in table_rows)]
    )
    header = (
        f"    {'#':>2}  {pad('heroes', hero_width)} {pad('pet', pet_width)} "
        f"{pad('bnr', banner_width)} {'n':>3} {'w':>3} {'rate':>5} {'wilson':>6}  "
        f"{pad('tier', tier_width)} last seen"
    )
    print(header)
    for mark, index, heroes, pet, banner, plan, last_seen in table_rows:
        print(
            f"{mark} {index:>2}  {pad(heroes, hero_width)} {pad(pet, pet_width)} "
            f"{pad(banner, banner_width)} {plan.battles:>3} {plan.wins:>3} "
            f"{plan.win_rate * 100:>4.0f}% {plan.wilson_low * 100:>5.0f}%  "
            f"{pad(str(plan.tier), tier_width)} {last_seen}"
        )

    # Only a complete 5-distinct-hero lineup is recommendable: `arena auto`
    # applies the same rule, so a partial plan here would print a command that
    # automation refuses to build.
    candidate_plans = [
        plan
        for plan in plans
        if plan.recommended and _complete_lineup(plan.heroes_summary) is not None
    ]
    best = candidate_plans[0] if candidate_plans else None
    if best is None:
        if any(plan.recommended for plan in plans):
            print(
                f"{Emojis.WARNING}No recommended plan has a complete 5-hero "
                "lineup; no attack is suggested. Collect more logs or pass the "
                "lineup explicitly."
            )
        else:
            print(
                f"{Emojis.WARNING}No plan meets the gate. Lower --min-win-rate / "
                "--min-samples, or collect more logs."
            )
        return plans

    best_heroes = _complete_lineup(best.heroes_summary) or []
    heroes = " ".join(str(hero_id) for hero_id in best_heroes)
    parts = [
        f"uv run hw-genie arena attack -a <account> --user-id {target.user_id}",
        f"--heroes {heroes}",
    ]
    if best.pet_id is not None:
        parts.append(f"--pet {best.pet_id}")
    if best.banner_id is not None:
        parts.append(f"--banner {best.banner_id}")
    for hero_id, patron_id in sorted(best.favor.items()):
        parts.append(f"--favor {hero_id}={patron_id}")
    print(f"{Emojis.SUCCESS}Recommended: {' '.join(parts)}")
    return plans


def fetch_clan_member_ids(client: HWClient) -> set[int]:
    """Return our clan's player IDs; empty only for explicit no-clan errors.

    An empty set is returned only when ``clanGetInfo`` reports ``NotFound`` or
    ``NotAvailable`` (the API's explicit "no clan" errors). A successful
    response whose ``clan`` is null/empty is treated as an unverified payload
    and raises ``ArenaError``.

    ``clanGetInfo`` is the authoritative source (``clan.members`` is keyed by
    player id). Only the API's explicit "no clan" errors are treated as an
    empty set. The exact payload returned for a clanless account has not been
    verified, so any other shape (``clan`` null/empty, missing ``members``, a
    malformed entry) stops the caller with ``ArenaError`` instead of silently
    fail-open: an unmatched shape could be a real guild and let automated
    attacks hit a guild member.
    """
    res = client.clan_get_info()
    client.sleep()
    if not res.is_success:
        if res.error_name in ("NotFound", ErrorName.NOT_AVAILABLE.value):
            return set()
        raise ArenaError(
            "Could not read clan members from clanGetInfo "
            f"({res.error_name or res.status.value}); aborting automated attacks."
        )
    detail = res.detail
    response = detail.get("response", detail) if isinstance(detail, dict) else None
    if not isinstance(response, dict) or "clan" not in response:
        raise ArenaError(
            "clanGetInfo response missing 'clan'; aborting automated attacks."
        )
    clan = response.get("clan")
    if clan is None or clan == {}:
        # A clanless payload was never confirmed; treat it as unknown rather
        # than as "no guild members", which would silently allow guild attacks.
        raise ArenaError(
            "clanGetInfo returned an empty 'clan' rather than a known no-clan "
            "error; the guild exclusion set cannot be verified. Aborting "
            "automated attacks."
        )
    if not isinstance(clan, dict):
        raise ArenaError(
            "clanGetInfo response has a malformed 'clan' field; aborting automated attacks."
        )
    if clan.get("members") is None or "members" not in clan:
        raise ArenaError(
            "clanGetInfo response has no 'clan.members'; aborting automated attacks."
        )
    members = clan["members"]
    if not isinstance(members, dict):
        raise ArenaError(
            "clanGetInfo response has malformed 'clan.members'; aborting automated attacks."
        )
    if not members:
        # A clan-shaped dict (id/title/etc.) must list its members; an empty
        # list is malformed, not a solo player.
        raise ArenaError(
            "clanGetInfo returned a clan without members; aborting automated attacks."
        )
    ids: set[int] = set()
    for key, value in members.items():
        user_id = _safe_int(key, None)
        if user_id is None or user_id <= 0:
            user_id = (
                _safe_int(value.get("id"), None) if isinstance(value, dict) else None
            )
        if user_id is None or user_id <= 0:
            # Never drop an entry: an unparsed entry could be a guild member.
            raise ArenaError(
                "clanGetInfo returned a member entry without a valid player id; "
                "aborting automated attacks."
            )
        ids.add(user_id)
    if not ids:
        raise ArenaError(
            "clanGetInfo returned members but no valid player id could be parsed; "
            "aborting automated attacks."
        )
    return ids


def fetch_registered_account_ids() -> set[int]:
    """Return the player ids of every account registered in this tool.

    Used to keep automation from attacking the user's own accounts. A DB read
    failure aborts the caller rather than silently allowing self-attacks.
    """
    from hw_genie.core.database import Account, get_session_local

    try:
        with get_session_local()() as db:
            rows = db.query(Account).all()
    except Exception as exc:
        raise ArenaError(
            f"Could not read registered accounts ({exc}); refusing to attack."
        ) from exc
    ids: set[int] = set()
    for row in rows:
        player_id = _safe_int(getattr(row, "player_id", None), None)
        if player_id is not None and player_id > 0:
            ids.add(player_id)
        else:
            # Never drop a row silently: an unparsed player id could be one of
            # the user's own accounts and would then be attackable. Duck-typed
            # rows (tests, lightweight repository rows) need not implement the
            # full ``Account`` attribute set, hence ``getattr``.
            print(
                f"{Emojis.WARNING}Registered account "
                f"{getattr(row, 'alias', None) or getattr(row, 'player_name', None) or getattr(row, 'player_id', '?')!r} "
                f"has no usable player id ({getattr(row, 'player_id', None)!r}); "
                "its account is not in the exclusion set."
            )
    return ids


def _read_excluded_user_ids(
    client: HWClient, own_user_id: int | None = None
) -> set[int]:
    """Return the own/guild exclusion set for one decision point.

    ``clanGetInfo`` and the registered-account table are the only two sources,
    so a caller that needs a fresh set spends exactly two reads. Callers take
    one set when choosing candidates; :func:`_excluded_loader_for` wraps the
    second read and hands it to the attack runners, which call it after
    ``*CheckTargetRange`` so the gate is as close to the send as possible.
    """
    excluded = fetch_registered_account_ids()
    excluded |= fetch_clan_member_ids(client)
    if own_user_id is not None:
        excluded.add(own_user_id)
    return excluded


def _excluded_loader_for(
    client: HWClient, own_user_id: int | None
) -> Callable[[], set[int]]:
    """Build the last-gate exclusion loader passed to the attack runners.

    The returned callable re-reads registered accounts and clan members, so the
    gate sees the state a few hundred milliseconds before the send rather than
    the state read when the candidate was chosen.
    """
    return lambda: _read_excluded_user_ids(client, own_user_id)


def select_auto_targets(
    candidates: list[ArenaTopEntry],
    own_place: int,
    blocked_user_ids: set[int],
    *,
    exclude_user_ids: set[int] | None = None,
) -> list[ArenaTopEntry]:
    """Eligible targets, highest rank first.

    Only players ranked above us, with a complete 5-hero lineup, and not in
    ``blocked_user_ids`` (own account, other registered accounts, guild
    members) or ``exclude_user_ids`` (already attempted in this run). The
    first entry is the highest-ranked target currently offered by
    ``arenaFindEnemies``.
    """
    excluded = set(blocked_user_ids) | set(exclude_user_ids or ())
    eligible = [
        entry
        for entry in candidates
        if entry.user_id > 0
        and entry.place > 0
        and entry.place < own_place
        and entry.user_id not in excluded
        and len(entry.heroes) == 5
    ]
    eligible.sort(key=lambda entry: entry.place)
    return eligible


def run_arena_auto(
    client: HWClient,
    *,
    execute: bool = False,
    max_attacks: int = 1,
    min_samples: int = 3,
    min_win_rate: float = 1.0,
    game_version: str | None = None,
    candidate_retries: int | None = None,
    stop_on_loss: bool = True,
    allow_same_lineup: bool = False,
    mode: ArenaMode = ARENA_MODE,
) -> list[dict[str, Any]]:
    """Attack the highest non-guild candidate whose log plan passes the gate.

    Read-only unless ``execute`` is true. Each loop re-reads status and the
    candidate list, picks the highest-ranked eligible player, finds a
    gate-passing attacker lineup, and (with ``execute``) sends exactly one
    ``arenaAttack``. If the highest target has no gate-passing plan, the next
    eligible target is tried. Stop on a loss by default.

    Without ``execute`` the full preflight (fresh rank, candidate membership,
    ``*CheckTargetRange``, own/guild exclusion) runs and no attack is sent. A
    failed preflight moves on to the next candidate exactly like a live run;
    when every eligible candidate fails, ``ArenaError`` is raised so the
    command exits non-zero. One verified candidate is enough for exit 0. A
    dry-run failure never proves the target is unattackable, because the
    ranking and candidate list change between polls.

    With ``execute`` the same preflight-failure rule applies: an attack is only
    counted when the server accepted it, so a run whose every candidate failed
    the preflight raises ``ArenaError`` instead of exiting 0 with zero attacks.
    A *sent* request the server refused for a resource reason (``NotEnough`` /
    ``Refillable`` / cooldown) is still an exit 0 result: the target was valid,
    the attempt just could not go out. A send the server rejected for another
    reason (``ArenaAttackRejected``, e.g. ``NotAvailable``) is also recorded as
    a warning and stops the run; it never counts as a preflight failure.

    Plans come only from this account's own attacks in the corpus
    (``query_plans`` is filtered by the player id), so a lineup observed by
    another account is never sent from here. Own/guild exclusions are re-read
    on every iteration and once more by the attack runner's
    ``excluded_loader`` right before each send, so a long ``--max-attacks`` run
    does not attack an account that joined the guild while it was running.

    By default only ``same_defender`` plans are used: a plan from the same
    lineup against other defenders can win at the lineup level while losing to
    this defender's actual stats. Pass ``allow_same_lineup`` to include them.

    The returned list is a library-facing history (one dict per attempted
    target, with ``dry_run``/``attacked``/``win``/``error``/``warning`` keys);
    the CLI discards it.
    """
    _require_arena_mode(mode)
    if max_attacks < 1:
        raise ArenaError("--max-attacks must be >= 1")
    if not 0.0 <= min_win_rate <= 1.0:
        raise ArenaError("--min-win-rate must be between 0.0 and 1.0.")
    retries = (
        DEFAULT_CANDIDATE_RETRIES
        if candidate_retries is None
        else _validate_candidate_retries(candidate_retries)
    )

    history: list[dict[str, Any]] = []
    attacks = 0
    attempted_user_ids: set[int] = set()
    dry_run_verified = False
    dry_run_failures = 0
    live_failures = 0

    while attacks < max_attacks:
        status = fetch_arena_status(client, mode)
        if status.attempts is not None and status.attempts <= 0:
            print(f"{Emojis.INFO}No arena attack attempts left; stopping.")
            break
        if status.user_id is None:
            raise ArenaError(
                "Could not read your player id; aborting automated attacks "
                "because own/guild exclusions and the attacker history filter "
                "cannot be applied."
            )
        own_user_id = status.user_id
        # Re-read the exclusion sets on every iteration: a guild invite accepted
        # mid-run must not turn into an attack on a new guild member.
        blocked_user_ids = _read_excluded_user_ids(client, own_user_id)

        candidate_pool: dict[int, ArenaTopEntry] = {}
        saw_eligible = False
        chosen: tuple[ArenaTopEntry, PlanCandidate, ArenaTeam, list[int]] | None = None
        for refresh in range(retries + 1):
            source = fetch_arena_candidates(client, mode)
            for candidate in source:
                candidate_pool[candidate.user_id] = candidate
            eligible = select_auto_targets(
                list(candidate_pool.values()),
                status.place,
                blocked_user_ids,
                exclude_user_ids=attempted_user_ids,
            )
            if eligible:
                saw_eligible = True
            for entry in eligible:
                plans = query_plans(
                    defender_lineup_key=lineup_key_from_ids(
                        entry.heroes, entry.pet, entry.banner
                    ),
                    defender_id=str(entry.user_id),
                    attacker_player_id=own_user_id,
                    battle_type=mode.key,
                    game_version=game_version,
                    min_samples=min_samples,
                    min_win_rate=min_win_rate,
                    limit=10,
                    tiers=None if allow_same_lineup else ("same_defender",),
                )
                # ``tiers`` already restricts non ``--allow-same-lineup`` runs
                # to same-defender history, so only the gate flag is checked.
                recommended = [plan for plan in plans if plan.recommended]
                if not recommended:
                    suffix = (
                        ""
                        if allow_same_lineup
                        else " (same-lineup history ignored; use --allow-same-lineup)"
                    )
                    print(
                        f"{Emojis.INFO}skip rank {entry.place} - "
                        f"{_format_user_id(entry.user_id, entry.name)}: "
                        f"no plan meets the gate{suffix}"
                    )
                    attempted_user_ids.add(entry.user_id)
                    continue

                for best in recommended:
                    heroes = _complete_lineup(best.heroes_summary)
                    if heroes is None:
                        print(
                            f"{Emojis.WARNING}Plan for "
                            f"{_format_user_id(entry.user_id, entry.name)} has "
                            f"an invalid lineup ({_format_heroes_summary(best.heroes_summary)}); trying "
                            "the next recommended plan."
                        )
                        continue

                    favor = {
                        int(hero_id): int(patron_id)
                        for hero_id, patron_id in (best.favor or {}).items()
                        if int(hero_id) in heroes and int(patron_id) > 0
                    }
                    try:
                        team, missing = resolve_team(
                            heroes=heroes,
                            pet=best.pet_id,
                            # 0 is the explicit "no banner" sentinel; saved=None
                            # keeps the saved pet/banner from leaking into the
                            # plan lineup.
                            banner=(
                                best.banner_id if best.banner_id is not None else 0
                            ),
                            favor=favor,
                            saved=None,
                        )
                    except ArenaError as exc:
                        print(
                            f"{Emojis.WARNING}skip plan for rank {entry.place} - "
                            f"{_format_user_id(entry.user_id, entry.name)}: "
                            f"could not build the plan team ({exc}); trying the "
                            "next recommended plan."
                        )
                        continue

                    resolved_banner = team.banners[0] if team.banners else None
                    if (
                        lineup_key_from_ids(team.heroes, team.pet, resolved_banner)
                        != best.attacker_lineup_key
                    ):
                        plan_pet = (
                            id_label("pet", best.pet_id) if best.pet_id is not None else "-"
                        )
                        plan_banner = (
                            id_label("banner", best.banner_id)
                            if best.banner_id is not None
                            else "-"
                        )
                        print(
                            f"{Emojis.WARNING}skip plan for rank {entry.place} - "
                            f"{_format_user_id(entry.user_id, entry.name)}: "
                            f"resolved team ({_format_team(team)}) does not match "
                            f"the plan lineup (heroes {_format_heroes_summary(best.heroes_summary)}, "
                            f"pet {plan_pet}, banner {plan_banner}); "
                            "trying the next recommended plan."
                        )
                        continue

                    chosen = (entry, best, team, missing)
                    break

                if chosen is not None:
                    break
                # Every recommended plan for this defender was unusable; do not
                # re-query it during the rest of this invocation.
                attempted_user_ids.add(entry.user_id)

            if chosen is not None:
                break
            if refresh < retries:
                print(
                    f"{Emojis.INFO}No usable target yet; refreshing candidates "
                    f"({refresh + 1}/{retries})..."
                )

        if chosen is None:
            if saw_eligible:
                refreshed = (
                    f" after {retries} candidate refresh(es)" if retries else ""
                )
                print(
                    f"{Emojis.WARNING}No target has a plan that meets the gate"
                    f"{refreshed}."
                )
            else:
                print(
                    f"{Emojis.WARNING}No eligible target above rank {status.place} "
                    "(non-guild, 5-hero lineup, current candidates)."
                )
            break

        entry, plan, team, missing = chosen
        target = ArenaTarget(
            user_id=entry.user_id,
            place=entry.place,
            name=entry.name,
            power=entry.power,
            candidate=entry,
        )
        record: dict[str, Any] = {
            "target_user_id": target.user_id,
            "target_place": target.place,
            "target_name": target.name,
            "attacker_heroes": list(team.heroes),
            "pet": team.pet,
            "banner": team.banner,
            "battles": plan.battles,
            "wins": plan.wins,
            "win_rate": plan.win_rate,
            "wilson_low": plan.wilson_low,
            "tier": plan.tier,
            "favor": dict(team.favor),
            "mode": "live",
            "dry_run": not execute,
            "attacked": False,
            "win": None,
        }

        plan_pet = id_label("pet", team.pet) if team.pet is not None else "-"
        plan_banner = id_label("banner", team.banner) if team.banner is not None else "-"
        print(
            f"{Emojis.INFO}Plan: {_format_heroes_summary(plan.heroes_summary)} "
            f"pet {plan_pet} banner {plan_banner} — {plan.wins}/{plan.battles} "
            f"({plan.win_rate:.0%}), tier={plan.tier}"
        )
        if missing:
            print(
                f"{Emojis.WARNING}The observed plan has no favor for hero(es) "
                f"{_format_id_list('hero', missing)}; those heroes will attack without favor."
            )
        print(
            f"{Emojis.INFO}Favor: "
            + (
                ", ".join(
                    f"{id_label('hero', hero_id)}={id_label('pet', patron_id)}"
                    for hero_id, patron_id in sorted(team.favor.items())
                )
                or "-"
            )
        )

        # The own/guild exclusion set is re-read inside ``run_arena_attack``
        # through ``excluded_loader``: that loader runs after
        # ``*CheckTargetRange`` and immediately before the dry-run result or the
        # send, so a guild invite or a new registration that landed during the
        # plan queries still stops the attack. ``blocked_user_ids`` (read at the
        # top of this iteration) is only a fallback for callers without a
        # loader.
        if not execute:
            try:
                # Run the same preflight a live attack would run (fresh rank,
                # candidate membership, *CheckTargetRange, own/guild exclusion)
                # without sending it.
                run_arena_attack(
                    client,
                    status,
                    target,
                    team,
                    dry_run=True,
                    candidate_retries=retries,
                    excluded_user_ids=blocked_user_ids,
                    excluded_loader=_excluded_loader_for(client, own_user_id),
                    report=False,
                    mode=mode,
                )
            except ArenaError as exc:
                print(
                    f"{Emojis.WARNING}Dry-run check for rank {entry.place} - "
                    f"{_format_user_id(entry.user_id, entry.name)} failed: {exc} "
                    "A dry-run failure does not prove the target is unattackable; "
                    "trying the next candidate."
                )
                record["error"] = str(exc)
                history.append(record)
                attempted_user_ids.add(entry.user_id)
                dry_run_failures += 1
                continue
            # ``run_arena_attack`` already printed the shared dry-run
            # completion line, so nothing is repeated here.
            history.append(record)
            dry_run_verified = True
            break

        try:
            outcome = run_arena_attack(
                client,
                status,
                target,
                team,
                dry_run=False,
                candidate_retries=retries,
                excluded_user_ids=blocked_user_ids,
                excluded_loader=_excluded_loader_for(client, own_user_id),
                report=False,
                mode=mode,
            )
        except ArenaAttackUncertain:
            # The attack may have been sent: abort instead of hitting another
            # target or retrying.
            raise
        except ArenaAttackRejected as exc:
            # The request was sent and the server refused it (e.g.
            # NotAvailable). Not a preflight failure: the attempt may already
            # be consumed, so stop instead of retrying or moving on.
            warning = f"{exc} Not resending."
            print(f"{Emojis.WARNING}{warning}")
            record["warning"] = warning
            history.append(record)
            attempted_user_ids.add(entry.user_id)
            break
        except ArenaError as exc:
            print(
                f"{Emojis.WARNING}skip rank {entry.place} - "
                f"{_format_user_id(entry.user_id, entry.name)}: {exc}"
            )
            record["error"] = str(exc)
            history.append(record)
            attempted_user_ids.add(entry.user_id)
            live_failures += 1
            continue

        if not outcome.accepted:
            warning = outcome.warning or "Arena attack was not sent."
            print(f"{Emojis.WARNING}{warning}")
            record["warning"] = warning
            history.append(record)
            attempted_user_ids.add(entry.user_id)
            # Another target would immediately hit the same limit; stop here.
            break

        attacks += 1
        attempted_user_ids.add(entry.user_id)
        record["attacked"] = True
        record["win"] = outcome.win
        record["old_place"] = outcome.old_place
        record["new_place"] = outcome.new_place
        history.append(record)
        _report_attack_outcome(outcome)
        if outcome.win is None:
            record["warning"] = outcome.warning
            if outcome.warning:
                print(f"{Emojis.WARNING}{outcome.warning}")
            print(
                f"{Emojis.WARNING}Attack result is unknown; stopping to check the "
                "game client before retrying."
            )
            break
        if outcome.win is False and stop_on_loss:
            print(f"{Emojis.WARNING}Stopping after a loss (gate mismatch).")
            break

    if attacks == 0 and live_failures:
        raise ArenaError(
            f"{live_failures} candidate(s) reached a gate-passing plan but the "
            "live preflight (fresh rank, candidate membership, "
            "*CheckTargetRange, or the own/guild gate) failed. Candidates did "
            "exist; this is not the 'no eligible target' case. A request that "
            "was sent can still be refused by the server (see the warnings "
            "above). Re-run later or inspect the messages above."
        )
    if dry_run_failures and not dry_run_verified:
        raise ArenaError(
            f"{dry_run_failures} candidate(s) failed the dry-run preflight; "
            "nothing was verified. A dry-run failure does not prove the targets "
            "are unattackable (ranks and the candidate list move), so re-run "
            "later or inspect the messages above."
        )

    return history


def _capture_matching_targets(
    client: HWClient,
    target_set: frozenset[int],
    retries: int,
    mode: ArenaMode = ARENA_MODE,
    *,
    excluded_ids: set[int] | None = None,
) -> list[ArenaTopEntry]:
    """Collect up to 3 candidates whose defense matches at capture time.

    ``arenaFindEnemies`` rotates, so a single response may not contain three
    matching defenses. Each refresh is a new candidate list; matching entries
    are accumulated by user id and returned highest rank first. Own accounts
    and guild members are skipped.
    """
    excluded = excluded_ids or set()
    pool: dict[int, ArenaTopEntry] = {}
    for _ in range(retries + 1):
        for entry in fetch_arena_candidates(client, mode):
            if entry.user_id in excluded:
                continue
            if len(entry.heroes) == 5 and frozenset(entry.heroes) == target_set:
                pool.setdefault(entry.user_id, entry)
        if len(pool) >= 3:
            break
    return sorted(pool.values(), key=lambda entry: entry.place)[:3]


@dataclass
class _WatchPoll:
    """One watch iteration's freshly read state."""

    status: ArenaStatus
    entries: dict[int, ArenaTopEntry]
    own_place: int
    excluded: set[int]


@dataclass
class _WatchMatch:
    """A watched target whose live state passes the defense/gap gate."""

    place: int
    entry: ArenaTopEntry
    gap: int
    record_extra: dict[str, Any] = field(default_factory=dict)


def _watch_record(
    history: list[dict[str, Any]],
    records: dict[int, dict[str, Any]],
    *,
    target: ArenaTarget,
    poll: _WatchPoll,
    match: _WatchMatch,
    team: ArenaTeam,
    record_mode: str,
    dry_run: bool,
) -> dict[str, Any]:
    """Return the single history record for ``target``, creating it once.

    A target that fails preflight several times keeps one record that is
    updated in place instead of appending one row per poll.
    """
    values: dict[str, Any] = {
        # ``record_extra`` is expanded first so the fixed keys below always win.
        **match.record_extra,
        "target_user_id": target.user_id,
        "target_place": target.place,
        "own_place": poll.own_place,
        "gap": match.gap,
        "target_name": target.name,
        "attacker_heroes": list(team.heroes),
        "pet": team.pet,
        "banner": team.banner,
        "favor": dict(team.favor),
        "mode": record_mode,
        "dry_run": dry_run,
        "attacked": False,
        "win": None,
    }
    record = records.get(target.user_id)
    if record is None:
        record = values
        records[target.user_id] = record
        history.append(record)
    else:
        record.update(values)
    return record


def _watch_loop(
    *,
    targets: list[ArenaTopEntry],
    team: ArenaTeam,
    interval: int,
    once: bool,
    max_polls: int | None,
    execute: bool,
    record_mode: str,
    attempts_check_first: bool,
    load_poll: Callable[[int], _WatchPoll],
    read_status: Callable[[], ArenaStatus],
    announce: Callable[[int, ArenaStatus], None] | None,
    evaluate: Callable[[_WatchPoll, list[ArenaTopEntry]], list[_WatchMatch]],
    rank_check: Callable[[_WatchPoll, ArenaTarget, int], str],
    send: Callable[[ArenaStatus, ArenaTarget, bool, set[int]], ArenaAttackResult],
    attack_kind: str,
    should_stop: Callable[[], bool] | None = None,
    wait: Callable[[float], bool] | None = None,
) -> list[dict[str, Any]]:
    """Poll, gate, and attack from one shared loop.

    ``load_poll`` reads one iteration's state (raising ``ArenaError`` on a
    failed read), ``read_status`` re-reads only the status after an attack,
    ``announce`` prints the live-only poll header, ``evaluate`` returns the
    targets that pass the defense/gap gate, and ``send`` performs the dry-run
    or live attack. Every stop condition and exit path is shared by both
    watchers, and the dry-run path goes through the same preflight retry
    counters as a live attack.

    ``should_stop`` and ``wait`` adapt the loop to cooperative cancellation:
    ``should_stop`` is checked at the top of every iteration and again right
    before a send (a cancelled run never calls ``send``), and ``wait`` returns
    True when the interval wait was interrupted. Both default to a plain
    ``time.sleep`` with ``KeyboardInterrupt`` handling, which is the
    single-account behavior.

    Exit contract: a preflight that fails 3 times for the same target, or a
    dry-run whose preflight failures left no verified target, raises
    ``ArenaError`` so the command exits non-zero (same contract as
    ``run_arena_auto``). A send the server rejects (``ArenaAttackRejected``)
    is not a preflight failure: it is recorded as a warning and stops the
    watch without retrying. Reporting split: the runners are called with
    ``report=False``, which only suppresses the *live* result/warning lines
    (this loop prints them itself). The dry-run completion line is printed by
    the runner regardless of ``report``, exactly once per successful preflight
    and never repeated here.
    """
    history: list[dict[str, Any]] = []
    records: dict[int, dict[str, Any]] = {}
    # Preflight failures (nothing was sent) are counted and retried up to 3
    # times per target. A server rejection ("not accepted") is a different
    # event: the request was sent, so it is never retried nor counted here.
    preflight_counts: dict[int, int] = {}
    preflight_exhausted = False
    dry_run_verified = False
    dry_run_failures = 0
    poll_errors = 0
    polls = 0

    def pause() -> bool:
        """Wait one interval; True when the wait was interrupted."""
        if wait is not None:
            return wait(float(interval))
        try:
            time.sleep(interval)
        except KeyboardInterrupt:
            print(f"\n{Emojis.INFO}Stopped.")
            return True
        return False

    while True:
        if should_stop is not None and should_stop():
            break
        polls += 1
        try:
            poll = load_poll(polls)
        except ArenaError as exc:
            poll_errors += 1
            print(
                f"{Emojis.WARNING}Poll {polls} failed ({exc}); "
                f"{poll_errors}/3 consecutive error(s)."
            )
            if once or poll_errors >= 3:
                break
            if max_polls is not None and polls >= max_polls:
                print(f"{Emojis.INFO}Reached --max-polls {max_polls}; stopping.")
                break
            if pause():
                break
            continue
        poll_errors = 0
        if attempts_check_first:
            if poll.status.attempts is not None and poll.status.attempts <= 0:
                print(f"{Emojis.WARNING}No arena attack attempts left; stopping.")
                break
        if poll.status.user_id is not None:
            poll.excluded.add(poll.status.user_id)
        active_targets = [
            entry for entry in targets if entry.user_id not in poll.excluded
        ]
        if len(active_targets) != len(targets):
            removed = sorted(
                entry.user_id for entry in targets if entry.user_id in poll.excluded
            )
            print(
                f"{Emojis.INFO}Excluding target(s) that are now own/guild: "
                f"{removed}"
            )
            targets = active_targets
        if not targets:
            print(f"{Emojis.WARNING}No remaining targets to watch; stopping.")
            break
        if not attempts_check_first:
            if announce is not None:
                announce(polls, poll.status)
            if poll.status.attempts is not None and poll.status.attempts <= 0:
                print(f"{Emojis.WARNING}No arena attack attempts left; stopping.")
                break

        matches = evaluate(poll, targets)
        if matches:
            match = min(matches, key=lambda item: item.place)
            target = ArenaTarget(
                user_id=match.entry.user_id,
                place=match.place,
                name=match.entry.name,
                power=match.entry.power,
                candidate=match.entry,
            )
            existed = target.user_id in records
            record = _watch_record(
                history,
                records,
                target=target,
                poll=poll,
                match=match,
                team=team,
                record_mode=record_mode,
                dry_run=not execute,
            )
            print(rank_check(poll, target, match.gap))
            if should_stop is not None and should_stop():
                # A cooperative cancel between the poll and the send must not
                # fire the attack. Drop the record this iteration created so
                # the summary reports no attack instead of a dry-run pass.
                if not existed:
                    history.remove(record)
                    records.pop(target.user_id, None)
                print(f"\n{Emojis.INFO}Cancelled; stopped before sending.")
                break
            pre_defense = (
                _defense_signature(poll.status.defense_team) if execute else None
            )
            try:
                outcome = send(poll.status, target, not execute, poll.excluded)
            except ArenaAttackUncertain:
                # Only the live path can return this, but the guard stays shared
                # so a future change cannot swallow an uncertain outcome.
                raise
            except ArenaAttackRejected as exc:
                # The send reached the server and was refused (e.g.
                # NotAvailable). Not a preflight failure: the attempt may
                # already be consumed, so never retry and never claim that
                # nothing was sent.
                record.pop("error", None)
                warning = f"{exc} Not resending."
                record["warning"] = warning
                print(f"{Emojis.WARNING}{warning}")
                break
            except ArenaError as exc:
                count = preflight_counts.get(target.user_id, 0) + 1
                preflight_counts[target.user_id] = count
                if not execute:
                    dry_run_failures += 1
                record["error"] = str(exc)
                print(
                    f"{Emojis.WARNING}{attack_kind} preflight failed for "
                    f"{_format_user_id(target.user_id, target.name)}: {exc} "
                    "(nothing was sent)."
                )
                if count >= 3:
                    preflight_exhausted = True
                    break
                if once:
                    break
                print(f"{Emojis.INFO}Resuming the watch ({count}/3).")
            else:
                record.pop("error", None)
                if not execute:
                    # A dry-run that passed the preflight ends the watch; the
                    # runner already printed the completion line.
                    dry_run_verified = True
                    break
                record["attacked"] = outcome.accepted
                record["win"] = outcome.win
                record["old_place"] = outcome.old_place
                record["new_place"] = outcome.new_place
                if not outcome.accepted:
                    warning = outcome.warning or "Arena attack was not sent."
                    record["warning"] = warning
                    print(f"{Emojis.WARNING}{warning}")
                else:
                    _report_attack_outcome(outcome)
                    if outcome.warning:
                        print(f"{Emojis.WARNING}{outcome.warning}")
                try:
                    post = read_status()
                except ArenaError as exc:
                    print(
                        f"{Emojis.WARNING}Could not re-read the defense after "
                        f"the attack: {exc}"
                    )
                else:
                    post_defense = _defense_signature(post.defense_team)
                    if (
                        pre_defense is not None
                        and post_defense is not None
                        and post_defense != pre_defense
                    ):
                        print(
                            f"{Emojis.WARNING}Defense team changed during the "
                            f"attack ({_format_team(poll.status.defense_team)} -> "
                            f"{_format_team(post.defense_team)}). No "
                            "arenaSetHeroes call was made by this tool."
                        )
                break

        if once:
            break
        if max_polls is not None and polls >= max_polls:
            print(f"{Emojis.INFO}Reached --max-polls {max_polls}; stopping.")
            break
        print(f"{Emojis.INFO}Waiting {interval}s for the next poll...")
        if pause():
            break

    if preflight_exhausted:
        raise ArenaError(
            f"{attack_kind} preflight failed 3 times for the same target; "
            "stopping. Nothing was sent."
        )
    if not execute and dry_run_failures and not dry_run_verified:
        raise ArenaError(
            f"{dry_run_failures} dry-run preflight check(s) failed and no target "
            "was verified; nothing was sent. A dry-run failure does not prove "
            "the target is unattackable (ranks and the candidate list move), so "
            "re-run later or inspect the messages above."
        )
    return history


def _run_snapshot_target_watch(
    client: HWClient,
    account: str,
    *,
    targets: list[ArenaTopEntry],
    expected_by_user: dict[int, frozenset[int]],
    team: ArenaTeam,
    missing: list[int],
    excluded_ids: set[int],
    interval: int,
    once: bool,
    max_polls: int | None,
    execute: bool,
    mode: ArenaMode = ARENA_MODE,
    should_stop: Callable[[], bool] | None = None,
    wait: Callable[[float], bool] | None = None,
) -> list[dict[str, Any]]:
    """Watch saved candidates without ever calling ``*FindEnemies``.

    Attacks only when the saved target has moved **beyond** the current
    rank's maximum attackable width (out-of-band). Ranks and defenses come
    from ``topGet`` (top 50) and status from ``arenaGetAll``.
    ``expected_by_user`` maps each watched target to the defense set that is
    used both to detect a change and as the attack's required heroes.
    ``should_stop`` / ``wait`` forward the cooperative-cancel hooks of
    :func:`_watch_loop`.
    """
    print(f"\n{Emojis.STEP}--- Arena snapshot target watch ({account}) ---")
    print(f"  {Emojis.INFO}Attack team: {_format_team(team)}")
    if missing:
        print(
            f"  {Emojis.WARNING}Preset has no favor for hero(es) {_format_id_list('hero', missing)}; "
            "those heroes will attack without favor."
        )
    print(
        f"  {Emojis.INFO}Excluded {len(excluded_ids)} own/guild account id(s)"
    )
    print(
        f"  {Emojis.INFO}Watching {len(targets)} saved target(s); findEnemies "
        "is NOT refreshed. Attack fires only when the target is beyond the "
        "current rank's max attackable width (out-of-band)."
    )
    for entry in targets:
        heroes = _format_hero_ids(entry.heroes, sep=",") or "?"
        print(
            f"  {Emojis.INFO}snapshot rank {entry.place} - "
            f"{_format_user_id(entry.user_id, entry.name)}, defense {heroes}"
        )

    def load_poll(_poll_index: int) -> _WatchPoll:
        status = fetch_arena_status(client, mode)
        top = fetch_arena_top(client, mode)
        return _WatchPoll(
            status=status,
            entries={entry.user_id: entry for entry in top.entries},
            own_place=_resolve_own_place(top.own_place, lambda: status.place),
            excluded=_read_excluded_user_ids(client),
        )

    def evaluate(poll: _WatchPoll, active: list[ArenaTopEntry]) -> list[_WatchMatch]:
        max_gap = arena_max_attack_gap(poll.own_place)
        matches: list[_WatchMatch] = []
        for entry in active:
            label = _format_user_id(entry.user_id, entry.name)
            live = poll.entries.get(entry.user_id)
            if live is None:
                print(
                    f"  {Emojis.INFO}{label}: not in the current "
                    "top 50 (rank cannot be verified)"
                )
                continue
            heroes = _format_hero_ids(live.heroes, sep=",") or "?"
            if live.place >= poll.own_place:
                print(
                    f"  {Emojis.INFO}{label}: rank {live.place} "
                    f"is not above your rank {poll.own_place}"
                )
                continue
            if len(live.heroes) != 5:
                print(
                    f"  {Emojis.INFO}{label}: topGet did not "
                    "return a 5-hero defense"
                )
                continue
            if frozenset(live.heroes) != expected_by_user[entry.user_id]:
                print(
                    f"  {Emojis.INFO}{label}: rank {live.place}, "
                    f"defense {heroes} (does not match)"
                )
                continue
            gap = poll.own_place - live.place
            if gap <= max_gap:
                print(
                    f"  {Emojis.INFO}{label}: rank {live.place}, "
                    f"{gap} rank(s) above you <= current max {max_gap}; waiting "
                    "for out-of-band"
                )
                continue
            print(
                f"  {Emojis.SUCCESS}{label}: rank {live.place}, "
                f"{gap} rank(s) above you > current max {max_gap} (out-of-band), "
                "defense matches"
            )
            matches.append(
                _WatchMatch(
                    place=live.place,
                    entry=live,
                    gap=gap,
                    record_extra={"max_gap": max_gap, "out_of_band": True},
                )
            )
        return matches

    def rank_check(poll: _WatchPoll, target: ArenaTarget, gap: int) -> str:
        return (
            f"{Emojis.INFO}Rank check: you are rank {poll.own_place}; target is "
            f"rank {target.place}, i.e. {gap} rank(s) above you "
            f"(current max {arena_max_attack_gap(poll.own_place)}; out-of-band)."
        )

    def send(
        status: ArenaStatus,
        target: ArenaTarget,
        dry_run: bool,
        excluded: set[int],
    ) -> ArenaAttackResult:
        return run_arena_attack_from_snapshot(
            client,
            status,
            target,
            team,
            dry_run=dry_run,
            required_heroes=expected_by_user[target.user_id],
            excluded_user_ids=excluded,
            excluded_loader=_excluded_loader_for(client, status.user_id),
            require_out_of_band=True,
            force=True,
            report=False,
            mode=mode,
        )

    return _watch_loop(
        targets=targets,
        team=team,
        interval=interval,
        once=once,
        max_polls=max_polls,
        execute=execute,
        record_mode="snapshot",
        attempts_check_first=True,
        load_poll=load_poll,
        read_status=lambda: fetch_arena_status(client, mode),
        announce=None,
        evaluate=evaluate,
        rank_check=rank_check,
        send=send,
        attack_kind="Snapshot attack",
        should_stop=should_stop,
        wait=wait,
    )


def run_arena_target_watch(
    client: HWClient,
    account: str,
    *,
    team_name: str | None = None,
    target_heroes: list[int],
    min_gap: int = DEFAULT_WATCH_MIN_GAP,
    interval: int = 60,
    once: bool = False,
    max_polls: int | None = None,
    capture_retries: int = DEFAULT_CANDIDATE_RETRIES,
    from_snapshot: bool = False,
    execute: bool = False,
    mode: ArenaMode = ARENA_MODE,
) -> list[dict[str, Any]]:
    """Watch pre-fetched candidates and attack one matching defender.

    Two modes:

    * default: keep only candidates whose defense hero set matches
      ``target_heroes`` and refresh ``arenaFindEnemies`` while watching; a
      target must be in the **latest** candidate list.
    * ``from_snapshot``: load a saved ``arena find-enemies`` snapshot, then
      never call ``arenaFindEnemies`` again. Ranks/defenses come from
      ``topGet``; the saved candidate is attacked when it moves **beyond the
      current rank's max attackable width** (out-of-band), via the snapshot
      path. This preserves the pre-fetched candidate set so rank drift can be
      exploited. The target must remain in the current top 50; ``--min-gap``
      is not used in this mode.

    One accepted attack at most, then the command stops: a preflight failure
    (rank drift, target missing from the latest candidates, range check false)
    is retried for the same target up to 3 times, and an unknown attack outcome
    aborts immediately. ``--dry-run`` uses the same retry path; if every
    attempted preflight fails, the command raises ``ArenaError`` and exits
    non-zero, while a successful dry-run ends the watch with exit 0. The
    defense is only read (``arenaGetAll.arenaHeroes``); this function never
    calls ``arenaSetHeroes``.

    The returned list is a library-facing watch history (one dict per watched
    target); the CLI discards it.

    ``team_name`` may be omitted; :func:`resolve_team_name` then uses
    ``arena_defaults.team`` or the only preset.
    """
    _require_arena_mode(mode)
    _validate_hero_ids(target_heroes)
    if min_gap < 0:
        raise ArenaError("--min-gap must be >= 0")
    if interval < 1:
        raise ArenaError("--interval must be >= 1 second")
    if max_polls is not None and max_polls < 1:
        raise ArenaError("--max-polls must be >= 1")
    if capture_retries < 0:
        raise ArenaError("--capture-retries must be >= 0")
    target_set = frozenset(target_heroes)

    team_name = resolve_team_name(account, team_name, mode)
    preset = load_arena_presets(account, mode).get(team_name)
    if preset is None:
        raise ArenaError(
            f"Arena team preset {team_name!r} was not found for {account!r}. "
            "Create it with `hw-genie arena team set`."
        )
    initial_status = fetch_arena_status(client, mode)
    if initial_status.user_id is None:
        raise ArenaError(
            "Could not read your player id; aborting automated attacks "
            "because own/guild exclusions cannot be applied."
        )
    max_gap = arena_max_attack_gap(initial_status.place)
    if not from_snapshot and min_gap > max_gap:
        print(
            f"{Emojis.WARNING}At rank {initial_status.place} the community "
            f"table's max attack width is about {max_gap} ranks; --min-gap "
            f"{min_gap} may be unreachable at this rank. The table is a guide "
            "only and CheckTargetRange stays authoritative, so the watch keeps "
            "polling."
        )
    if from_snapshot and min_gap != DEFAULT_WATCH_MIN_GAP:
        print(
            f"{Emojis.WARNING}--min-gap {min_gap} is ignored in snapshot mode; "
            "the attack fires only when the target is out-of-band for your "
            "current rank."
        )
    if from_snapshot and initial_status.place <= 14:
        print(
            f"{Emojis.WARNING}At rank {initial_status.place} the community table "
            "gives a max gap of rank-1, so an out-of-band target is unlikely "
            "until your rank changes."
        )
    team, missing = resolve_team(preset=preset, saved=initial_status.saved_team)
    excluded_ids = _read_excluded_user_ids(client, initial_status.user_id)

    if from_snapshot:
        snapshot = load_arena_snapshot(account, mode)
        if snapshot is None:
            raise ArenaError(
                "No saved Arena snapshot. Run `hw-genie arena find-enemies` first."
            )
        targets = [
            entry
            for entry in snapshot.candidates
            if entry.user_id not in excluded_ids
            and len(entry.heroes) == 5
            and frozenset(entry.heroes) == target_set
        ]
        targets = sorted(targets, key=lambda entry: entry.place)[:3]
        if not targets:
            raise ArenaError(
                "The saved snapshot has no candidate whose defense matches "
                "--target-heroes (after excluding own/guild accounts). Re-run "
                "`hw-genie arena find-enemies` to capture defense lineups (old snapshots "
                "did not store heroes), or adjust the target."
            )
        if len(targets) < 3:
            print(
                f"{Emojis.WARNING}Only {len(targets)} target(s) to watch "
                "(requested up to 3)."
            )
        return _run_snapshot_target_watch(
            client,
            account,
            targets=targets,
            expected_by_user={entry.user_id: target_set for entry in targets},
            team=team,
            missing=missing,
            excluded_ids=excluded_ids,
            interval=interval,
            once=once,
            max_polls=max_polls,
            execute=execute,
            mode=mode,
        )
    else:
        targets = _capture_matching_targets(
            client,
            target_set,
            capture_retries,
            mode,
            excluded_ids=excluded_ids,
        )
        if not targets:
            raise ArenaError(
                "No candidate with the requested defense appeared after "
                f"{capture_retries + 1} arenaFindEnemies call(s) "
                "(after excluding own/guild accounts)."
            )

    if len(targets) < 3:
        print(
            f"{Emojis.WARNING}Only {len(targets)} target(s) to watch "
            "(requested up to 3)."
        )

    print(f"\n{Emojis.STEP}--- Arena target watch ({account}) ---")
    print(f"  {Emojis.INFO}Attack team ({team_name}): {_format_team(team)}")
    if missing:
        print(
            f"  {Emojis.WARNING}Preset has no favor for hero(es) {_format_id_list('hero', missing)}; "
            "those heroes will attack without favor."
        )
    print(
        f"  {Emojis.INFO}Excluded {len(excluded_ids)} own/guild account id(s)"
    )
    target_labels = [_format_hero_ids([hero]) for hero in sorted(target_heroes)]
    print(
        f"  {Emojis.INFO}Watching {len(targets)} target(s) captured with "
        f"defense [{', '.join(target_labels)}]; a target must be at least {min_gap} "
        f"rank(s) above you (your rank - target rank >= {min_gap})"
    )
    for entry in targets:
        heroes = _format_hero_ids(entry.heroes, sep=",") or "?"
        print(
            f"  {Emojis.INFO}rank {entry.place} - "
            f"{_format_user_id(entry.user_id, entry.name)}, defense {heroes}"
        )

    def load_poll(_poll_index: int) -> _WatchPoll:
        status = fetch_arena_status(client, mode)
        candidates = fetch_arena_candidates(client, mode)
        return _WatchPoll(
            status=status,
            entries={entry.user_id: entry for entry in candidates},
            own_place=status.place,
            excluded=_read_excluded_user_ids(client),
        )

    def announce(poll_index: int, status: ArenaStatus) -> None:
        print(
            f"\n[{Emojis.INFO}poll {poll_index}] own rank {status.place}, "
            f"defense {_format_team(status.defense_team)}"
        )

    def evaluate(poll: _WatchPoll, active: list[ArenaTopEntry]) -> list[_WatchMatch]:
        matches: list[_WatchMatch] = []
        for entry in active:
            label = _format_user_id(entry.user_id, entry.name)
            live = poll.entries.get(entry.user_id)
            if live is None:
                print(
                    f"  {Emojis.INFO}{label}: not in the current "
                    "candidate list"
                )
                continue
            heroes = _format_hero_ids(live.heroes, sep=",") or "?"
            if live.place >= poll.status.place:
                print(
                    f"  {Emojis.INFO}{label}: rank {live.place} "
                    f"is not above your rank {poll.status.place}; only higher "
                    "ranks are eligible"
                )
                continue
            if len(live.heroes) != 5:
                print(
                    f"  {Emojis.INFO}{label}: the candidate list did not "
                    "return a 5-hero defense"
                )
                continue
            gap = poll.status.place - live.place
            if frozenset(live.heroes) != target_set:
                print(
                    f"  {Emojis.INFO}{label}: rank {live.place}, "
                    f"defense {heroes} (does not match)"
                )
                continue
            if gap < min_gap:
                print(
                    f"  {Emojis.INFO}{label}: rank {live.place}, "
                    f"{gap} rank(s) above you < {min_gap}; waiting"
                )
                continue
            print(
                f"  {Emojis.SUCCESS}{label}: rank {live.place}, "
                f"{gap} rank(s) above you >= {min_gap}, defense matches"
            )
            matches.append(_WatchMatch(place=live.place, entry=live, gap=gap))
        return matches

    def rank_check(poll: _WatchPoll, target: ArenaTarget, gap: int) -> str:
        return (
            f"{Emojis.INFO}Rank check: you are rank {poll.status.place}; target "
            f"is rank {target.place}, i.e. {gap} rank(s) above you "
            f"(required >= {min_gap})."
        )

    def send(
        status: ArenaStatus,
        target: ArenaTarget,
        dry_run: bool,
        excluded: set[int],
    ) -> ArenaAttackResult:
        return run_arena_attack(
            client,
            status,
            target,
            team,
            dry_run=dry_run,
            candidate_retries=0,
            min_gap=min_gap,
            excluded_user_ids=excluded,
            excluded_loader=_excluded_loader_for(client, status.user_id),
            report=False,
            mode=mode,
        )

    return _watch_loop(
        targets=targets,
        team=team,
        interval=interval,
        once=once,
        max_polls=max_polls,
        execute=execute,
        record_mode="live",
        attempts_check_first=False,
        load_poll=load_poll,
        read_status=lambda: fetch_arena_status(client, mode),
        announce=announce,
        evaluate=evaluate,
        rank_check=rank_check,
        send=send,
        attack_kind="Attack",
    )


def _multi_watch_summary(
    account: str, history: list[dict[str, Any]], *, execute: bool
) -> dict[str, Any]:
    """Reduce a snapshot-watch history to the one per-account result dict.

    ``state`` is ``"attacked"`` (the server accepted the attack),
    ``"rejected"`` (the send reached the server but was refused / not sent),
    ``"dry-run"`` (a dry-run preflight was verified), or ``"no-attack"`` (no
    target reached out-of-band, or a preflight failed once without a verified
    dry-run). The summary reports the last record with a terminal outcome
    (``attacked`` or ``warning``); otherwise it uses the last record, so an
    earlier preflight error never masks a later success. Only the
    setup/routine errors raise; this dict never marks ``no-attack`` /
    ``dry-run`` as a failure.
    """
    record = None
    for candidate in reversed(history):
        if candidate.get("attacked") or candidate.get("warning"):
            record = candidate
            break
    if record is None:
        # No terminal outcome: the last record carries the final error, or the
        # watch never created one.
        record = history[-1] if history else None
    if record is None:
        return {
            "account": account,
            "state": "no-attack",
            "target_user_id": None,
            "target_place": None,
            "gap": None,
            "win": None,
            "dry_run": not execute,
            "message": "No watched target reached out-of-band; nothing was sent.",
        }

    warning = record.get("warning")
    error = record.get("error")
    if record.get("attacked"):
        state = "attacked"
    elif warning:
        state = "rejected"
    elif error is None and record.get("dry_run"):
        state = "dry-run"
    else:
        state = "no-attack"

    if warning or error:
        message = str(warning or error)
    elif state == "attacked":
        message = "arenaAttack accepted."
    elif state == "dry-run":
        message = "Dry-run: preflight passed; no arenaAttack was sent."
    else:
        message = "No watched target reached out-of-band; nothing was sent."

    return {
        "account": account,
        "state": state,
        "target_user_id": record.get("target_user_id"),
        "target_place": record.get("target_place"),
        "gap": record.get("gap"),
        "win": record.get("win"),
        "dry_run": bool(record.get("dry_run", not execute)),
        "message": message,
    }


def run_multi_arena_watch(
    client: HWClient,
    account: str,
    *,
    team_name: str | None = None,
    target_heroes: list[int] | None,
    interval: int = 60,
    once: bool = False,
    max_polls: int | None = None,
    execute: bool = False,
    capture: bool = False,
    mode: ArenaMode = ARENA_MODE,
) -> dict[str, Any]:
    """Watch this account's candidates for one out-of-band opportunity.

    Each account uses one ``*FindEnemies`` capture (never during polling).
    With ``capture`` the candidates are captured and saved once before the
    watch starts: ``capture_arena_snapshot`` + ``save_arena_snapshot`` are
    read-only and never send ``arenaAttack``. Without it the previously saved
    ``arena find-enemies`` snapshot is required. Capture happens once at start
    only; the watch does not re-fetch while polling, because the attack relies
    on a candidate set captured before rank drift.

    With ``target_heroes`` the captured candidates whose defense matches are
    watched (up to 3, highest rank first) using that set as the
    change-detection baseline. Without it, the highest captured 5-hero
    candidate is watched and its own captured defense is the baseline. The
    attack fires only when the target moves beyond the current rank's maximum
    attackable width (out-of-band); ``execute=False`` is a dry-run.

    Raises ``ArenaError`` for a missing preset, an unknown player id, a missing
    snapshot (without ``capture``), or no usable candidate (the multi routine
    turns that into the account's error row). Returns the one-row summary built
    by :func:`_multi_watch_summary`.

    ``team_name`` is resolved per account by :func:`resolve_team_name` when
    omitted, so each account can keep its own ``arena_defaults.team``.
    """
    # Imported lazily so ``hw_genie.commands.arena`` does not import the
    # runner module (which imports the routine registry) at load time.
    from hw_genie.runner import is_cancelled, wait_for_cancel

    _require_arena_mode(mode)
    if interval < 1:
        raise ArenaError("--interval must be >= 1 second")
    if max_polls is not None and max_polls < 1:
        raise ArenaError("--max-polls must be >= 1")
    target_set: frozenset[int] | None = None
    if target_heroes is not None:
        _validate_hero_ids(list(target_heroes))
        target_set = frozenset(target_heroes)

    team_name = resolve_team_name(account, team_name, mode)
    preset = load_arena_presets(account, mode).get(team_name)
    if preset is None:
        raise ArenaError(
            f"Arena team preset {team_name!r} was not found for {account!r}. "
            "Create it with `hw-genie arena team set`."
        )
    initial_status = fetch_arena_status(client, mode)
    if initial_status.user_id is None:
        raise ArenaError(
            "Could not read your player id; aborting automated attacks "
            "because own/guild exclusions cannot be applied."
        )
    team, missing = resolve_team(preset=preset, saved=initial_status.saved_team)
    excluded_ids = _read_excluded_user_ids(client, initial_status.user_id)

    if capture:
        snapshot = capture_arena_snapshot(client, mode)
        save_arena_snapshot(account, snapshot, mode)
        print(
            f"{Emojis.INFO}Captured and saved {len(snapshot.candidates)} "
            f"candidate(s) for {account!r}; the watch does not re-fetch."
        )
    else:
        loaded_snapshot = load_arena_snapshot(account, mode)
        if loaded_snapshot is None:
            raise ArenaError(
                f"No saved Arena snapshot for {account!r}. Run "
                f"`hw-genie arena find-enemies -a {account}` first, or add --capture."
            )
        snapshot = loaded_snapshot

    usable = [
        entry
        for entry in snapshot.candidates
        if entry.user_id not in excluded_ids and len(entry.heroes) == 5
    ]
    if target_set is not None:
        usable = [entry for entry in usable if frozenset(entry.heroes) == target_set]
    usable = sorted(usable, key=lambda entry: entry.place)
    if not usable:
        detail = (
            "no saved 5-hero candidate"
            if target_set is None
            else "no saved candidate whose defense matches --target-heroes"
        )
        raise ArenaError(
            f"The saved Arena snapshot for {account!r} has {detail} (after "
            f"excluding own/guild accounts). Re-run `hw-genie arena find-enemies "
            f"-a {account}` to capture current candidates, then retry."
        )

    if target_set is not None:
        targets = usable[:3]
        expected_by_user = {entry.user_id: target_set for entry in targets}
    else:
        targets = usable[:1]
        expected_by_user = {
            entry.user_id: frozenset(entry.heroes) for entry in targets
        }

    history = _run_snapshot_target_watch(
        client,
        account,
        targets=targets,
        expected_by_user=expected_by_user,
        team=team,
        missing=missing,
        excluded_ids=excluded_ids,
        interval=interval,
        once=once,
        max_polls=max_polls,
        execute=execute,
        mode=mode,
        should_stop=is_cancelled,
        wait=wait_for_cancel,
    )
    return _multi_watch_summary(account, history, execute=execute)


def run_arena_team_set(
    account: str,
    name: str,
    *,
    client: HWClient | None = None,
    from_saved: bool = False,
    heroes: list[int] | None = None,
    pet: int | None = None,
    banner: int | None = None,
    favor: dict[int, int] | None = None,
    default: bool = False,
    mode: ArenaMode = ARENA_MODE,
) -> ArenaTeam:
    safe_name = validate_preset_name(name)
    saved = None
    if from_saved:
        if client is None:
            raise ArenaError("--from-saved requires an authenticated API client.")
        saved = fetch_saved_team(client, mode)
        if saved is None:
            raise ArenaError(
                "Could not read the saved Arena team; check the session or pass "
                "--heroes explicitly."
            )
    team, missing = resolve_team(
        heroes=heroes,
        pet=pet,
        banner=banner,
        favor=favor,
        saved=saved,
    )
    save_arena_preset(account, safe_name, team, mode)
    print(f"{Emojis.SUCCESS}Saved Arena team preset '{safe_name}': {_format_team(team)}")
    if missing:
        print(f"{Emojis.WARNING}No favor entry for heroes: {_format_hero_ids(missing)}")
    if default:
        set_default_team_name(account, safe_name, mode)
        print(
            f"{Emojis.SUCCESS}Set '{safe_name}' as the default Arena team "
            "(--team may be omitted)."
        )
    return team


def run_arena_team_list(
    account: str, mode: ArenaMode = ARENA_MODE
) -> dict[str, ArenaTeam]:
    presets = load_arena_presets(account, mode)
    if not presets:
        print(f"{Emojis.INFO}No Arena team presets for '{account}'.")
        return presets
    default = get_default_team_name(account, mode)
    print(f"\n{Emojis.STEP}--- Arena team presets ({account}) ---")
    for name in sorted(presets):
        mark = "* " if name == default else "  "
        print(f"  {mark}{name}: {_format_team(presets[name])}")
    return presets


def run_arena_team_remove(
    account: str, name: str, mode: ArenaMode = ARENA_MODE
) -> None:
    safe_name = validate_preset_name(name)
    is_default = get_default_team_name(account, mode) == safe_name
    remove_arena_preset(account, safe_name, mode)
    print(f"{Emojis.SUCCESS}Removed Arena team preset '{safe_name}'.")
    if is_default:
        clear_default_team_name(account, safe_name, mode)
        print(
            f"{Emojis.INFO}Cleared the default Arena team (was '{safe_name}')."
        )


__all__ = [
    "ARENA_DEFAULTS_KEY",
    "ARENA_MODE",
    "ARENA_SNAPSHOT_KEY",
    "ARENA_TEAM_PRESETS_KEY",
    "ArenaAttackRejected",
    "ArenaAttackUncertain",
    "ArenaError",
    "ArenaSnapshot",
    "ArenaStatus",
    "ArenaTarget",
    "ArenaTeam",
    "DEFAULT_CANDIDATE_RETRIES",
    "DEFAULT_WATCH_MIN_GAP",
    "arena_max_attack_gap",
    "build_attack_args",
    "capture_arena_snapshot",
    "check_target_range",
    "clear_default_team_name",
    "deserialize_snapshot",
    "deserialize_team",
    "fetch_arena_candidates",
    "fetch_arena_status",
    "fetch_arena_top",
    "fetch_candidate",
    "fetch_clan_member_ids",
    "fetch_own_place",
    "fetch_registered_account_ids",
    "fetch_saved_team",
    "get_default_team_name",
    "load_arena_defaults",
    "load_arena_presets",
    "load_arena_snapshot",
    "parse_attack_result",
    "parse_candidates_response",
    "parse_favor_args",
    "parse_range_response",
    "parse_top_response",
    "remove_arena_preset",
    "resolve_snapshot_target",
    "resolve_target",
    "resolve_team",
    "resolve_team_name",
    "run_arena_attack",
    "run_arena_attack_from_snapshot",
    "run_arena_auto",
    "run_arena_find_enemies",
    "run_arena_plan",
    "run_arena_snapshot",
    "run_arena_status",
    "run_arena_target_watch",
    "run_arena_team_list",
    "run_arena_team_remove",
    "run_arena_team_set",
    "run_arena_top",
    "run_multi_arena_watch",
    "save_arena_preset",
    "save_arena_snapshot",
    "select_auto_targets",
    "serialize_snapshot",
    "serialize_team",
    "set_default_team_name",
    "validate_partial_team",
    "validate_preset_name",
    "validate_team",
]
