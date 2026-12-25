"""Shared payload builders for battle-related tests.

The API replay / hero / account shapes are used by the API, HWA and watcher
tests, and :func:`hwa_hero` / :func:`hwa_battle` build HWAssistant's compact
snapshot shape. Keeping one builder per shape avoids copies drifting apart
when the payload changes; tests that need a different value pass an explicit
override instead of relying on these defaults.
"""
from __future__ import annotations

from typing import Any

from hw_genie.core.database import Account, get_session_local

#: Replay id used when a test does not care about it.
DEFAULT_BATTLE_ID = "9001"


def hero(
    hero_id: int,
    *,
    hp: int = 1000,
    power: int = 100,
    level: int = 130,
    star: int = 6,
    pet_id: int | None = 6001,
) -> dict:
    """A full API hero entry (``completeness == "full"`` needs ``hp``).

    ``pet_id`` defaults to 6001, so a hero built here implicitly links to the
    default pet from :func:`team`; pass ``pet_id=None`` for a hero with no
    favor/pet link.
    """
    return {
        "id": hero_id,
        "type": "hero",
        "level": level,
        "star": star,
        "power": power,
        "hp": hp,
        "slots": [0, 0, 0, 0, 0, 0],
        "artifacts": [{"level": 130, "star": 6}],
        "petId": pet_id,
    }


def pet(
    pet_id: int = 6001,
    *,
    level: int = 130,
    star: int = 6,
    power: int = 500,
) -> dict:
    return {
        "id": pet_id,
        "type": "pet",
        "level": level,
        "star": star,
        "power": power,
    }


def team(hero_ids: list[int], pet_id: int = 6001) -> dict:
    built = {str(hero_id): hero(hero_id) for hero_id in hero_ids}
    built[str(pet_id)] = pet(pet_id)
    return built


def replay(
    *,
    battle_id: str = DEFAULT_BATTLE_ID,
    battle_type: str = "arena",
    seed: int = 1234567890,
    win: bool = True,
    stars: int | None = None,
    heroes: dict | None = None,
    defender: dict | None = None,
    banner: int = 2,
    attacker_id: str = "111",
    defender_id: str = "222",
    game_version: int = 298,
    start_time: str = "1793075321",
) -> dict:
    """One ``battleGetByType`` replay with the attacker as ``userId`` 111.

    ``stars`` defaults to the win convention (3 on a win, else 0) so a test
    that asserts a different value must pass it explicitly. The same applies to
    ``attacker_id`` / ``defender_id`` / ``game_version``.
    """
    return {
        "id": battle_id,
        "type": battle_type,
        "userId": attacker_id,
        "typeId": defender_id,
        "seed": str(seed),
        "startTime": start_time,
        "endTime": "1793075322",
        "attackers": heroes if heroes is not None else team([1, 2, 3, 4, 5]),
        "defenders": [
            defender if defender is not None else team([11, 12, 13, 14, 15], 6002)
        ],
        "effects": {
            "attackersBanner": {"id": banner, "slots": [1, 2, 3]},
            "defendersBanner": {"id": 1, "slots": [4, 5, 6]},
        },
        "result": {
            "win": win,
            "stars": stars if stars is not None else (3 if win else 0),
            "serverVersion": game_version,
        },
    }


def hwa_hero(
    hero_id: int,
    *,
    hero_type: str = "hero",
    hp: int = 1000,
    power: int = 100,
    level: int = 130,
    star: int = 6,
    pet_id: int | None = 6001,
) -> dict:
    """One HWAssistant compact hero entry (36-element ``c`` array).

    Only the indices :data:`hw_genie.core.hwa_log.HWA_HERO_FIELDS` uses are
    populated; the rest are ``None`` like a real snapshot's unused slots.
    """
    c: list[Any] = [None] * 36
    c[0] = 100
    c[1] = 100
    c[2] = 100
    c[3] = [{"level": 130, "star": 6}]
    c[4] = {}
    c[5] = 18
    c[6] = pet_id
    c[7] = 0
    # Pets carry no hp in the compact array (see HWA_HERO_FIELDS[8]).
    c[8] = hp if hero_type == "hero" else None
    c[9] = 100
    c[10] = level
    c[11] = 100
    c[12] = 100
    c[13] = []
    c[14] = pet_id
    c[15] = 100
    c[16] = power
    c[17] = [100]
    c[18] = {}
    c[19] = {}
    c[20] = [0, 0, 0, 0, 0, 0]
    c[21] = star
    c[22] = 100
    c[23] = 30
    c[25] = hero_type
    c[31] = 1
    return {"id": hero_id, "c": c, "ts": 1793075321}


def hwa_battle(
    battle_id: str,
    *,
    battle_type: str = "arena",
    user: str = "111",
    defender: str = "222",
    win: bool = True,
    order: int = 0,
) -> dict:
    """One HWAssistant ``arena_replays`` / ``ga_replays`` battle object."""
    attackers = {str(i): hwa_hero(i) for i in range(1, 6)}
    attackers["6001"] = hwa_hero(6001, hero_type="pet", pet_id=None)
    defenders = {str(i): hwa_hero(i) for i in range(11, 16)}
    defenders["6002"] = hwa_hero(6002, hero_type="pet", pet_id=None)
    return {
        "id": battle_id,
        "type": battle_type,
        "userId": user,
        "typeId": defender,
        "seed": "1234567890",
        "startTime": "1793075321",
        "endTime": "1793075322",
        "attackers": attackers,
        "defenders": [defenders],
        "effects": {
            "attackersBanner": {"id": 2, "slots": [1, 2, 3]},
            "defendersBanner": {"id": 1, "slots": [4, 5, 6]},
        },
        "result": {
            "win": win,
            "stars": 3 if win else 0,
            "serverVersion": 298,
            "battleOrder": order,
        },
        "attackerTeamPower": 1000,
        "defenderTeamPower": 900,
        "platform": "wb",
        "dnow": 1793075321000,
    }


def detail(*replays: dict) -> dict:
    """A ``battleGetByType`` response detail holding ``replays``."""
    return {"response": {"replays": list(replays), "users": {}}}


def create_account(alias: str = "Alice", player_id: str = "111") -> None:
    with get_session_local()() as db:
        db.add(Account(player_id=player_id, alias=alias, player_name=alias))
        db.commit()
