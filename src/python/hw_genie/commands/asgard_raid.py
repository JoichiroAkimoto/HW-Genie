"""Asgard Guild Raid boss battles (Osh / Maestro).

Each account stores one team per ``slot`` (1-5) for each boss. ``run`` detects
the current week from ``clanRaid_getInfo``'s shop signature (the same Osh
(61-81) / Maestro (112-133) buffId ranges used by :mod:`asgard_shop`), then
executes the enabled teams in slot order:

1. ``clanRaid_startBossBattle`` with the stored heroes / pet / favor.  A
   ``NotAvailable`` response (e.g. already-used heroes/team) skips that slot
   and continues with the next one; if every enabled slot is skipped this way
   the run is an account error.
2. ``clanRaid_endBossBattle`` with an empty ``progress``. Normally the
   server treats this as an invalid client simulation and falls back to its
   own auto-battle (``result.afterInvalid: true``), returning the damage /
   win / replay. This was live-verified on 2026-11-17 (serverVersion 300).
   When ``result.afterInvalid`` is false or missing, the battle is unconfirmed
   (no damage, replay or log, and ``bossAttempts`` normally does not decrease;
   if it is below the expected remaining count, the attempt is treated as
   consumed/error). ``run`` checks ``clanRaid_getInfo`` and retries the same
   slot up to
   ``UNRESOLVED_END_RETRIES`` times only while ``bossAttempts`` matches the
   expected remaining count for that slot (``bossAttempts`` before the run
   minus already confirmed spent attempts). Consumed/unverified/exhausted
   attempts, unknown pre-run ``bossAttempts``, an increased count, any retry
   ``clanRaid_startBossBattle`` failure, or cancellation before/during verification
   (including while the verification RPC is in flight through receiving its
   result and before the retry decision) are reported as an account error and
   stop the remaining teams. A cancellation before sending a slot (including
   after the retry decision confirmed the expected remaining attempts and
   before a retry start) records that slot as ``skipped (cancelled)``. A
   missing, empty, or non-dict ``battle`` in a successful start response is
   warned about, but the end call is still sent; end failures (including retry
   ``clanRaid_startBossBattle`` failures), unresolved errors, and cancellation
   errors append ``start response missing battle`` when the latest successful
   start response for the slot lacks ``battle``.

The run summary combines the end response's per-defender ``result.damage``
with ``clanRaid_getInfo``'s ``userStats.damage`` / ``points`` and
``bossAttempts`` before/after.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from hw_genie.commands.asgard_shop import (
    MAESTRO_BUFF_IDS,
    OSH_BUFF_IDS,
    is_maestro_shop,
    is_osh_shop,
)
from hw_genie.core.client import (
    ApiAction,
    Emojis,
    ErrorName,
    HWAuthError,
    HWClient,
    ResponseStatus,
    _safe_int,
)
from hw_genie.core.library import LibraryInfo, id_label, load_library
from hw_genie.core.utils import format_number_with_suffix

BOSS_OSH = "osh"
BOSS_MAESTRO = "maestro"
BOSS_LABELS = {BOSS_OSH: "Osh", BOSS_MAESTRO: "Maestro"}
BOSS_CHOICES = (BOSS_OSH, BOSS_MAESTRO)

TEAM_SLOTS = (1, 2, 3, 4, 5)
TEAM_SIZE = 5

REWARD_STANDING_CLAN = "standingClan"
REWARD_STANDING_USER = "standingUser"
REWARD_TYPES = (REWARD_STANDING_CLAN, REWARD_STANDING_USER)

REWARD_KIND_STANDING = "standing"
REWARD_KIND_BOSS = "boss"
REWARD_KIND_DAMAGE = "damage"

#: ``clanRaid_farmBossDamageReward`` tiers in ascending order. The game exposes
#: the claimed tiers via ``clanRaid_getInfo.userStats.damageReward`` but not the
#: full table, so the tiers are listed here (live-verified 2026-12).
DAMAGE_REWARD_THRESHOLDS = (
    15_000,
    40_000,
    75_000,
    120_000,
    180_000,
    255_000,
    330_000,
    450_000,
    675_000,
    900_000,
    1_200_000,
    1_650_000,
    2_250_000,
    5_000_000,
    10_000_000,
)

#: Number of start/end retries for an unresolved ``endBossBattle``
#: (``afterInvalid=false/missing``) while ``bossAttempts`` confirms it was not spent.
UNRESOLVED_END_RETRIES = 2

SKIP_REASON_ALREADY_USED = "already used"
SKIP_REASON_DISABLED = "disabled"
SKIP_REASON_NO_ATTEMPTS = "no attempts left"
SKIP_REASON_CANCELLED = "cancelled"
#: Summary / single-CLI display-only fallback label for a SKIPPED enabled team
#: without a known ``skip_reason`` (never stored in ``result.skip_reason``).
SKIP_REASON_UNKNOWN = "unknown reason"
KNOWN_SKIP_REASONS = frozenset(
    {
        SKIP_REASON_ALREADY_USED,
        SKIP_REASON_DISABLED,
        SKIP_REASON_NO_ATTEMPTS,
        SKIP_REASON_CANCELLED,
    }
)
_CANCEL_UNRESOLVED_ERROR = "cancelled after unresolved end"
ALL_ENABLED_TEAMS_SKIPPED_ERROR = "all enabled teams were skipped (start NotAvailable)"

logger = logging.getLogger(__name__)


def _reward_label(kind: str, target: int | str | None) -> str:
    """Human-readable reward label used in logs and the summary."""
    if kind == REWARD_KIND_BOSS:
        return f"bossReward:{target}"
    if kind == REWARD_KIND_DAMAGE:
        return f"damageReward:{target}"
    return str(target or kind)


class AsgardRaidError(Exception):
    """Invalid team data or a failed run (auth errors stay ``HWAuthError``)."""


class AsgardRaidReadError(AsgardRaidError):
    """``clanRaid_getInfo`` could not be fetched or parsed."""


@dataclass(frozen=True)
class AsgardTeam:
    """One stored boss-battle team."""

    boss: str
    slot: int
    heroes: tuple[int, ...]
    pet: int | None
    favor: dict[int, int] = field(default_factory=dict)
    enabled: bool = True
    memo: str | None = None


@dataclass
class AsgardRaidTeamResult:
    """Outcome of one team in a run."""

    slot: int
    memo: str | None
    enabled: bool
    status: ResponseStatus
    damage: int = 0
    win: bool = False
    stars: int = 0
    replay: str | None = None
    error: str | None = None
    #: Reason shown for ``SKIPPED`` teams in a real run (disabled /
    #: no attempts left / already used / cancelled). ``cancelled=True`` or
    #: ``skip_reason=cancelled`` takes precedence and displays as cancelled
    #: (except disabled teams or ``skip_reason=disabled``, which always display
    #: as disabled); other missing, empty, or unknown reasons fall back to
    #: ``unknown reason``. Dry-run results leave it ``None``.
    skip_reason: str | None = None
    #: True when this outcome was caused by cooperative cancellation.
    cancelled: bool = False

    @property
    def is_cancelled(self) -> bool:
        """True when this enabled, non-disabled outcome reflects cooperative cancel."""
        return (
            self.enabled
            and self.skip_reason != SKIP_REASON_DISABLED
            and (self.cancelled or self.skip_reason == SKIP_REASON_CANCELLED)
        )


@dataclass
class AsgardRewardResult:
    """Single Asgard reward claim outcome (already received → skipped)."""

    kind: str
    target: int | str | None
    status: ResponseStatus
    error: str | None = None

    @property
    def label(self) -> str:
        return _reward_label(self.kind, self.target)


@dataclass(frozen=True)
class AsgardPendingRewards:
    """Boss victory / damage reward tiers detected as claim targets."""

    boss_levels: tuple[int, ...] = ()
    damage_thresholds: tuple[int, ...] = ()

    @property
    def total(self) -> int:
        return len(self.boss_levels) + len(self.damage_thresholds)

    @property
    def is_empty(self) -> bool:
        return self.total == 0


@dataclass(frozen=True)
class AsgardLoggedTeam:
    """One boss-battle team reconstructed from ``clanRaid_logBoss``."""

    slot: int
    heroes: tuple[int, ...]
    pet: int | None
    favor: dict[int, int]
    battle_id: str
    start_time: int | None
    damage: int


@dataclass
class AsgardRaidImportResult:
    """Outcome of ``asgard-raid team import-log``."""

    boss: str
    dry_run: bool
    teams: list[AsgardLoggedTeam] = field(default_factory=list)
    imported_slots: list[int] = field(default_factory=list)
    skipped_slots: list[int] = field(default_factory=list)


@dataclass
class AsgardRaidRunResult:
    """Per-account result used by the single command and ``multi`` summary."""

    boss: str | None
    dry_run: bool
    teams: list[AsgardRaidTeamResult] = field(default_factory=list)
    rewards: list[AsgardRewardResult] = field(default_factory=list)
    claim_targets: AsgardPendingRewards = field(default_factory=AsgardPendingRewards)
    attempts_before: int | None = None
    attempts_after: int | None = None
    #: Latest ``bossAttempts`` observed while verifying an unresolved end.
    #: Cleared when a later confirmed end succeeds; while set,
    #: ``_refresh_after`` uses it ahead of the ``attempts_before -
    #: attempts_spent`` fallback.
    verified_attempts: int | None = None
    damage_before: int = 0
    damage_after: int = 0
    points_before: int = 0
    points_after: int = 0
    error: str | None = None
    #: True when at least one enabled slot exists and every enabled slot was
    #: skipped by an initial NotAvailable.
    all_enabled_not_available: bool = False

    @property
    def failed_count(self) -> int:
        return sum(1 for team in self.teams if team.status == ResponseStatus.ERROR)

    @property
    def total_damage(self) -> int:
        return sum(team.damage for team in self.teams)

    @property
    def interrupted(self) -> bool:
        """True when a cooperative cancel stopped a slot, retry, or unresolved-end verification."""
        return any(team.is_cancelled for team in self.teams)


# --- validation -----------------------------------------------------------


def validate_slot(slot: Any) -> int:
    try:
        value = int(slot)
    except (TypeError, ValueError) as exc:
        raise AsgardRaidError(f"Invalid slot {slot!r}: expected 1-5.") from exc
    if value not in TEAM_SLOTS:
        raise AsgardRaidError(f"Invalid slot {slot!r}: expected 1-5.")
    return value


def validate_boss(boss: Any) -> str:
    value = str(boss or "").strip().lower()
    if value not in BOSS_CHOICES:
        raise AsgardRaidError(
            f"Invalid boss {boss!r}: expected one of {', '.join(BOSS_CHOICES)}."
        )
    return value


def parse_heroes(raw: list[int] | None) -> tuple[int, ...]:
    if raw is None:
        raise AsgardRaidError("--heroes is required (5 hero IDs).")
    try:
        heroes = [int(hero) for hero in raw]
    except (TypeError, ValueError) as exc:
        raise AsgardRaidError(f"Invalid hero ID in {raw!r}.") from exc
    if len(heroes) != TEAM_SIZE:
        raise AsgardRaidError(f"Boss team requires exactly {TEAM_SIZE} heroes (got {len(heroes)}).")
    if any(hero <= 0 for hero in heroes):
        raise AsgardRaidError("Hero IDs must be positive.")
    if len(set(heroes)) != len(heroes):
        raise AsgardRaidError("Hero IDs must be unique.")
    return tuple(heroes)


def parse_favor_args(raw: list[str] | None) -> dict[int, int]:
    """Parse repeatable ``--favor HERO=PATRON`` values (empty when omitted)."""
    if raw is None:
        return {}
    favor: dict[int, int] = {}
    for value in raw:
        text = str(value).strip()
        parts = text.split("=")
        if len(parts) != 2:
            raise AsgardRaidError(f"Invalid --favor value {value!r}; expected HERO=PATRON.")
        try:
            hero_id = int(parts[0])
            patron_id = int(parts[1])
        except ValueError as exc:
            raise AsgardRaidError(
                f"Invalid --favor value {value!r}; expected HERO=PATRON."
            ) from exc
        if hero_id <= 0 or patron_id <= 0:
            raise AsgardRaidError(f"Invalid --favor value {value!r}; IDs must be positive.")
        if hero_id in favor:
            raise AsgardRaidError(f"Duplicate --favor for hero {hero_id}.")
        favor[hero_id] = patron_id
    return favor


def validate_pet(pet: Any) -> int | None:
    if pet is None:
        return None
    try:
        value = int(pet)
    except (TypeError, ValueError) as exc:
        raise AsgardRaidError(f"Invalid pet ID {pet!r}: expected a positive integer.") from exc
    if value <= 0:
        raise AsgardRaidError(f"Invalid pet ID {pet!r}: expected a positive integer.")
    return value


def validate_team_library_ids(
    team: AsgardTeam, *, library: LibraryInfo | None = None
) -> None:
    """Library マスタに対してヒーロー・ペット・パトロンの ID を検証する。

    Library キャッシュが無い、またはヒーロー名が無い場合は警告を表示して検証を
    スキップし、オフラインのチーム保存を妨げない。``heroMaster`` / ``pet``
    カテゴリが無い場合は統合 ``hero`` マップへフォールバックする。
    """
    info = library if library is not None else load_library()
    if info is None:
        print(
            f"{Emojis.WARNING}Library cache unavailable; skipping hero/pet ID "
            "validation. Run `hw-genie library sync` to enable it."
        )
        return
    if not info.names.get("hero"):
        print(
            f"{Emojis.WARNING}Library cache contains no hero names; skipping hero/pet "
            "ID validation. Run `hw-genie library sync` to enable it."
        )
        return

    pet_ids = set(team.favor.values())
    if team.pet is not None:
        pet_ids.add(team.pet)
    missing_pet = bool(pet_ids) and not info.names.get("pet")
    missing_hero_master = not info.names.get("heroMaster")
    if missing_pet or missing_hero_master:
        if missing_pet and missing_hero_master:
            warning = (
                "Library cache lacks dedicated pet and hero master categories; "
                "using the merged hero map for those checks."
            )
        elif missing_pet:
            warning = (
                "Library cache lacks a dedicated pet category; "
                "using the merged hero map for pet/patron checks."
            )
        else:
            warning = (
                "Library cache lacks a dedicated hero master category; "
                "using the merged hero map for hero checks."
            )
        print(
            f"{Emojis.WARNING}{warning} Run `hw-genie library sync` "
            "for strict per-category validation."
        )

    unknown_heroes = sorted({h for h in team.heroes if info.name("heroMaster", h) is None})
    unknown_pets = sorted(pid for pid in pet_ids if info.name("pet", pid) is None)
    if unknown_heroes or unknown_pets:
        details: list[str] = []
        if unknown_heroes:
            details.append(f"unknown hero IDs: {unknown_heroes}")
        if unknown_pets:
            details.append(f"unknown pet/patron IDs: {unknown_pets}")
        raise AsgardRaidError(
            f"Team ID validation failed against Library master ({'; '.join(details)}). "
            "Check for typos, or run `hw-genie library sync` if the cache is outdated."
        )


def validate_team(team: AsgardTeam) -> None:
    validate_boss(team.boss)
    validate_slot(team.slot)
    if len(team.heroes) != TEAM_SIZE or len(set(team.heroes)) != len(team.heroes):
        raise AsgardRaidError(f"Boss team requires {TEAM_SIZE} unique heroes.")
    if any(hero <= 0 for hero in team.heroes):
        raise AsgardRaidError("Hero IDs must be positive.")
    if team.pet is not None and team.pet <= 0:
        raise AsgardRaidError("Pet ID must be positive.")
    unknown = sorted(set(team.favor) - set(team.heroes))
    if unknown:
        raise AsgardRaidError(
            f"Favor heroes must be part of the team: {unknown}"
        )
    if any(patron <= 0 for patron in team.favor.values()):
        raise AsgardRaidError("Patron IDs must be positive.")


# --- storage --------------------------------------------------------------


def set_asgard_raid_team(account: str, team: AsgardTeam) -> AsgardTeam:
    from hw_genie.core.session_manager import SessionManager

    validate_team(team)
    SessionManager.repo.save_asgard_raid_team(
        account,
        boss=team.boss,
        slot=team.slot,
        heroes=list(team.heroes),
        pet=team.pet,
        favor=team.favor,
        enabled=team.enabled,
        memo=team.memo,
    )
    return team


def list_asgard_raid_teams(account: str, boss: str | None = None) -> list[AsgardTeam]:
    from hw_genie.core.session_manager import SessionManager

    if boss is not None:
        boss = validate_boss(boss)
    rows = SessionManager.repo.list_asgard_raid_teams(account, boss)
    return [_team_from_row(row) for row in rows]


def remove_asgard_raid_team(account: str, boss: str, slot: int) -> None:
    from hw_genie.core.session_manager import SessionManager

    boss = validate_boss(boss)
    slot = validate_slot(slot)
    if not SessionManager.repo.delete_asgard_raid_team(account, boss=boss, slot=slot):
        raise AsgardRaidError(
            f"No {BOSS_LABELS[boss]} team registered in slot {slot} for '{account}'."
        )


def _team_from_row(row: dict[str, Any]) -> AsgardTeam:
    return AsgardTeam(
        boss=str(row["boss"]),
        slot=int(row["slot"]),
        heroes=tuple(int(hero) for hero in row.get("heroes") or []),
        pet=int(row["pet"]) if row.get("pet") is not None else None,
        favor={int(hero): int(patron) for hero, patron in (row.get("favor") or {}).items()},
        enabled=bool(row.get("enabled", True)),
        memo=row.get("memo"),
    )


def format_team(team: AsgardTeam) -> str:
    return _format_team_parts(team.heroes, team.pet, team.favor)


def _format_team_parts(
    heroes: tuple[int, ...], pet: int | None, favor: dict[int, int]
) -> str:
    hero_labels = ", ".join(id_label("hero", hero) for hero in heroes)
    parts = [f"heroes=[{hero_labels}]"]
    if pet is not None:
        parts.append(f"pet={id_label('pet', pet)}")
    if favor:
        favor_text = " ".join(
            f"{id_label('hero', hero)}={id_label('pet', patron)}"
            for hero, patron in sorted(favor.items())
        )
        parts.append(f"favor={favor_text}")
    return " ".join(parts)


def format_logged_team(team: AsgardLoggedTeam) -> str:
    return _format_team_parts(team.heroes, team.pet, team.favor)


# --- read-only helpers ----------------------------------------------------


def fetch_clan_raid_info(client: HWClient) -> dict[str, Any]:
    """Return the ``response`` dict from ``clanRaid_getInfo``."""
    try:
        res = client.call(
            {"calls": [{"name": ApiAction.CLAN_RAID_GET_INFO, "args": {}, "ident": "body"}]}
        )
    except HWAuthError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise AsgardRaidReadError(f"clanRaid_getInfo failed: {exc}") from exc
    if not res.is_success:
        raise AsgardRaidReadError(
            f"clanRaid_getInfo failed ({res.error_name or res.status.value})"
        )
    detail = res.detail if isinstance(res.detail, dict) else {}
    response = detail.get("response")
    if not isinstance(response, dict):
        raise AsgardRaidReadError(
            "clanRaid_getInfo returned unexpected response (missing 'response' dict)"
        )
    return response


def fetch_boss_log(client: HWClient) -> dict[str, Any]:
    """Return ``clanRaid_logBoss``'s ``response`` (userId → battleId → entry)."""
    try:
        res = client.call(
            {"calls": [{"name": ApiAction.CLAN_RAID_LOG_BOSS, "args": {}, "ident": "body"}]}
        )
    except HWAuthError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise AsgardRaidReadError(f"clanRaid_logBoss failed: {exc}") from exc
    if not res.is_success:
        raise AsgardRaidReadError(
            f"clanRaid_logBoss failed ({res.error_name or res.status.value})"
        )
    detail = res.detail if isinstance(res.detail, dict) else {}
    response = detail.get("response")
    if not isinstance(response, dict):
        raise AsgardRaidReadError(
            "clanRaid_logBoss returned unexpected response (missing 'response' dict)"
        )
    return response


def resolve_player_id(client: HWClient, user_id: str | None = None) -> str:
    """Resolve the game player ID used as the ``clanRaid_logBoss`` key.

    ``--user-id`` wins. Otherwise ``userGetInfo`` is called: the stored
    ``player.id`` is not part of ``SessionManager.load`` (only the auth
    ``x-auth-user-id`` is available, which is a different identifier).
    """
    if user_id is not None:
        text = str(user_id).strip()
        if not text.isdigit() or int(text) <= 0:
            raise AsgardRaidError(
                f"Invalid --user-id {user_id!r}: a numeric player ID is required."
            )
        return text

    try:
        res = client.user_get_info()
    except HWAuthError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise AsgardRaidReadError(f"userGetInfo failed: {exc}") from exc
    if not res.is_success:
        raise AsgardRaidReadError(
            f"userGetInfo failed ({res.error_name or res.status.value})"
        )
    detail = res.detail if isinstance(res.detail, dict) else {}
    response = detail.get("response")
    if not isinstance(response, dict):
        raise AsgardRaidReadError(
            "userGetInfo returned unexpected response (missing 'response' dict)"
        )
    resolved = str(response.get("id") or "").strip()
    if not resolved.isdigit() or int(resolved) <= 0:
        raise AsgardRaidError(
            "Could not resolve the game player ID; pass --user-id explicitly."
        )
    return resolved


def detect_boss(response: dict[str, Any]) -> str | None:
    """Detect the current boss from the shop (or active buffs) signature.

    ``shop`` is the primary source. When every slot has been bought (or the
    response omits the shop), the active ``buffs`` map still carries the
    week's buff IDs, so it is used as a fallback.
    """
    shop = response.get("shop")
    if isinstance(shop, dict) and shop:
        if is_osh_shop(shop):
            return BOSS_OSH
        if is_maestro_shop(shop):
            return BOSS_MAESTRO

    buffs = response.get("buffs")
    if isinstance(buffs, dict) and buffs:
        known = _source_buff_ids(buffs) & (OSH_BUFF_IDS | MAESTRO_BUFF_IDS)
        pseudo_shop = {
            str(index): {"buffId": buff_id}
            for index, buff_id in enumerate(sorted(known))
        }
        if is_osh_shop(pseudo_shop):
            return BOSS_OSH
        if is_maestro_shop(pseudo_shop):
            return BOSS_MAESTRO
    return None


def _source_buff_ids(source: dict[str, Any]) -> set[int]:
    """Collect buff IDs from a ``shop`` (``buffId``) or ``buffs`` (``id``) map."""
    ids: set[int] = set()
    for key, value in source.items():
        raw = value.get("buffId", value.get("id", key)) if isinstance(value, dict) else key
        parsed = _optional_int(raw)
        if parsed is not None:
            ids.add(parsed)
    return ids


def _optional_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _user_damage(response: dict[str, Any]) -> int:
    stats = response.get("userStats")
    if not isinstance(stats, dict):
        return 0
    return _safe_int(stats.get("damage"))


def _user_points(response: dict[str, Any]) -> int:
    stats = response.get("userStats")
    if not isinstance(stats, dict):
        return 0
    return _safe_int(stats.get("points"))


def _int_key_set(mapping: Any, label: str) -> set[int]:
    """Return the integer keys of a JSON map (string or int keys)."""
    if not isinstance(mapping, dict):
        return set()
    keys: set[int] = set()
    for key in mapping:
        value = _optional_int(key)
        if value is None:
            logger.warning(
                "clanRaid_getInfo %s has non-numeric key %r; ignoring it",
                label,
                key,
            )
            continue
        keys.add(value)
    return keys


def _field_present(response: dict[str, Any], section: str, key: str) -> bool:
    container = response.get(section)
    return isinstance(container, dict) and key in container


def _map_field(response: dict[str, Any], section: str, key: str) -> dict | None:
    """Return a nested map, warning when it is present but malformed.

    The live API uses an empty list (``[]``) for "nothing claimed yet" and a
    map once rewards exist, so an empty list is normalized to an empty map.
    """
    container = response.get(section)
    if not isinstance(container, dict):
        if container is not None:
            logger.warning(
                "clanRaid_getInfo %s is not a map (%s); ignoring reward state",
                section,
                type(container).__name__,
            )
        return None
    if key not in container:
        return None
    value = container[key]
    if isinstance(value, list) and not value:
        return {}
    if not isinstance(value, dict):
        logger.warning(
            "clanRaid_getInfo %s.%s is not a map or empty list (%s); "
            "ignoring reward state",
            section,
            key,
            type(value).__name__,
        )
        return None
    return value


def detect_pending_rewards(response: dict[str, Any]) -> AsgardPendingRewards:
    """Return the boss victory / damage reward tiers available to claim.

    ``clanRaid_getInfo`` is the read side: ``stats.bossKilled`` lists the boss
    levels already defeated and ``userStats.bossReward`` / ``damageReward``
    list the reward tiers already received. A tier is pending when it is
    available but absent from the claimed map (the value itself may be empty).
    """
    boss_killed = _map_field(response, "stats", "bossKilled")
    boss_reward_map = _map_field(response, "userStats", "bossReward")
    damage_reward_map = _map_field(response, "userStats", "damageReward")
    boss_killed_present = _field_present(response, "stats", "bossKilled")
    boss_reward_present = _field_present(response, "userStats", "bossReward")
    if boss_killed_present and not boss_reward_present:
        logger.warning(
            "clanRaid_getInfo stats.bossKilled is present but userStats.bossReward "
            "is missing; boss victory reward state is unknown"
        )
    elif boss_reward_present and not boss_killed_present:
        logger.warning(
            "clanRaid_getInfo userStats.bossReward is present but stats.bossKilled "
            "is missing; boss victory reward state is unknown"
        )
    user_stats_raw = response.get("userStats")
    user_stats = user_stats_raw if isinstance(user_stats_raw, dict) else {}
    damage_raw = user_stats.get("damage")
    damage_present = "damage" in user_stats
    damage_reward_present = _field_present(response, "userStats", "damageReward")
    if damage_present and not damage_reward_present:
        logger.warning(
            "clanRaid_getInfo userStats.damage is present but userStats.damageReward "
            "is missing; damage reward state is unknown"
        )
    elif damage_reward_present and not damage_present:
        logger.warning(
            "clanRaid_getInfo userStats.damageReward is present but userStats.damage "
            "is missing; damage reward state is unknown"
        )
    parsed_damage = _optional_int(damage_raw)
    if parsed_damage is None:
        if damage_raw is not None:
            logger.warning(
                "clanRaid_getInfo userStats.damage is not numeric (%r); "
                "damage rewards cannot be detected",
                damage_raw,
            )
        total_damage = 0
    else:
        total_damage = parsed_damage

    defeated_levels: set[int] = set()
    for level, count in (boss_killed or {}).items():
        parsed_level = _optional_int(level)
        if parsed_level is None:
            logger.warning(
                "clanRaid_getInfo stats.bossKilled has non-numeric level %r; "
                "ignoring it",
                level,
            )
            continue
        parsed_count = _optional_int(count)
        if parsed_count is None:
            logger.warning(
                "clanRaid_getInfo stats.bossKilled[%r] is not numeric (%r); "
                "skipping that level",
                level,
                count,
            )
            continue
        if parsed_count > 0:
            defeated_levels.add(parsed_level)

    boss_known = boss_killed is not None and boss_reward_map is not None
    damage_known = (
        damage_raw is not None
        and parsed_damage is not None
        and damage_reward_map is not None
    )
    claimed_boss = _int_key_set(boss_reward_map, "userStats.bossReward")
    claimed_damage = _int_key_set(damage_reward_map, "userStats.damageReward")

    return AsgardPendingRewards(
        boss_levels=(
            tuple(sorted(defeated_levels - claimed_boss)) if boss_known else ()
        ),
        damage_thresholds=(
            tuple(
                threshold
                for threshold in DAMAGE_REWARD_THRESHOLDS
                if threshold <= total_damage and threshold not in claimed_damage
            )
            if damage_known
            else ()
        ),
    )


def _claim_reward(
    client: HWClient,
    action: ApiAction,
    args: dict[str, Any],
    *,
    kind: str,
    target: int | str | None,
) -> AsgardRewardResult:
    """Claim one reward; non-auth failures are recorded as ``SKIPPED``."""
    label = _reward_label(kind, target)
    client.sleep()
    payload = {
        "calls": [
            {"name": action, "args": args, "context": {"actionTs": 0}, "ident": "body"}
        ]
    }
    try:
        res = client.call(payload, max_retries=0)
    except HWAuthError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("%s failed: %s", label, exc)
        return AsgardRewardResult(kind, target, ResponseStatus.SKIPPED, str(exc))
    if res.is_success:
        return AsgardRewardResult(kind, target, ResponseStatus.SUCCESS)
    error = res.error_name or res.status.value
    logger.info("%s skipped: %s", label, error)
    return AsgardRewardResult(kind, target, ResponseStatus.SKIPPED, error)


def claim_pending_rewards(
    client: HWClient, pending: AsgardPendingRewards
) -> list[AsgardRewardResult]:
    """Claim every pending boss victory / damage reward for this week."""
    results: list[AsgardRewardResult] = []
    for level in pending.boss_levels:
        results.append(
            _claim_reward(
                client,
                ApiAction.CLAN_RAID_FARM_BOSS_REWARD,
                {"level": level},
                kind=REWARD_KIND_BOSS,
                target=level,
            )
        )
    for threshold in pending.damage_thresholds:
        results.append(
            _claim_reward(
                client,
                ApiAction.CLAN_RAID_FARM_BOSS_DAMAGE_REWARD,
                {"damage": threshold},
                kind=REWARD_KIND_DAMAGE,
                target=threshold,
            )
        )
    return results


def parse_end_detail(detail: Any) -> tuple[int, bool, int, str | None, bool]:
    """Parse ``clanRaid_endBossBattle`` into ``(damage, win, stars, replay, after_invalid)``.

    ``after_invalid`` mirrors ``result.afterInvalid``: the server only marks the
    battle as auto-simulated when it rejected the (empty) client ``progress``.
    A missing / false value means the battle is unconfirmed and the run retries
    or reports an error based on ``bossAttempts``.
    """
    response = detail.get("response") if isinstance(detail, dict) else {}
    if not isinstance(response, dict):
        response = {}
    result_raw = response.get("result")
    result = result_raw if isinstance(result_raw, dict) else {}
    damage_map = result.get("damage")
    if not isinstance(damage_map, dict):
        damage_map = response.get("damage")
    damage = (
        sum(_safe_int(value) for value in damage_map.values())
        if isinstance(damage_map, dict)
        else 0
    )
    replay_raw = response.get("replay")
    replay = str(replay_raw) if replay_raw is not None else None
    return (
        damage,
        bool(result.get("win")),
        _safe_int(result.get("stars")),
        replay,
        bool(result.get("afterInvalid")),
    )


def _start_battle_present(detail: Any) -> bool:
    """Return True when a start response carries a non-empty ``battle`` dict.

    Missing ``battle``, an empty dict, and non-dict values count as missing.
    """
    response = detail.get("response") if isinstance(detail, dict) else None
    if not isinstance(response, dict):
        return False
    battle = response.get("battle")
    return isinstance(battle, dict) and bool(battle)


def _fetch_boss_attempts(client: HWClient, *, slot: int) -> int | None:
    """Read ``bossAttempts`` to verify whether an unresolved battle was spent."""
    try:
        info = fetch_clan_raid_info(client)
    except HWAuthError:
        raise
    except AsgardRaidError as exc:
        logger.warning(
            "asgard-raid slot %s: could not verify bossAttempts after "
            "unresolved end: %s",
            slot,
            exc,
        )
        return None
    return _optional_int(info.get("bossAttempts"))


def _has_next_enabled_start(
    teams: list[AsgardTeam],
    team_index: int,
    *,
    attempts_before: int | None,
    spent_attempts: int,
) -> bool:
    """True when another enabled team remains and attempts are not known to be exhausted."""
    return (
        (attempts_before is None or attempts_before - spent_attempts > 0)
        and any(later.enabled for later in teams[team_index + 1 :])
    )


def _unresolved_error_result(
    team: AsgardTeam,
    result: AsgardRaidRunResult,
    *,
    detail: str,
    started_with_battle: bool,
) -> AsgardRaidTeamResult:
    """Record and return an unresolved-end error for ``team``."""
    message = (
        "end not auto-simulated "
        f"({_append_missing_battle_suffix(detail, started_with_battle)})"
    )
    print(f"{Emojis.ERROR}slot {team.slot}: {message}.")
    logger.warning("asgard-raid slot %s: %s", team.slot, message)
    result.error = f"slot {team.slot}: {message}"
    return _team_result(team, ResponseStatus.ERROR, error=message)


def _verify_unresolved_end(
    client: HWClient,
    team: AsgardTeam,
    result: AsgardRaidRunResult,
    *,
    expected_attempts: int | None,
    attempt_index: int,
    started_with_battle: bool,
) -> AsgardRaidTeamResult | None:
    """Verify or cancel an unresolved end.

    Side effects: when ``expected_attempts`` is known, sleeps before
    verification, checks for cooperative cancellation again, and calls
    ``clanRaid_getInfo`` to read ``bossAttempts`` (updating
    ``result.verified_attempts`` when present). Prints a retry warning when
    the attempt was not consumed and retries remain. On cancellation or a
    terminal verification failure, records the error on ``result`` and
    returns the corresponding ``AsgardRaidTeamResult``.

    Returns ``None`` only after the verification RPC has run and the attempt
    is confirmed not consumed with retries left, meaning the caller should
    retry the same slot.
    """
    cancel_result = _cancelled_unresolved_result(
        team, result, started_with_battle=started_with_battle
    )
    if cancel_result is not None:
        return cancel_result
    attempts_now: int | None = None
    if expected_attempts is not None:
        # Space end -> verification getInfo. Initial getInfo -> start
        # and verification -> retry start intentionally have no sleep.
        client.sleep()
        cancel_result = _cancelled_unresolved_result(
            team, result, started_with_battle=started_with_battle
        )
        if cancel_result is not None:
            return cancel_result
        attempts_now = _fetch_boss_attempts(client, slot=team.slot)
        if attempts_now is not None:
            result.verified_attempts = attempts_now
    if expected_attempts is None:
        detail_text = "bossAttempts before run unknown"
    elif attempts_now is None:
        detail_text = "bossAttempts could not be verified"
    elif attempts_now == expected_attempts:
        if attempt_index < UNRESOLVED_END_RETRIES:
            cancel_result = _cancelled_unresolved_result(
                team, result, started_with_battle=started_with_battle
            )
            if cancel_result is not None:
                return cancel_result
            print(
                f"{Emojis.WARNING}slot {team.slot}: end was not "
                f"auto-simulated (attempt not consumed); retrying "
                f"({attempt_index + 1}/{UNRESOLVED_END_RETRIES})..."
            )
            cancel_result = _cancelled_unresolved_result(
                team, result, started_with_battle=started_with_battle
            )
            if cancel_result is not None:
                return cancel_result
            return None
        detail_text = "retries exhausted"
    elif attempts_now < expected_attempts:
        detail_text = "attempt consumed"
    else:
        detail_text = (
            f"bossAttempts={attempts_now}, expected={expected_attempts}"
        )
    cancel_result = _cancelled_unresolved_result(
        team,
        result,
        started_with_battle=started_with_battle,
        detail=detail_text,
    )
    if cancel_result is not None:
        return cancel_result
    return _unresolved_error_result(
        team,
        result,
        detail=detail_text,
        started_with_battle=started_with_battle,
    )


def _run_slot(
    client: HWClient,
    team: AsgardTeam,
    result: AsgardRaidRunResult,
    *,
    teams: list[AsgardTeam],
    team_index: int,
    expected_attempts: int | None,
    spent_attempts: int,
) -> tuple[AsgardRaidTeamResult, int, bool]:
    """Run one enabled slot through start/end and unresolved retries.

    Returns ``(team_result, spent_attempts, stop_after_team)``;
    ``result.error`` is updated on slot errors and ``result.verified_attempts``
    is updated by unresolved-end verification. A ``None`` result from
    ``_verify_unresolved_end`` re-enters the loop to retry the same slot.
    """
    team_result: AsgardRaidTeamResult | None = None
    stop_after_team = False
    started_with_battle = True
    for attempt_index in range(UNRESOLVED_END_RETRIES + 1):
        # Re-check before every start (including the first) so a cancel set
        # after the outer slot-loop check never sends start/end.
        cancel_result = _cancelled_skip_result(
            team, retry=bool(attempt_index)
        )
        if cancel_result is not None:
            team_result = cancel_result
            stop_after_team = True
            break
        print(
            f"{Emojis.STEP}slot {team.slot}: starting boss battle "
            f"({format_team(team)})..."
        )
        start_res = client.call(_start_payload(team), max_retries=0)
        if not start_res.is_success:
            error = start_res.error_name or start_res.status.value
            if attempt_index > 0:
                detail = (
                    "retry start NotAvailable"
                    if error == ErrorName.NOT_AVAILABLE.value
                    else f"retry start failed: {error}"
                )
                team_result = _unresolved_error_result(
                    team,
                    result,
                    detail=detail,
                    started_with_battle=started_with_battle,
                )
                stop_after_team = True
                break
            if error == ErrorName.NOT_AVAILABLE.value:
                print(
                    f"{Emojis.INFO}slot {team.slot}: start unavailable "
                    "(NotAvailable); skipping."
                )
                team_result = _team_result(
                    team,
                    ResponseStatus.SKIPPED,
                    skip_reason=SKIP_REASON_ALREADY_USED,
                )
                if _has_next_enabled_start(
                    teams,
                    team_index,
                    attempts_before=result.attempts_before,
                    spent_attempts=spent_attempts,
                ):
                    _sleep_before_next_start(client)
                break
            print(f"{Emojis.ERROR}slot {team.slot}: start failed ({error}).")
            team_result = _team_result(
                team, ResponseStatus.ERROR, error=f"start failed: {error}"
            )
            result.error = f"start failed for slot {team.slot}: {error}"
            stop_after_team = True
            break

        # Missing battle detail is a user-visible warning; the end
        # response's afterInvalid starts unresolved handling and
        # bossAttempts verification decides whether to retry.
        started_with_battle = _start_battle_present(start_res.detail)
        if not started_with_battle:
            print(
                f"{Emojis.WARNING}slot {team.slot}: start response missing "
                "battle; continuing with the end call."
            )
            logger.warning(
                "asgard-raid slot %s: start response missing battle",
                team.slot,
            )

        # Once start succeeds, always send end even if a cancel was requested
        # (do not leave an unresolved battle behind).
        end_res = client.call(_end_payload(), max_retries=0)
        if not end_res.is_success:
            error = _append_missing_battle_suffix(
                end_res.error_name or end_res.status.value,
                started_with_battle,
            )
            print(
                f"{Emojis.WARNING}slot {team.slot}: start accepted but end failed "
                f"({error}); stopping."
            )
            team_result = _team_result(
                team, ResponseStatus.ERROR, error=f"end failed: {error}"
            )
            result.error = f"end failed for slot {team.slot}: {error}"
            stop_after_team = True
            break

        damage, win, stars, replay, after_invalid = parse_end_detail(end_res.detail)
        if after_invalid:
            spent_attempts += 1
            result.verified_attempts = None
            print(
                f"{Emojis.SUCCESS}slot {team.slot}: damage="
                f"{format_number_with_suffix(damage)} win={win} stars={stars}"
                + (f" replay={replay}" if replay else "")
            )
            team_result = _team_result(
                team,
                ResponseStatus.SUCCESS,
                damage=damage,
                win=win,
                stars=stars,
                replay=replay,
            )
            break

        # afterInvalid=false / missing means the battle is not
        # confirmed (no damage / log, and live attempts normally do not
        # decrease; below the expected remaining count is consumed/error).
        team_result = _verify_unresolved_end(
            client,
            team,
            result,
            expected_attempts=expected_attempts,
            attempt_index=attempt_index,
            started_with_battle=started_with_battle,
        )
        if team_result is None:
            continue
        stop_after_team = True
        break

    if team_result is None:
        raise AsgardRaidError(
            f"slot {team.slot}: retry loop exited without a result"
        )
    return team_result, spent_attempts, stop_after_team


# --- run ------------------------------------------------------------------


def parse_logged_teams(
    log: dict[str, Any], user_id: str, *, limit: int | None = None, latest: bool = False
) -> list[AsgardLoggedTeam]:
    """Reconstruct teams from ``clanRaid_logBoss`` in attack order (slots 1..N).

    Each battle's ``attackers`` map contains ``type="hero"`` units and one
    ``type="pet"`` unit. A hero's ``favorPetId`` is the patron used for favor
    (``petId`` is used when ``favorPetId`` is missing/0). Battles with anything
    other than exactly five unique heroes are skipped with a warning. More than
    ``limit`` battles is an error (slot mapping would be ambiguous) unless
    ``latest`` is set, in which case the most recent ``limit`` battles are used.
    """
    if limit is None:
        limit = len(TEAM_SLOTS)
    entries = log.get(str(user_id))
    if not isinstance(entries, dict) or not entries:
        raise AsgardRaidError(f"No boss battle logs found for player {user_id}.")

    parsed: list[tuple[tuple[int, int], AsgardLoggedTeam]] = []
    for key, entry in entries.items():
        if not isinstance(entry, dict):
            continue
        attackers = entry.get("attackers")
        if not isinstance(attackers, dict):
            continue

        heroes: list[int] = []
        favor: dict[int, int] = {}
        pet: int | None = None
        for attacker_key, unit in attackers.items():
            if not isinstance(unit, dict):
                continue
            unit_id = _optional_int(unit.get("id", attacker_key))
            if unit_id is None or unit_id <= 0:
                continue
            unit_type = str(unit.get("type") or "").lower()
            if unit_type == "pet":
                pet = unit_id
                continue
            if unit_type != "hero":
                continue
            heroes.append(unit_id)
            patron = _optional_int(unit.get("favorPetId"))
            if patron is None or patron <= 0:
                patron = _optional_int(unit.get("petId"))
            if patron is not None and patron > 0:
                favor[unit_id] = patron

        if len(heroes) != TEAM_SIZE or len(set(heroes)) != len(heroes):
            logger.warning(
                "Skipping battle %s for player %s: expected %d unique heroes, got %d",
                key,
                user_id,
                TEAM_SIZE,
                len(heroes),
            )
            continue

        result_raw = entry.get("result")
        result = result_raw if isinstance(result_raw, dict) else {}
        damage_raw = result.get("damage")
        damage_map = damage_raw if isinstance(damage_raw, dict) else {}
        damage = sum(_safe_int(value) for value in damage_map.values())
        start_time = _optional_int(entry.get("startTime"))
        battle_id = str(entry.get("id") or key)
        sort_key = (start_time or 0, _optional_int(battle_id) or 0)
        parsed.append(
            (
                sort_key,
                AsgardLoggedTeam(
                    slot=0,
                    heroes=tuple(heroes),
                    pet=pet,
                    favor=favor,
                    battle_id=battle_id,
                    start_time=start_time,
                    damage=damage,
                ),
            )
        )

    if not parsed:
        raise AsgardRaidError(
            f"No complete {TEAM_SIZE}-hero boss battles found for player {user_id}."
        )
    parsed.sort(key=lambda item: item[0])
    if len(parsed) > limit:
        if not latest:
            raise AsgardRaidError(
                f"Found {len(parsed)} boss battles for player {user_id}; "
                f"cannot map more than {limit} battles to slots 1-{limit}. "
                "Refusing to guess (use --latest to take the most recent 5)."
            )
        parsed = parsed[-limit:]

    teams: list[AsgardLoggedTeam] = []
    for slot, (_, team) in enumerate(parsed, 1):
        teams.append(
            AsgardLoggedTeam(
                slot=slot,
                heroes=team.heroes,
                pet=team.pet,
                favor=team.favor,
                battle_id=team.battle_id,
                start_time=team.start_time,
                damage=team.damage,
            )
        )
    return teams


def import_teams_from_log(
    client: HWClient,
    *,
    account_alias: str,
    boss: str | None = None,
    user_id: str | None = None,
    overwrite: bool = False,
    dry_run: bool = False,
    latest: bool = False,
) -> AsgardRaidImportResult:
    """Register teams reconstructed from ``clanRaid_logBoss``.

    When ``boss`` is omitted, the current week's boss is auto-detected from
    ``clanRaid_getInfo``; an error is raised before the battle log is read if
    it cannot be detected. Existing slots are left untouched unless
    ``overwrite`` is set, and overwriting preserves ``enabled`` / ``memo``
    because the battle log carries no such metadata. With more than five
    battles in the log, ``latest`` selects the five most recent ones instead
    of erroring.
    """
    if not account_alias:
        raise AsgardRaidError("account alias is required")
    if boss is None:
        info = fetch_clan_raid_info(client)
        detected = detect_boss(info)
        if detected is None:
            raise AsgardRaidError(
                "Could not auto-detect the current Asgard boss from clanRaid_getInfo. "
                "Specify --boss osh or --boss maestro."
            )
        boss = detected
        print(
            f"{Emojis.INFO}Auto-detected current Asgard boss: "
            f"{boss} ({BOSS_LABELS[boss]})."
        )
    else:
        boss = validate_boss(boss)
    player_id = resolve_player_id(client, user_id)
    log = fetch_boss_log(client)
    logged = parse_logged_teams(log, player_id, latest=latest)
    existing = {
        team.slot: team for team in list_asgard_raid_teams(account_alias, boss)
    }
    result = AsgardRaidImportResult(boss=boss, dry_run=dry_run, teams=logged)

    print(
        f"\n{Emojis.STEP}Asgard raid import-log ({BOSS_LABELS[boss]}) for "
        f"'{account_alias}' (player {player_id})"
    )
    for team in logged:
        current = existing.get(team.slot)
        if current is None:
            action = "import"
        elif overwrite:
            action = "overwrite"
        else:
            action = "skip (already registered)"
        damage = (
            f" damage={format_number_with_suffix(team.damage)}" if team.damage else ""
        )
        print(f"  slot {team.slot}: {action} {format_logged_team(team)}{damage}")

    if dry_run:
        print(f"{Emojis.INFO}Dry-run: no teams were written.")
        return result

    for team in logged:
        current = existing.get(team.slot)
        if current is not None and not overwrite:
            result.skipped_slots.append(team.slot)
            continue
        set_asgard_raid_team(
            account_alias,
            AsgardTeam(
                boss=boss,
                slot=team.slot,
                heroes=team.heroes,
                pet=team.pet,
                favor=team.favor,
                enabled=current.enabled if current is not None else True,
                memo=current.memo if current is not None else None,
            ),
        )
        result.imported_slots.append(team.slot)

    print(
        f"{Emojis.SUCCESS}Imported slots: {result.imported_slots or '-'}; "
        f"skipped existing: {result.skipped_slots or '-'}"
    )
    return result


def claim_rating_rewards(client: HWClient) -> list[AsgardRewardResult]:
    """Claim the weekly guild (standingClan) and personal (standingUser) rewards.

    The reward can be claimed once per week. Any non-auth failure (already
    received, not available, transport error) is recorded as ``SKIPPED`` so the
    raid run itself still succeeds; auth errors propagate.
    """
    return [
        _claim_reward(
            client,
            ApiAction.CLAN_RAID_FARM_RATING_REWARD,
            {"type": reward_type},
            kind=REWARD_KIND_STANDING,
            target=reward_type,
        )
        for reward_type in REWARD_TYPES
    ]


def _start_payload(team: AsgardTeam) -> dict[str, Any]:
    args: dict[str, Any] = {
        "heroes": list(team.heroes),
        "favor": {str(hero): patron for hero, patron in team.favor.items()},
    }
    if team.pet is not None:
        args["pet"] = team.pet
    return {
        "calls": [
            {
                "name": ApiAction.CLAN_RAID_START_BOSS_BATTLE,
                "args": args,
                "context": {"actionTs": 0},
                "ident": "body",
            }
        ]
    }


def _end_payload() -> dict[str, Any]:
    return {
        "calls": [
            {
                "name": ApiAction.CLAN_RAID_END_BOSS_BATTLE,
                "args": {"result": {"win": False, "stars": 0}, "progress": []},
                "context": {"actionTs": 0},
                "ident": "body",
            }
        ]
    }


def _team_result(
    team: AsgardTeam,
    status: ResponseStatus,
    *,
    damage: int = 0,
    win: bool = False,
    stars: int = 0,
    replay: str | None = None,
    error: str | None = None,
    skip_reason: str | None = None,
    cancelled: bool = False,
) -> AsgardRaidTeamResult:
    return AsgardRaidTeamResult(
        slot=team.slot,
        memo=team.memo,
        enabled=team.enabled,
        status=status,
        damage=damage,
        win=win,
        stars=stars,
        replay=replay,
        error=error,
        skip_reason=skip_reason,
        cancelled=cancelled,
    )


def _is_cancelled() -> bool:
    """Return whether a cooperative user cancel has been requested."""
    from hw_genie.runner import is_cancelled

    return bool(is_cancelled())


def _cancelled_skip_result(
    team: AsgardTeam, *, retry: bool
) -> AsgardRaidTeamResult | None:
    """Return a ``SKIPPED (cancelled)`` result when a cancel is requested.

    Side effect: prints a cancellation message when returning a result.
    """
    if not _is_cancelled():
        return None
    retry_suffix = " retry" if retry else ""
    print(f"{Emojis.INFO}cancelled; stopping before slot {team.slot}{retry_suffix}.")
    return _team_result(
        team,
        ResponseStatus.SKIPPED,
        skip_reason=SKIP_REASON_CANCELLED,
        cancelled=True,
    )


def _append_missing_battle_suffix(detail: str, started_with_battle: bool) -> str:
    """Append the missing-battle detail suffix when the start lacked ``battle``."""
    if started_with_battle:
        return detail
    return f"{detail}; start response missing battle"


def _cancelled_unresolved_result(
    team: AsgardTeam,
    result: AsgardRaidRunResult,
    *,
    started_with_battle: bool,
    detail: str | None = None,
) -> AsgardRaidTeamResult | None:
    """Return an unresolved-end cancel error when a cancel is requested.

    Side effects: prints a cancellation message and sets ``result.error``
    when returning a result.
    """
    if not _is_cancelled():
        return None
    print(f"{Emojis.INFO}cancelled; stopping after unresolved slot {team.slot}.")
    base_error = (
        f"{_CANCEL_UNRESOLVED_ERROR} ({detail})"
        if detail is not None
        else _CANCEL_UNRESOLVED_ERROR
    )
    error = _append_missing_battle_suffix(base_error, started_with_battle)
    logger.warning("asgard-raid slot %s: %s", team.slot, error)
    result.error = f"slot {team.slot}: {error}"
    return _team_result(
        team,
        ResponseStatus.ERROR,
        error=error,
        cancelled=True,
    )


def _sleep_before_next_start(client: HWClient) -> None:
    """Sleep before the next slot start unless a cancel was requested."""
    if not _is_cancelled():
        client.sleep()


def _print_pending_rewards(pending: AsgardPendingRewards) -> None:
    """Show unclaimed boss victory / damage rewards in a dry-run plan."""
    boss = ", ".join(str(level) for level in pending.boss_levels) or "none"
    damage = ", ".join(str(value) for value in pending.damage_thresholds) or "none"
    print(f"  unclaimed boss rewards (level): {boss}")
    print(f"  unclaimed damage rewards (damage): {damage}")
    print(f"{Emojis.INFO}Dry-run: these rewards are not claimed.")


def _print_plan(
    account: str,
    boss: str,
    teams: list[AsgardTeam],
    attempts: int | None,
    pending: AsgardPendingRewards,
) -> None:
    label = BOSS_LABELS[boss]
    attempts_text = "-" if attempts is None else str(attempts)
    print(f"\n{Emojis.STEP}Asgard raid plan ({label}) for '{account}' — boss attempts: {attempts_text}")
    for team in teams:
        state = "enabled" if team.enabled else "disabled"
        memo = f" memo={team.memo}" if team.memo else ""
        print(f"  slot {team.slot} [{state}] {format_team(team)}{memo}")
    print(f"  weekly rewards: {', '.join(REWARD_TYPES)} (claimed at the end of a real run)")
    _print_pending_rewards(pending)


def _print_claim_group(label: str, items: list[AsgardRewardResult]) -> None:
    if not items:
        print(f"  {label}: none pending")
        return
    claimed = sum(1 for item in items if item.status == ResponseStatus.SUCCESS)
    skipped = [item for item in items if item.status != ResponseStatus.SUCCESS]
    detail = f"{claimed} claimed"
    if skipped:
        detail += f", {len(skipped)} skipped"
    print(f"  {label}: {detail}")
    for item in skipped:
        print(f"    {item.label}: skipped ({item.error})")


def _print_summary(account: str, result: AsgardRaidRunResult) -> None:
    label = BOSS_LABELS.get(result.boss or "", result.boss or "-")
    print(f"\n{Emojis.FINISH}Asgard raid ({label}) for '{account}'")
    for team in result.teams:
        if team.status == ResponseStatus.SKIPPED:
            if not team.enabled or team.skip_reason == SKIP_REASON_DISABLED:
                reason = SKIP_REASON_DISABLED
            elif team.is_cancelled:
                reason = SKIP_REASON_CANCELLED
            else:
                raw_reason = team.skip_reason
                reason = (
                    raw_reason
                    if raw_reason and raw_reason in KNOWN_SKIP_REASONS
                    else SKIP_REASON_UNKNOWN
                )
            print(f"  slot {team.slot}: skipped ({reason})")
            continue
        memo = f" memo={team.memo}" if team.memo else ""
        if team.status == ResponseStatus.SUCCESS:
            replay = f" replay={team.replay}" if team.replay else ""
            print(
                f"  slot {team.slot}: damage={format_number_with_suffix(team.damage)} "
                f"win={team.win} stars={team.stars}{replay}{memo}"
            )
        else:
            print(f"  slot {team.slot}: ERROR {team.error}{memo}")
    _print_claim_group(
        "weekly ranking rewards",
        [reward for reward in result.rewards if reward.kind == REWARD_KIND_STANDING],
    )
    _print_claim_group(
        "boss victory rewards",
        [reward for reward in result.rewards if reward.kind == REWARD_KIND_BOSS],
    )
    _print_claim_group(
        "boss damage rewards",
        [reward for reward in result.rewards if reward.kind == REWARD_KIND_DAMAGE],
    )
    print(f"  Total battle damage: {format_number_with_suffix(result.total_damage)}")
    if result.attempts_before is not None or result.attempts_after is not None:
        before = "-" if result.attempts_before is None else result.attempts_before
        after = "-" if result.attempts_after is None else result.attempts_after
        print(f"  Boss attempts: {before} -> {after}")
    print(
        "  Score (account damage): "
        f"{format_number_with_suffix(result.damage_before)} -> "
        f"{format_number_with_suffix(result.damage_after)}"
    )
    print(f"  Score (points): {result.points_before} -> {result.points_after}")
    logger.info(
        "asgard-raid score (%s): damage %d -> %d, points %d -> %d, "
        "bossAttempts %s -> %s, rewards %s",
        account,
        result.damage_before,
        result.damage_after,
        result.points_before,
        result.points_after,
        result.attempts_before,
        result.attempts_after,
        ", ".join(
            f"{reward.label}={reward.status.value}" for reward in result.rewards
        )
        or "none",
    )


def _refresh_after(
    client: HWClient, result: AsgardRaidRunResult, attempts_spent: int
) -> dict[str, Any]:
    """Refresh the post-run score / attempts and return the fresh info.

    Fields missing from the refreshed response fall back to the latest verified
    ``bossAttempts`` when available, otherwise local estimates
    (``before - attempts_spent`` / ``before + total_damage``) instead of 0, so
    a partial ``clanRaid_getInfo`` never wipes the displayed score. The caller
    also uses the returned response to decide which boss victory / damage
    rewards are still unclaimed after the battles.
    """
    try:
        after = fetch_clan_raid_info(client)
    except HWAuthError:
        raise
    except AsgardRaidError as exc:
        print(f"{Emojis.WARNING}Could not refresh raid info: {exc}")
        after = {}
    attempts_after = _optional_int(after.get("bossAttempts")) if after else None
    if attempts_after is None:
        if result.verified_attempts is not None:
            attempts_after = result.verified_attempts
        elif result.attempts_before is not None:
            attempts_after = result.attempts_before - attempts_spent
    result.attempts_after = attempts_after
    stats = after.get("userStats") if isinstance(after.get("userStats"), dict) else {}
    damage_after = _optional_int(stats.get("damage")) if stats else None
    points_after = _optional_int(stats.get("points")) if stats else None
    result.damage_after = (
        damage_after
        if damage_after is not None
        else result.damage_before + result.total_damage
    )
    result.points_after = (
        points_after if points_after is not None else result.points_before
    )
    return after


def _claim_boss_rewards_after(
    client: HWClient, info: dict[str, Any], result: AsgardRaidRunResult
) -> None:
    """Claim boss victory / damage rewards detected before and after the run.

    The fresh ``clanRaid_getInfo`` is authoritative for new boss kills, but a
    failed or partial refresh must not discard targets already found in the
    pre-run read. The union is safe: rewards already received return a normal
    "already claimed" error and are recorded as skipped.
    """
    refreshed = detect_pending_rewards(info)
    pending = AsgardPendingRewards(
        boss_levels=tuple(
            sorted(set(result.claim_targets.boss_levels) | set(refreshed.boss_levels))
        ),
        damage_thresholds=tuple(
            sorted(
                set(result.claim_targets.damage_thresholds)
                | set(refreshed.damage_thresholds)
            )
        ),
    )
    result.claim_targets = pending
    if pending.is_empty:
        return
    print(
        f"{Emojis.STEP}Claiming {pending.total} Asgard reward(s): "
        f"{len(pending.boss_levels)} boss victory, "
        f"{len(pending.damage_thresholds)} damage."
    )
    result.rewards.extend(claim_pending_rewards(client, pending))


def run_asgard_raid(
    client: HWClient,
    *,
    account_alias: str | None = None,
    boss: str | None = None,
    dry_run: bool = False,
) -> AsgardRaidRunResult:
    """Execute the enabled teams for the detected (or forced) boss."""
    if not account_alias:
        raise AsgardRaidError("account alias is required")
    explicit_boss = validate_boss(boss) if boss is not None else None

    info = fetch_clan_raid_info(client)
    detected = detect_boss(info)
    selected = explicit_boss or detected
    result = AsgardRaidRunResult(
        boss=selected,
        dry_run=dry_run,
        attempts_before=_optional_int(info.get("bossAttempts")),
        damage_before=_user_damage(info),
        points_before=_user_points(info),
        claim_targets=detect_pending_rewards(info),
    )

    if selected is None:
        print(
            f"{Emojis.INFO}Asgard week not detected (unknown shop lineup); skipping battles. "
            "Use --boss osh|maestro to force a lineup."
        )
        if dry_run:
            _print_pending_rewards(result.claim_targets)
            return result
        # The weekly ranking reward is independent of the current lineup
        # detection; try it anyway (already-received / unavailable → skipped).
        result.rewards = claim_rating_rewards(client)
        after = _refresh_after(client, result, attempts_spent=0)
        _claim_boss_rewards_after(client, after, result)
        _print_summary(account_alias, result)
        return result
    if explicit_boss and detected and explicit_boss != detected:
        print(
            f"{Emojis.WARNING}Requested boss '{explicit_boss}' does not match the "
            f"detected week '{detected}'; using '{explicit_boss}'."
        )

    teams = list_asgard_raid_teams(account_alias, selected)
    if dry_run:
        _print_plan(
            account_alias, selected, teams, result.attempts_before, result.claim_targets
        )
        result.teams = [_team_result(team, ResponseStatus.SKIPPED) for team in teams]
        return result

    spent_attempts = 0
    if not teams:
        print(
            f"{Emojis.INFO}No {BOSS_LABELS[selected]} teams registered for "
            f"'{account_alias}'. Register them with "
            f"`hw-genie asgard-raid team set <1-5> --boss {selected} ...`."
        )
    else:
        for team_index, team in enumerate(teams):
            if not team.enabled:
                print(f"{Emojis.INFO}slot {team.slot}: disabled; skipping.")
                result.teams.append(
                    _team_result(
                        team,
                        ResponseStatus.SKIPPED,
                        skip_reason=SKIP_REASON_DISABLED,
                    )
                )
                continue
            # Cancellation takes precedence over the attempts-left check; the
            # inner _run_slot check closes the gap right before the first start.
            cancel_result = _cancelled_skip_result(team, retry=False)
            if cancel_result is not None:
                result.teams.append(cancel_result)
                break
            if (
                result.attempts_before is not None
                and result.attempts_before - spent_attempts <= 0
            ):
                print(f"{Emojis.INFO}slot {team.slot}: no boss attempts left; skipping.")
                result.teams.append(
                    _team_result(
                        team,
                        ResponseStatus.SKIPPED,
                        skip_reason=SKIP_REASON_NO_ATTEMPTS,
                    )
                )
                continue

            expected_attempts = (
                None
                if result.attempts_before is None
                else result.attempts_before - spent_attempts
            )
            team_result, spent_attempts, stop_after_team = _run_slot(
                client,
                team,
                result,
                teams=teams,
                team_index=team_index,
                expected_attempts=expected_attempts,
                spent_attempts=spent_attempts,
            )
            result.teams.append(team_result)
            if stop_after_team:
                break
            if (
                team_result.status == ResponseStatus.SUCCESS
                and _has_next_enabled_start(
                    teams,
                    team_index,
                    attempts_before=result.attempts_before,
                    spent_attempts=spent_attempts,
                )
            ):
                # Space the next start (if any) away from this end call.
                _sleep_before_next_start(client)

        enabled_results = [item for item in result.teams if item.enabled]
        if enabled_results and all(
            item.status == ResponseStatus.SKIPPED
            and item.skip_reason == SKIP_REASON_ALREADY_USED
            for item in enabled_results
        ):
            result.all_enabled_not_available = True
            result.error = ALL_ENABLED_TEAMS_SKIPPED_ERROR
            print(f"{Emojis.ERROR}{result.error}.")

    client.sleep()
    result.rewards = claim_rating_rewards(client)
    after = _refresh_after(client, result, spent_attempts)
    _claim_boss_rewards_after(client, after, result)
    _print_summary(account_alias, result)
    return result


__all__ = [
    "ALL_ENABLED_TEAMS_SKIPPED_ERROR",
    "BOSS_CHOICES",
    "BOSS_LABELS",
    "BOSS_MAESTRO",
    "BOSS_OSH",
    "DAMAGE_REWARD_THRESHOLDS",
    "KNOWN_SKIP_REASONS",
    "REWARD_KIND_BOSS",
    "REWARD_KIND_DAMAGE",
    "REWARD_KIND_STANDING",
    "REWARD_STANDING_CLAN",
    "REWARD_STANDING_USER",
    "REWARD_TYPES",
    "SKIP_REASON_ALREADY_USED",
    "SKIP_REASON_CANCELLED",
    "SKIP_REASON_DISABLED",
    "SKIP_REASON_NO_ATTEMPTS",
    "SKIP_REASON_UNKNOWN",
    "UNRESOLVED_END_RETRIES",
    "AsgardPendingRewards",
    "AsgardRaidError",
    "AsgardRaidImportResult",
    "AsgardRaidReadError",
    "AsgardRaidRunResult",
    "AsgardRaidTeamResult",
    "AsgardRewardResult",
    "AsgardLoggedTeam",
    "AsgardTeam",
    "TEAM_SIZE",
    "TEAM_SLOTS",
    "claim_pending_rewards",
    "claim_rating_rewards",
    "detect_boss",
    "detect_pending_rewards",
    "fetch_boss_log",
    "fetch_clan_raid_info",
    "format_logged_team",
    "format_team",
    "import_teams_from_log",
    "list_asgard_raid_teams",
    "parse_end_detail",
    "parse_favor_args",
    "parse_heroes",
    "parse_logged_teams",
    "remove_asgard_raid_team",
    "resolve_player_id",
    "run_asgard_raid",
    "set_asgard_raid_team",
    "validate_boss",
    "validate_pet",
    "validate_slot",
    "validate_team",
    "validate_team_library_ids",
]
