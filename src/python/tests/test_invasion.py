"""Invasion command tests (read-only dry-run, shop loop, engine bridge)."""

from unittest.mock import MagicMock

import pytest

from hw_genie.battle.engine import BattleEstimate
from hw_genie.core.client import ApiAction, ResponseStatus

CHAPTER_ID = 3961000024
CHAPTER_ID_HERO = 3121000024


def _res_from(response: dict) -> MagicMock:
    res = MagicMock()
    res.is_success = True
    res.status = ResponseStatus.SUCCESS
    res.error_name = None
    res.detail = {"response": response}
    return res


def _err_res(name: str = "NotEnough") -> MagicMock:
    res = MagicMock()
    res.is_success = False
    res.status = ResponseStatus.ERROR
    res.error_name = name
    res.detail = {"name": name}
    return res


def _unexpected_res(name: str = "network_or_parse_error") -> MagicMock:
    res = MagicMock()
    res.is_success = False
    res.status = ResponseStatus.UNEXPECTED
    res.error_name = name
    res.detail = {}
    return res


def _boss_payload(
    boss_id: int,
    *,
    wins: int = 0,
    level: int = 80,
    prev_defeated: bool | None = None,
) -> dict:
    payload: dict = {
        "id": boss_id,
        "wins": wins,
        "loses": 0,
        "level": level,
        "state": 1,
    }
    if prev_defeated is not None:
        payload["prevBossDefeated"] = prev_defeated
    return payload


def _info(
    actions: list[dict],
    *,
    fragments: dict | None = None,
    lives: int = 3,
    active_chapter: int = CHAPTER_ID,
) -> dict:
    return {
        "id": 3961000034,
        "actions": [{"type": "boss", "payload": p} for p in actions],
        "fragments": fragments
        if fragments is not None
        else {"4010": 0, "4514": 0, "4509": 0, "4050": 3, "4051": 3, "4054": 3},
        "lives": lives,
        "activeChapterId": active_chapter,
        "finishedChapters": [],
        "farmedChapters": [],
        "emblems": [],
        "rolledEmblems": [],
        "emblemState": {
            "capitalBossEntry": 0,
            "blackFridayEntryTime": 0,
            "blackFridayEntryBoss": 0,
            "freeRefreshCount": 0,
            "elevationUnitIds": [],
        },
    }


def _hero_info(
    actions: list[dict],
    *,
    fragments: dict | None = None,
    lives: int = 3,
    active_chapter: int = CHAPTER_ID_HERO,
) -> dict:
    info = _info(
        actions,
        fragments=fragments if fragments is not None else {"10": 3, "41": 3},
        lives=lives,
        active_chapter=active_chapter,
    )
    info["id"] = 3121000034
    return info


def _all_calls(mock_call) -> list[dict]:
    return [call.args[0]["calls"][0] for call in mock_call.call_args_list]


def _call_names(mock_call) -> list[str]:
    return [call["name"] for call in _all_calls(mock_call)]


def _battle(boss_id: int) -> dict:
    return {
        "type": f"invasion_boss_{boss_id}",
        "effects": {"battleConfig": "invasion_titan"},
        "seed": 8888,
        "startTime": 1797809129,
        "attackers": {"0": {"id": 4054, "hp": 100}},
        "defenders": [],
    }


TITAN_SHOP_ALL = {
    "9999": {
        "id": 9999,
        "slots": {
            "1": {
                "id": 1,
                "reward": {"item": {"1": 1}},
                "bought": False,
                "cost": {"coin": {"1080": 10}},
            }
        },
    },
    "2064": {
        "id": 2064,
        "slots": {
            "1": {
                "id": 1,
                "reward": {"invasionFragmentTitan": {"4050": 1, "4051": 1}},
                "bought": False,
                "cost": {"coin": {"1080": 24}},
            }
        },
    },
}

HERO_SHOP_ALL = {
    "2064": {
        "id": 2064,
        "slots": {
            "1": {
                "id": 1,
                "reward": {"invasionFragmentTitan": {"4050": 1, "4051": 1}},
                "bought": False,
                "cost": {"coin": {"1080": 24}},
            }
        },
    },
    "9967": {
        "id": 9967,
        "slots": {
            "1": {
                "id": 1,
                "reward": {"invasionFragmentHero": {"4": 1, "46": 1}},
                "bought": False,
                "cost": {"coin": {"1080": 32}},
            },
            "2": {
                "id": 2,
                "reward": {"invasionFragmentHero": {"2": 1, "16": 1}},
                "bought": False,
                "cost": {"coin": {"1080": 32}},
            },
            "3": {
                "id": 3,
                "reward": {"invasionFragmentHeroRand": [1, 1]},
                "bought": False,
                "cost": {"coin": {"1080": 18}},
            },
        },
    },
}

HERO_POWERS = {
    "4": {"id": 4, "power": 195000},
    "46": {"id": 46, "power": 190000},
    "10": {"id": 10, "power": 187000},
    "2": {"id": 2, "power": 75000},
    "41": {"id": 41, "power": 38000},
    "16": {"id": 16, "power": 46000},
}


class _FakeEngine:
    def __init__(self, *, win: bool = True, stars: int = 3, progress: list | None = None, server_version=None, diag=None):
        self.win = win
        self.stars = stars
        self.progress = (
            progress
            if progress is not None
            else [
                {
                    "v": 308,
                    "b": 0,
                    "seed": 8888,
                    "attackers": {"heroes": {"0": {"hp": 1, "energy": 800, "isDead": False}}},
                    "defenders": {"heroes": {}},
                }
            ]
        )
        self.server_version = server_version
        self.diag = diag
        self.config_getter: str | None = None
        self.battles: list[dict] = []

    def calc(self, battle: dict) -> BattleEstimate:
        self.battles.append(battle)
        return BattleEstimate(
            win=self.win,
            stars=self.stars,
            progress=self.progress,
            server_version=self.server_version,
            diag=self.diag,
        )


def test_api_action_has_invasion_and_shop():
    assert ApiAction.INVASION_GET_INFO == "invasion_getInfo"
    assert ApiAction.INVASION_SET_ACTIVE_CHAPTER == "invasion_setActiveChapter"
    assert ApiAction.INVASION_ROLL_EMBLEMS == "invasion_rollEmblems"
    assert ApiAction.INVASION_SELECT_EMBLEM == "invasion_selectEmblem"
    assert ApiAction.INVASION_BOSS_START == "invasion_bossStart"
    assert ApiAction.INVASION_BOSS_END == "invasion_bossEnd"
    assert ApiAction.INVASION_RESET_CHAPTER == "invasion_resetChapter"
    assert ApiAction.SHOP_GET == "shopGet"
    assert ApiAction.SHOP_GET_ALL == "shopGetAll"
    assert ApiAction.SHOP_REFRESH == "shopRefresh"


def test_config_getter_maps_invasion_types_and_effects_battle_config():
    from hw_genie.battle.engine import config_getter_for, config_getter_for_battle

    assert config_getter_for("invasion_boss_2758") == "get_invasionTitan"
    assert config_getter_for("invasion_titan") == "get_invasionTitan"
    assert config_getter_for("invasion") == "get_invasion"
    assert (
        config_getter_for_battle(
            {"type": "invasion_boss_2758", "effects": {"battleConfig": "invasion_titan"}}
        )
        == "get_invasionTitan"
    )
    assert (
        config_getter_for_battle(
            {"type": "invasion_boss_2758", "effects": {"battleConfig": "invasion"}}
        )
        == "get_invasion"
    )
    # effects.battleConfig takes precedence over the generic type string,
    # matching the JS bridge's battleConfigFor.
    assert (
        config_getter_for_battle(
            {"type": "invasion", "effects": {"battleConfig": "invasion_titan"}}
        )
        == "get_invasionTitan"
    )
    assert (
        config_getter_for_battle(
            {"type": "invasion", "effects": {"battleConfig": "invasion"}}
        )
        == "get_invasion"
    )
    # effects.battleConfig also wins for non-invasion type strings, matching
    # the JS bridge.
    assert (
        config_getter_for_battle(
            {"type": "arena", "effects": {"battleConfig": "invasion"}}
        )
        == "get_invasion"
    )
    assert (
        config_getter_for_battle(
            {"type": "titan_arena", "effects": {"battleConfig": "invasion_titan"}}
        )
        == "get_invasionTitan"
    )


def test_bridge_result_and_playwright_preserve_server_version():
    from hw_genie.battle.engine import (
        _estimate_from_playwright_result,
        battle_estimate_from_bridge_result,
    )

    est = battle_estimate_from_bridge_result(
        {"progress": [], "result": {"win": True, "stars": 3, "serverVersion": 308}}
    )
    assert est.server_version == 308
    est2 = _estimate_from_playwright_result(
        {"progress": [], "result": {"win": True, "stars": 2, "serverVersion": 307}}
    )
    assert est2.server_version == 307
    assert battle_estimate_from_bridge_result({"win": True, "stars": 1, "progress": []}).server_version is None


def test_select_battle_team_prefers_target_order_and_fills_by_level():
    from hw_genie.commands.invasion import select_battle_team

    levels = {4054: 3, 4014: 1, 4051: 3, 4050: 3, 4010: 1}
    assert select_battle_team(levels) == (4054, 4014, 4051, 4050, 4010)
    levels_with_4052 = {4054: 3, 4014: 1, 4052: 2, 4051: 3, 4050: 3, 4010: 1}
    assert select_battle_team(levels_with_4052) == (4054, 4014, 4052, 4051, 4050)
    assert select_battle_team({4054: 3, 4051: 3}) == ()


def test_next_available_boss_respects_prev_defeated():
    from hw_genie.commands.invasion import next_available_boss

    info = _info(
        [
            _boss_payload(2758, wins=1, prev_defeated=None),
            _boss_payload(2759, wins=0, prev_defeated=True),
            _boss_payload(2760, wins=0, prev_defeated=False),
        ]
    )
    assert next_available_boss(info)["id"] == 2759
    locked = _info(
        [
            _boss_payload(2758, wins=1),
            _boss_payload(2759, wins=0, prev_defeated=False),
        ]
    )
    assert next_available_boss(locked) is None


def test_dry_run_only_reads_state_inventory_and_shop(mock_client, mock_sleep, capsys):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info(
        [
            _boss_payload(2758, wins=0),
            _boss_payload(2759, wins=0, prev_defeated=False),
        ],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    mock_call.side_effect = [
        _res_from(info),
        _res_from(TITAN_SHOP_ALL),
        _res_from({"coin": {"1080": 42}}),
        _res_from(
            {
                "id": 2064,
                "slots": {
                    "1": {
                        "id": 1,
                        "reward": {"invasionFragmentTitan": {"4050": 1, "4051": 1}},
                        "bought": False,
                        "cost": {"coin": {"1080": 24}},
                    }
                },
            }
        ),
    ]
    result = run_invasion(client, dry_run=True, account_alias="Alice")
    assert result.is_failure is False
    assert result.dry_run is True
    assert result.bosses_won == 0
    assert result.team == (4054, 4014, 4051, 4050, 4010)
    assert result.battle_kind == "titan"
    assert result.shop_id == 2064
    assert result.coin_balance == 42
    assert _call_names(mock_call) == [
        ApiAction.INVASION_GET_INFO,
        ApiAction.SHOP_GET_ALL,
        ApiAction.INVENTORY_GET,
        ApiAction.SHOP_GET,
    ]
    calls = _all_calls(mock_call)
    shop_get = next(c for c in calls if c["name"] == ApiAction.SHOP_GET)
    assert shop_get["args"] == {"shopId": 2064}
    out = capsys.readouterr().out
    assert "Dry-run: no Invasion operations executed." in out
    assert "[Alice]" in out
    assert "4050: Lv3" in out
    assert "team: 4054,4014,4051,4050,4010" in out


def test_dry_run_headers_show_boss_id_and_default_lives(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.invasion import run_invasion, run_invasion_farm

    client, mock_call = mock_client
    fragments = {"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1}
    info = _info([_boss_payload(2758, wins=0)], fragments=fragments)
    info.pop("lives")
    mock_call.side_effect = [
        _res_from(info),
        _res_from(TITAN_SHOP_ALL),
        _res_from({"coin": {"1080": 42}}),
        _res_from(TITAN_SHOP_ALL["2064"]),
    ]
    result = run_invasion(client, dry_run=True)
    assert result.is_failure is False
    out = capsys.readouterr().out
    assert "boss=2758" in out
    assert "lives=3" in out
    assert "boss={" not in out
    assert "lives=None" not in out

    mock_call.reset_mock()
    farm_info = _info(
        [_boss_payload(2758, wins=0)], fragments=fragments, active_chapter=0
    )
    farm_info.pop("lives")
    mock_call.side_effect = [_res_from(farm_info)]
    farm = run_invasion_farm(client, dry_run=True, max_wins=1)
    assert farm.is_failure is False
    farm_out = capsys.readouterr().out
    assert "boss=2758" in farm_out
    assert "lives=3" in farm_out
    assert "boss={" not in farm_out
    assert "lives=None" not in farm_out


def test_full_run_rolls_emblem_selects_shop_ends_battles(mock_client, mock_sleep, capsys):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    state = {"finished": 0}

    def info_for_state() -> dict:
        if state["finished"] >= 2:
            actions = [
                _boss_payload(2758, wins=1),
                _boss_payload(2759, wins=1, prev_defeated=True),
            ]
        elif state["finished"] == 1:
            actions = [
                _boss_payload(2758, wins=1),
                _boss_payload(2759, wins=0, prev_defeated=True),
            ]
        else:
            actions = [
                _boss_payload(2758, wins=0),
                _boss_payload(2759, wins=0, prev_defeated=False),
            ]
        return _info(
            actions,
            fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
        )

    emblem_rolls = {"count": 0}

    def fake_call(payload, **kwargs):
        call = payload["calls"][0]
        name = call["name"]
        if name == ApiAction.INVASION_GET_INFO:
            return _res_from(info_for_state())
        if name == ApiAction.INVASION_ROLL_EMBLEMS:
            emblem_rolls["count"] += 1
            if emblem_rolls["count"] == 1:
                return _res_from({"emblemIds": [], "rerollsUsed": 0, "rerollsLeft": 0})
            return _res_from({"emblemIds": [8006, 8008], "rerollsUsed": 0, "rerollsLeft": 0})
        if name == ApiAction.INVASION_SELECT_EMBLEM:
            return _res_from({"error": False})
        if name == ApiAction.SHOP_GET_ALL:
            return _res_from(TITAN_SHOP_ALL)
        if name == ApiAction.INVENTORY_GET:
            return _res_from({"coin": {"1080": 0}})
        if name == ApiAction.SHOP_GET:
            return _res_from({"id": 2064, "slots": {}})
        if name == ApiAction.INVASION_BOSS_START:
            return _res_from(_battle(int(call["args"]["id"])))
        if name == ApiAction.INVASION_BOSS_END:
            state["finished"] += 1
            return _res_from(
                {"replay": {}, "reward": {"coin": {"1080": 36}}, "exchangeLivesReward": None}
            )
        raise AssertionError(f"unexpected call: {name}")

    mock_call.side_effect = fake_call
    engine = _FakeEngine()
    result = run_invasion(client, chapter_id=CHAPTER_ID, engine=engine, account_alias="Alice")
    assert result.is_failure is False
    assert result.bosses_won == 2
    assert result.battles_attempted == 2
    assert result.battle_kind == "titan"
    assert result.shop_id == 2064
    assert engine.config_getter == "get_invasionTitan"
    assert result.emblems_selected == [8006]
    assert result.coins_earned == 72
    assert result.rewards == {"coin:1080": 72}
    assert len(engine.battles) == 2
    names = _call_names(mock_call)
    assert names.count(ApiAction.INVASION_SELECT_EMBLEM) == 1
    assert names.count(ApiAction.INVASION_BOSS_START) == 2
    assert names.count(ApiAction.INVASION_BOSS_END) == 2
    boss_ends = [c for c in _all_calls(mock_call) if c["name"] == ApiAction.INVASION_BOSS_END]
    # BattleEstimate.server_version=None -> progress[0].v fallback.
    assert boss_ends[0]["args"]["result"]["serverVersion"] == 308
    assert boss_ends[0]["args"]["progress"][0]["v"] == 308
    assert boss_ends[0]["args"]["id"] == 2758
    assert boss_ends[1]["args"]["id"] == 2759
    boss_starts = [c for c in _all_calls(mock_call) if c["name"] == ApiAction.INVASION_BOSS_START]
    assert boss_starts[0]["args"]["heroes"] == [4054, 4014, 4051, 4050, 4010]
    assert boss_starts[0]["args"]["firstSpiritElement"] == "distortion"
    assert boss_starts[0]["args"]["secondSpiritElement"] == "fire"
    state_names = {
        ApiAction.INVASION_ROLL_EMBLEMS,
        ApiAction.INVASION_SELECT_EMBLEM,
        ApiAction.INVASION_BOSS_START,
        ApiAction.INVASION_BOSS_END,
    }
    for call in mock_call.call_args_list:
        name = call.args[0]["calls"][0]["name"]
        if name in state_names:
            assert call.kwargs.get("max_retries") == 0
    out = capsys.readouterr().out
    assert "Selected emblem: 8006" in out
    assert "bossStart id=2758" in out
    assert "team=4054,4014,4051,4050,4010 kind=titan" in out


def test_shop_phase_buys_target_and_random_then_stops_without_coins(mock_client, mock_sleep):

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3},
    )
    levels_after = {"4050": 4, "4051": 4, "4054": 3, "4001": 1, "4003": 1}
    shop_slots = {
        "1": {
            "id": 1,
            "reward": {"invasionFragmentTitan": {"4050": 1, "4051": 1}},
            "bought": False,
            "cost": {"coin": {"1080": 24}},
        },
        "2": {
            "id": 2,
            "reward": {"invasionFragmentTitanRand": [1, 1]},
            "bought": False,
            "cost": {"coin": {"1080": 14}},
        },
        "3": {
            "id": 3,
            "reward": {"invasionFragmentTitan": {"4001": 1, "4003": 1}},
            "bought": False,
            "cost": {"coin": {"1080": 24}},
        },
    }
    state = {"step": 0, "phase": "shop"}

    def info_after() -> dict:
        # After shop phase, info reflects purchased fragments.
        if state["step"] == 0:
            return info
        return _info(
            [_boss_payload(2758, wins=0)],
            fragments=levels_after,
        )

    def fake_call(payload, **kwargs):
        call = payload["calls"][0]
        name = call["name"]
        if name == ApiAction.INVASION_GET_INFO:
            return _res_from(info_after())
        if name == ApiAction.INVASION_ROLL_EMBLEMS:
            return _res_from({"emblemIds": []})
        if name == ApiAction.INVENTORY_GET:
            return _res_from({"coin": {"1080": 40}})
        if name == ApiAction.SHOP_GET:
            state["step"] = 1
            return _res_from({"id": 2064, "slots": shop_slots})
        if name == ApiAction.SHOP_BUY:
            slot = str(call["args"]["slot"])
            if slot == "1":
                return _res_from({"invasionFragmentTitan": {"4050": 1, "4051": 1}})
            if slot == "2":
                return _res_from({"invasionFragmentTitan": {"4001": 1, "4003": 1}})
            raise AssertionError(f"unexpected slot {slot}")
        if name == ApiAction.INVASION_BOSS_START:
            return _res_from(_battle(2758))
        if name == ApiAction.INVASION_BOSS_END:
            return _res_from({"replay": {}, "reward": {"coin": {"1080": 36}}})
        raise AssertionError(f"unexpected call: {name}")

    mock_call.side_effect = fake_call
    # Capture the shop phase directly without entering a battle.
    from hw_genie.commands.invasion import InvasionResult, run_shop_phase

    result = InvasionResult(chapter_id=CHAPTER_ID)
    updated = run_shop_phase(client, info, result, "", shop_id=2064)
    assert updated["fragments"]["4050"] == 4
    assert result.items_bought == 2
    assert result.refreshes == 0
    assert result.coins_spent == 38
    assert result.coin_balance == 2
    bought = [
        c["args"]["slot"]
        for c in _all_calls(mock_call)
        if c["name"] == ApiAction.SHOP_BUY
    ]
    assert bought == [1, 2]


def test_shop_phase_refreshes_when_no_desired_slots(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.invasion import InvasionResult, run_shop_phase

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={
            "4050": 6,
            "4051": 7,
            "4054": 7,
            "4052": 7,
            "4014": 7,
        },
    )
    shop_empty = {
        "id": 2064,
        "slots": {
            "1": {
                "id": 1,
                "reward": {"invasionFragmentTitan": {"4001": 1, "4003": 1}},
                "bought": False,
                "cost": {"coin": {"1080": 24}},
            }
        },
    }
    refreshed = {
        "id": 2064,
        "slots": {
            "1": {
                "id": 1,
                "reward": {"invasionFragmentTitan": {"4050": 1, "4051": 1}},
                "bought": False,
                "cost": {"coin": {"1080": 24}},
            }
        },
    }
    responses = iter(
        [
            _res_from({"coin": {"1080": 40}}),
            _res_from(shop_empty),
            _res_from(refreshed),
            _res_from({"invasionFragmentTitan": {"4050": 1, "4051": 1}}),
            _res_from(
                _info(
                    [_boss_payload(2758, wins=0)],
                    fragments={
                        "4050": 7,
                        "4051": 7,
                        "4054": 7,
                        "4052": 7,
                        "4014": 7,
                    },
                )
            ),
        ]
    )
    mock_call.side_effect = lambda *a, **k: next(responses)
    result = InvasionResult(chapter_id=CHAPTER_ID)
    updated = run_shop_phase(client, info, result, "", shop_id=2064)
    assert updated["fragments"]["4050"] == 7
    assert result.refreshes == 1
    assert result.items_bought == 1
    assert result.coins_spent == 27
    assert result.coin_balance == 13
    names = _call_names(mock_call)
    assert names == [
        ApiAction.INVENTORY_GET,
        ApiAction.SHOP_GET,
        ApiAction.SHOP_REFRESH,
        ApiAction.SHOP_BUY,
        ApiAction.INVASION_GET_INFO,
    ]
    out = capsys.readouterr().out
    assert "shopRefresh" in out
    assert "refresh 1/3" in out
    for call in mock_call.call_args_list:
        name = call.args[0]["calls"][0]["name"]
        if name in (ApiAction.SHOP_REFRESH, ApiAction.SHOP_BUY):
            assert call.kwargs.get("max_retries") == 0


def test_invalid_battle_response_fails_without_claiming_win(mock_client, mock_sleep, capsys):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    responses = iter(
        [
            _res_from(info),
            _res_from(TITAN_SHOP_ALL),
            _res_from({"emblemIds": []}),
            _res_from({"coin": {"1080": 0}}),
            _res_from({"id": 2064, "slots": {}}),
            _res_from(info),
            _res_from(_battle(2758)),
            _res_from({"error": True, "reason": "invalidBattle", "serverVersion": 308}),
        ]
    )
    mock_call.side_effect = lambda *a, **k: next(responses)
    result = run_invasion(
        client, chapter_id=CHAPTER_ID, engine=_FakeEngine(), account_alias="Alice"
    )
    assert result.is_failure is True
    assert result.bosses_won == 0
    assert result.failed == 1
    assert "invalidBattle" in (result.last_error or "")
    assert "serverVersion 308" in (result.last_error or "")
    out = capsys.readouterr().out
    assert "invalidBattle" in out


def test_empty_engine_progress_refuses_boss_end(mock_client, mock_sleep):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    responses = iter(
        [
            _res_from(info),
            _res_from(TITAN_SHOP_ALL),
            _res_from({"emblemIds": []}),
            _res_from({"coin": {"1080": 0}}),
            _res_from({"id": 2064, "slots": {}}),
            _res_from(info),
            _res_from(_battle(2758)),
        ]
    )
    mock_call.side_effect = lambda *a, **k: next(responses)
    engine = _FakeEngine(
        win=False,
        progress=[{"attackers": {"heroes": {}}, "defenders": {"heroes": {}}}],
        diag="config lookup failed",
    )
    result = run_invasion(client, chapter_id=CHAPTER_ID, engine=engine)
    assert result.is_failure is True
    assert result.losses == 0
    assert "empty progress" in (result.last_error or "")
    assert "config lookup failed" in (result.last_error or "")
    assert ApiAction.INVASION_BOSS_END not in _call_names(mock_call)


def test_dry_run_shows_already_complete(mock_client, mock_sleep, capsys):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info([_boss_payload(2758, wins=1)])
    mock_call.side_effect = [_res_from(info)]
    result = run_invasion(client, dry_run=True)
    assert result.already_complete is True
    assert result.is_failure is False
    assert _call_names(mock_call) == [ApiAction.INVASION_GET_INFO]
    assert ApiAction.INVASION_SET_ACTIVE_CHAPTER not in _call_names(mock_call)


def test_closed_finished_chapter_is_not_reactivated(mock_client, mock_sleep):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info([], lives=0, active_chapter=0)
    info["finishedChapters"] = [str(CHAPTER_ID)]
    info["farmedChapters"] = [str(CHAPTER_ID)]
    mock_call.side_effect = [_res_from(info)]
    result = run_invasion(client, chapter_id=CHAPTER_ID)
    assert result.already_complete is True
    assert result.is_failure is False
    assert _call_names(mock_call) == [ApiAction.INVASION_GET_INFO]


def test_switch_chapter_when_active_differs(mock_client, mock_sleep):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    old_info = _info([_boss_payload(2758, wins=0)], active_chapter=111)
    new_info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
        active_chapter=CHAPTER_ID,
    )
    complete_info = _info(
        [_boss_payload(2758, wins=1)], active_chapter=CHAPTER_ID
    )
    responses = iter(
        [
            _res_from(old_info),
            _res_from({"invasion": new_info}),
            _res_from(new_info),
            _res_from(TITAN_SHOP_ALL),
            _res_from({"emblemIds": []}),
            _res_from({"coin": {"1080": 0}}),
            _res_from({"id": 2064, "slots": {}}),
            _res_from(new_info),
            _res_from(_battle(2758)),
            _res_from({"replay": {}, "reward": {"coin": {"1080": 36}}}),
            _res_from(complete_info),
        ]
    )
    mock_call.side_effect = lambda *a, **k: next(responses)
    result = run_invasion(client, chapter_id=CHAPTER_ID, engine=_FakeEngine())
    assert result.is_failure is False
    assert result.bosses_won == 1
    calls = _all_calls(mock_call)
    set_call = next(c for c in calls if c["name"] == ApiAction.INVASION_SET_ACTIVE_CHAPTER)
    assert set_call["args"] == {"chapterId": CHAPTER_ID}
    assert all(
        c.kwargs.get("max_retries") == 0
        for c in mock_call.call_args_list
        if c.args[0]["calls"][0]["name"] == ApiAction.INVASION_SET_ACTIVE_CHAPTER
    )


def test_build_invasion_engine_uses_userscript_user_id(monkeypatch):
    from hw_genie.commands import invasion

    seen = {}

    def fake_default_engine(mode="estimate", *, auth_server_url="", user_id="", headers=None):
        seen.update(mode=mode, auth_server_url=auth_server_url, user_id=user_id, headers=headers)
        return "engine"

    monkeypatch.setattr("hw_genie.battle.engine.get_default_engine", fake_default_engine)
    eng = invasion.build_invasion_engine(
        {"x-auth-user-id": "12345"},
        engine_mode="hybrid",
        auth_server_url="http://127.0.0.1:9999",
        account_alias="Alice",
    )
    assert eng == "engine"
    assert seen == {
        "mode": "hybrid",
        "auth_server_url": "http://127.0.0.1:9999",
        "user_id": "12345",
        "headers": None,
    }


def test_summarize_invasion_rows_failures_and_planned(capsys):
    from hw_genie.commands.invasion import InvasionResult
    from hw_genie.runner import summarize_invasion

    ok = InvasionResult(
        chapter_id=CHAPTER_ID,
        bosses_won=8,
        items_bought=5,
        refreshes=2,
        team=(4054, 4014, 4052, 4051, 4050),
        rewards={"coin:1080": 288},
    )
    failed_res = InvasionResult(
        chapter_id=CHAPTER_ID, failed=1, last_error="invalidBattle (serverVersion 308)"
    )
    failed = summarize_invasion(
        [("Alice", (ok, None)), ("Bob", (failed_res, None)), ("Carol", (None, RuntimeError("boom")))]
    )
    assert failed == 2
    out = capsys.readouterr().out
    assert "Multi invasion summary" in out
    assert "Alice (invalidBattle" not in out
    assert "Bob (invasion failed: invalidBattle (serverVersion 308))" in out
    assert "Carol (boom)" in out
    failed_plan = summarize_invasion([("Alice", (ok, None))], dry_run=True)
    assert failed_plan == 0
    assert (
        "1 account(s) planned, ⏸ 0 interrupted, ❌ 0 failed."
        in capsys.readouterr().out
    )
    farmed = InvasionResult(
        chapter_id=CHAPTER_ID,
        bosses_won=5,
        max_wins=5,
        cycles=2,
        reached_max_wins=True,
    )
    assert summarize_invasion([("Alice", (farmed, None))]) == 0
    assert "farm 5/5 wins in 2 cycle(s)" in capsys.readouterr().out


def test_invasion_cli_help_and_multi_dispatch(monkeypatch, capsys):
    import sys

    import hw_genie.main as main_mod
    import hw_genie.runner as runner_mod

    monkeypatch.setattr(sys, "argv", ["hw-genie", "invasion", "--help"])
    with pytest.raises(SystemExit) as e:
        main_mod.main()
    assert e.value.code == 0
    out = capsys.readouterr().out
    assert "--dry-run" in out and "--chapter-id" in out and "--engine" in out
    assert "--stop-before-last" in out and "--surrender-before-last" in out
    assert "--farm" in out and "--max-wins" in out and "--battle-delay" in out

    captured: dict = {}

    monkeypatch.setattr(
        main_mod,
        "_preflight_multi_accounts",
        lambda accounts: (list(dict.fromkeys(accounts or [])), {}),
    )

    def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        captured["routine"] = routine
        captured["max_parallel"] = max_parallel
        captured["cooperative_wait"] = cooperative_wait
        return {acc: (None, None) for acc in accounts or []}

    monkeypatch.setattr(main_mod, "run_all_accounts", fake_run)
    monkeypatch.setattr("hw_genie.runner.summarize_invasion", lambda items, dry_run=False: 0)
    args = type(
        "A",
        (),
        {
            "mode": "invasion",
            "accounts": ["Alice"],
            "parallel": 4,
            "debug": False,
            "dry_run": True,
            "chapter_id": CHAPTER_ID,
            "engine": "hybrid",
            "auth_server_url": "http://127.0.0.1:8765",
            "stop_before_last": False,
            "surrender_before_last": False,
            "farm": False,
            "max_wins": None,
            "battle_delay": None,
        },
    )()
    main_mod.cmd_multi(args)
    assert captured["max_parallel"] == 1
    assert captured["cooperative_wait"] is True
    assert captured["routine"].func is runner_mod.invasion_routine
    assert captured["routine"].keywords == {
        "dry_run": True,
        "chapter_id": CHAPTER_ID,
        "engine": "hybrid",
        "auth_server_url": "http://127.0.0.1:8765",
        "stop_before_last": False,
        "surrender_before_last": False,
        "farm": False,
        "max_wins": None,
        "battle_delay": None,
    }


def test_cmd_invasion_raises_on_failure(monkeypatch):
    import hw_genie.main as main_mod
    from hw_genie.commands.invasion import InvasionResult
    from hw_genie.core.client import HWCliError

    monkeypatch.setattr(main_mod, "resolve_account", lambda account: "Alice")
    monkeypatch.setattr(main_mod, "_ensure_session", lambda args, account=None: {"x-auth-token": "t"})
    monkeypatch.setattr(main_mod, "HWClient", lambda headers: MagicMock())
    monkeypatch.setattr(
        "hw_genie.commands.invasion.run_invasion",
        lambda *a, **k: InvasionResult(chapter_id=CHAPTER_ID, error="boom"),
    )
    args = type(
        "A",
        (),
        {
            "account": "Alice",
            "dry_run": True,
            "chapter_id": CHAPTER_ID,
            "engine": "hybrid",
            "auth_server_url": "http://127.0.0.1:8765",
        },
    )()
    with pytest.raises(HWCliError, match="Invasion failed: boom"):
        main_mod.cmd_invasion(args)


def test_detect_invasion_kind_and_extract_unit_levels():
    from hw_genie.commands.invasion import detect_invasion_kind, extract_unit_levels

    titan_info = _info([], fragments={"4050": 3, "4010": 0, "4514": 2})
    assert detect_invasion_kind(titan_info) == "titan"
    assert extract_unit_levels(titan_info, "titan") == {4050: 3}
    assert extract_unit_levels(titan_info, "hero") == {}

    hero_info = _info([], fragments={"10": 3, "41": 0, "4050": 0})
    assert detect_invasion_kind(hero_info) == "hero"
    assert extract_unit_levels(hero_info, "hero") == {10: 3}

    assert detect_invasion_kind(_info([], fragments={"10": 0, "41": 3})) == "hero"
    assert detect_invasion_kind(_info([], fragments={"10": 0, "4050": 0})) is None
    assert detect_invasion_kind(_info([], fragments={"10": 3, "4050": 2})) is None
    assert detect_invasion_kind(_info([], fragments={})) is None


def test_resolve_chapter_id_uses_requested_active_or_event_id():
    from hw_genie.commands.invasion import InvasionReadError, resolve_chapter_id

    assert resolve_chapter_id(_info([], active_chapter=111), 222) == 222
    assert resolve_chapter_id(_hero_info([]), None) == CHAPTER_ID_HERO
    no_active = _hero_info([], active_chapter=0)
    assert resolve_chapter_id(no_active, None) == CHAPTER_ID_HERO
    weird = _info([], active_chapter=0)
    weird["id"] = 123
    with pytest.raises(InvasionReadError, match="--chapter-id"):
        resolve_chapter_id(weird, None)


def test_resolve_invasion_shop_picks_expected_kind(mock_client, mock_sleep):
    from hw_genie.commands.invasion import InvasionReadError, resolve_invasion_shop

    client, mock_call = mock_client
    mock_call.side_effect = [
        _res_from(TITAN_SHOP_ALL),
        _res_from(HERO_SHOP_ALL),
        _res_from(HERO_SHOP_ALL),
        _res_from({"9999": {"id": 9999, "slots": {}}}),
    ]

    assert resolve_invasion_shop(client, "titan") == (2064, "titan")
    assert resolve_invasion_shop(client, "hero") == (9967, "hero")
    assert resolve_invasion_shop(client) == (9967, "hero")
    with pytest.raises(InvasionReadError, match="no active Invasion shop"):
        resolve_invasion_shop(client)


def test_fetch_hero_powers_reads_direct_hero_map(mock_client, mock_sleep):
    from hw_genie.commands.invasion import fetch_hero_powers

    client, mock_call = mock_client
    mock_call.side_effect = [
        _res_from(
            {
                "4": {"id": 4, "power": 195000},
                "10": {"power": 187000},
                "bad": {"id": 0, "power": 100},
                "zero": {"id": 41, "power": 0},
            }
        )
    ]
    powers = fetch_hero_powers(client)
    assert powers == {4: 195000, 10: 187000}
    assert _call_names(mock_call) == [ApiAction.HERO_GET_ALL]


def test_fetch_hero_powers_filters_non_hero_and_rejects_empty(
    mock_client, mock_sleep
):
    from hw_genie.commands.invasion import InvasionReadError, fetch_hero_powers

    client, mock_call = mock_client
    mock_call.side_effect = [
        _res_from(
            {
                "4": {"id": 4, "type": "hero", "power": 1000},
                "5": {"id": 5, "type": "pet", "power": 999999},
                "9001": {"id": 9001, "type": "pet", "power": 999999},
                "6000": {"id": 6000, "power": 888888},
                "46": {"id": 46, "power": 500},
            }
        )
    ]
    assert fetch_hero_powers(client) == {4: 1000, 46: 500}

    for response in (
        {},
        # In-band id but explicit non-hero type: excluded by type, not id.
        {"5": {"id": 5, "type": "pet", "power": 999999}},
        # Out-of-band non-hero type and missing type: both excluded by id.
        {"9001": {"id": 9001, "type": "pet", "power": 999999}},
        {"6000": {"id": 6000, "power": 888888}},
    ):
        mock_call.reset_mock()
        mock_call.side_effect = [_res_from(response)]
        with pytest.raises(InvasionReadError, match="no valid hero entries"):
            fetch_hero_powers(client)


def test_select_battle_team_hero_prefers_power_then_level():
    from hw_genie.commands.invasion import select_battle_team

    levels = {10: 3, 41: 3, 4: 1, 46: 1, 2: 1, 16: 4}
    powers = {4: 195000, 46: 190000, 10: 187000, 2: 75000, 41: 38000, 16: 46000}
    assert select_battle_team(
        levels, kind="hero", hero_powers=powers
    ) == (4, 46, 10, 2, 16)
    # Same power falls back to fragment level then hero id.
    assert select_battle_team(
        {4: 1, 46: 2, 10: 1, 2: 1, 41: 1},
        kind="hero",
        hero_powers={4: 100, 46: 100, 10: 100, 2: 100, 41: 100},
    ) == (46, 2, 4, 10, 41)
    assert select_battle_team({4: 1, 46: 1}, kind="hero", hero_powers=powers) == ()


def test_dry_run_hero_detects_shop_team_and_desired_slots(mock_client, mock_sleep, capsys):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _hero_info(
        [_boss_payload(2623, wins=0)],
        fragments={"10": 3, "41": 3, "4": 1, "46": 1, "2": 1},
    )
    mock_call.side_effect = [
        _res_from(info),
        _res_from(HERO_SHOP_ALL),
        _res_from(HERO_POWERS),
        _res_from({"coin": {"1080": 110}}),
        _res_from(HERO_SHOP_ALL["9967"]),
    ]
    result = run_invasion(client, dry_run=True, account_alias="Alice")
    assert result.is_failure is False
    assert result.chapter_id == CHAPTER_ID_HERO
    assert result.battle_kind == "hero"
    assert result.shop_id == 9967
    assert result.team == (4, 46, 10, 2, 41)
    assert result.coin_balance == 110
    assert _call_names(mock_call) == [
        ApiAction.INVASION_GET_INFO,
        ApiAction.SHOP_GET_ALL,
        ApiAction.HERO_GET_ALL,
        ApiAction.INVENTORY_GET,
        ApiAction.SHOP_GET,
    ]
    calls = _all_calls(mock_call)
    shop_get = next(c for c in calls if c["name"] == ApiAction.SHOP_GET)
    assert shop_get["args"] == {"shopId": 9967}
    out = capsys.readouterr().out
    assert "kind=hero" in out
    assert "desired shop slots: [1, 2, 3]" in out


def test_hero_full_run_uses_hero_getter_and_omits_titan_spirit_fields(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _hero_info(
        [_boss_payload(2623, wins=0)],
        fragments={"10": 3, "41": 3, "4": 1, "46": 1, "2": 1},
    )
    complete = _hero_info(
        [_boss_payload(2623, wins=1)],
        fragments={"10": 3, "41": 3, "4": 2, "46": 2, "2": 1},
    )
    state = {"done": False}

    def fake_call(payload, **kwargs):
        call = payload["calls"][0]
        name = call["name"]
        if name == ApiAction.INVASION_GET_INFO:
            return _res_from(complete if state["done"] else info)
        if name == ApiAction.SHOP_GET_ALL:
            return _res_from(HERO_SHOP_ALL)
        if name == ApiAction.HERO_GET_ALL:
            return _res_from(HERO_POWERS)
        if name == ApiAction.INVASION_ROLL_EMBLEMS:
            return _res_from({"emblemIds": []})
        if name == ApiAction.INVENTORY_GET:
            return _res_from({"coin": {"1080": 0}})
        if name == ApiAction.SHOP_GET:
            assert call["args"] == {"shopId": 9967}
            return _res_from({"id": 9967, "slots": {}})
        if name == ApiAction.INVASION_BOSS_START:
            return _res_from(_battle(2623))
        if name == ApiAction.INVASION_BOSS_END:
            state["done"] = True
            return _res_from(
                {"replay": {}, "reward": {"coin": {"1080": 36}}, "exchangeLivesReward": None}
            )
        raise AssertionError(f"unexpected call: {name}")

    mock_call.side_effect = fake_call
    engine = _FakeEngine()
    result = run_invasion(client, engine=engine, account_alias="Alice")
    assert result.is_failure is False
    assert result.chapter_id == CHAPTER_ID_HERO
    assert result.battle_kind == "hero"
    assert result.shop_id == 9967
    assert result.bosses_won == 1
    assert result.team == (4, 46, 10, 2, 41)
    assert engine.config_getter == "get_invasion"
    calls = _all_calls(mock_call)
    boss_start = next(c for c in calls if c["name"] == ApiAction.INVASION_BOSS_START)
    assert boss_start["args"] == {
        "id": 2623,
        "chapterId": CHAPTER_ID_HERO,
        "heroes": [4, 46, 10, 2, 41],
        "favor": {},
    }
    names = [c["name"] for c in calls]
    assert ApiAction.HERO_GET_ALL in names
    assert ApiAction.SHOP_GET_ALL in names


def test_shop_phase_hero_buys_strongest_pair_first(mock_client, mock_sleep):
    from hw_genie.commands.invasion import InvasionResult, run_shop_phase

    client, mock_call = mock_client
    info = _hero_info(
        [_boss_payload(2623, wins=0)],
        fragments={"10": 3, "41": 3, "4": 1, "46": 1, "2": 1},
    )
    slots = {
        "1": {
            "id": 1,
            "reward": {"invasionFragmentHero": {"2": 1, "16": 1}},
            "bought": False,
            "cost": {"coin": {"1080": 24}},
        },
        "2": {
            "id": 2,
            "reward": {"invasionFragmentHero": {"4": 1, "46": 1}},
            "bought": False,
            "cost": {"coin": {"1080": 24}},
        },
    }
    updated = _hero_info(
        [_boss_payload(2623, wins=0)],
        fragments={"10": 3, "41": 3, "4": 2, "46": 2, "2": 1},
    )
    responses = iter(
        [
            _res_from({"coin": {"1080": 30}}),
            _res_from({"id": 9967, "slots": slots}),
            _res_from({"invasionFragmentHero": {"4": 1, "46": 1}}),
            _res_from(updated),
        ]
    )
    mock_call.side_effect = lambda *a, **k: next(responses)
    result = InvasionResult(chapter_id=CHAPTER_ID_HERO, battle_kind="hero", shop_id=9967)
    new_info = run_shop_phase(
        client,
        info,
        result,
        "",
        kind="hero",
        shop_id=9967,
        hero_powers={k: v["power"] for k, v in _hero_powers_by_id().items()},
    )
    assert new_info["fragments"]["4"] == 2
    assert result.items_bought == 1
    assert result.coins_spent == 24
    assert result.coin_balance == 6
    assert _call_names(mock_call) == [
        ApiAction.INVENTORY_GET,
        ApiAction.SHOP_GET,
        ApiAction.SHOP_BUY,
        ApiAction.INVASION_GET_INFO,
    ]
    calls = _all_calls(mock_call)
    shop_buy = next(c for c in calls if c["name"] == ApiAction.SHOP_BUY)
    assert shop_buy["args"]["shopId"] == 9967
    assert shop_buy["args"]["slot"] == 2


def _hero_powers_by_id() -> dict[int, dict]:
    return {int(k): v for k, v in HERO_POWERS.items()}


def test_stop_before_last_stops_without_reset(mock_client, mock_sleep, capsys):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info(
        [
            _boss_payload(2758, wins=1),
            _boss_payload(2759, wins=0, prev_defeated=True),
        ],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    mock_call.side_effect = [_res_from(info), _res_from(TITAN_SHOP_ALL)]
    result = run_invasion(
        client,
        chapter_id=CHAPTER_ID,
        engine=_FakeEngine(),
        stop_before_last=True,
    )
    assert result.is_failure is False
    assert result.stopped_before_last is True
    assert result.surrendered is False
    assert result.bosses_won == 0
    assert _call_names(mock_call) == [
        ApiAction.INVASION_GET_INFO,
        ApiAction.SHOP_GET_ALL,
    ]
    assert "Stopping before last boss 2759" in capsys.readouterr().out


def test_surrender_before_last_resets_chapter(mock_client, mock_sleep, capsys):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info(
        [
            _boss_payload(2758, wins=1),
            _boss_payload(2759, wins=0, prev_defeated=True),
        ],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    mock_call.side_effect = [
        _res_from(info),
        _res_from(TITAN_SHOP_ALL),
        _res_from(None),
    ]
    result = run_invasion(
        client,
        chapter_id=CHAPTER_ID,
        engine=_FakeEngine(),
        surrender_before_last=True,
    )
    assert result.is_failure is False
    assert result.stopped_before_last is True
    assert result.surrendered is True
    assert _call_names(mock_call) == [
        ApiAction.INVASION_GET_INFO,
        ApiAction.SHOP_GET_ALL,
        ApiAction.INVASION_RESET_CHAPTER,
    ]
    calls = _all_calls(mock_call)
    reset = next(c for c in calls if c["name"] == ApiAction.INVASION_RESET_CHAPTER)
    assert reset["args"] == {}
    assert all(
        c.kwargs.get("max_retries") == 0
        for c in mock_call.call_args_list
        if c.args[0]["calls"][0]["name"] == ApiAction.INVASION_RESET_CHAPTER
    )
    out = capsys.readouterr().out
    assert "Chapter surrendered" in out


def test_inactive_invasion_event_reports_error(mock_client, mock_sleep, capsys):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = {
        "id": 0,
        "actions": [],
        "fragments": {},
        "lives": 0,
        "activeChapterId": 0,
        "finishedChapters": [],
        "farmedChapters": [],
    }
    mock_call.side_effect = [_res_from(info)]
    result = run_invasion(client, dry_run=True)
    assert result.is_failure is True
    assert "not active" in (result.error or "")
    assert _call_names(mock_call) == [ApiAction.INVASION_GET_INFO]
    assert "Invasion event is not active" in capsys.readouterr().out


def test_js_bridge_post_job_sends_config_getter(monkeypatch):
    import json

    from hw_genie.battle.engine import JsBridgeBattleEngine

    seen: list[dict] = []

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'{"id": "job1"}'

    def fake_urlopen(req, timeout=5):
        seen.append(json.loads(req.data.decode("utf-8")))
        return FakeResp()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    eng = JsBridgeBattleEngine(
        "http://127.0.0.1:1", "u", config_getter="get_invasion"
    )
    job_id, _, _ = eng._post_job({"type": "invasion_boss_2623"})
    assert job_id == "job1"
    assert seen[-1] == {
        "account": "u",
        "battle": {"type": "invasion_boss_2623"},
        "configGetter": "get_invasion",
    }
    plain = JsBridgeBattleEngine("http://127.0.0.1:1", "u")
    plain._post_job({"type": "invasion_boss_2623"})
    assert "configGetter" not in seen[-1]


def test_cmd_invasion_forwards_stop_and_chapter_options(monkeypatch):
    import hw_genie.main as main_mod
    from hw_genie.commands.invasion import (
        DEFAULT_BATTLE_DELAY_SECONDS,
        InvasionResult,
    )

    captured: dict = {}
    build_calls: list = []
    monkeypatch.setattr(main_mod, "resolve_account", lambda account: "Alice")
    monkeypatch.setattr(main_mod, "_ensure_session", lambda args, account=None: {})
    monkeypatch.setattr(main_mod, "HWClient", lambda headers: MagicMock())
    monkeypatch.setattr(
        "hw_genie.commands.invasion.build_invasion_engine",
        lambda *a, **k: build_calls.append((a, k)) or None,
    )

    def fake_run(client, **kwargs):
        captured.update(kwargs)
        return InvasionResult(chapter_id=CHAPTER_ID_HERO)

    monkeypatch.setattr("hw_genie.commands.invasion.run_invasion", fake_run)
    args = type(
        "A",
        (),
        {
            "account": "Alice",
            "dry_run": True,
            "chapter_id": None,
            "engine": "hybrid",
            "auth_server_url": "http://127.0.0.1:8765",
            "stop_before_last": True,
            "surrender_before_last": False,
            "battle_delay": None,
        },
    )()
    main_mod.cmd_invasion(args)
    assert build_calls == []
    assert captured["dry_run"] is True
    assert captured["chapter_id"] is None
    assert captured["stop_before_last"] is True
    assert captured["surrender_before_last"] is False
    assert captured["battle_delay"] == DEFAULT_BATTLE_DELAY_SECONDS


def test_playwright_battle_js_resolves_config_storage_despite_ordinal_drift():
    from hw_genie.battle.engine import PLAYWRIGHT_BATTLE_JS

    assert "v.__class__ === game.BattleConfigStorage" in PLAYWRIGHT_BATTLE_JS
    assert "BattleConfigStorage getter " in PLAYWRIGHT_BATTLE_JS


def test_select_emblem_accepts_primitive_response(mock_client, mock_sleep):
    from hw_genie.commands.invasion import InvasionResult, _run_emblem_step

    client, mock_call = mock_client
    mock_call.side_effect = [
        _res_from({"emblemIds": [8003]}),
        _res_from(None),
    ]
    result = InvasionResult(chapter_id=CHAPTER_ID_HERO)
    _run_emblem_step(client, result, "")
    assert result.emblems_selected == [8003]
    assert _call_names(mock_call) == [
        ApiAction.INVASION_ROLL_EMBLEMS,
        ApiAction.INVASION_SELECT_EMBLEM,
    ]


def test_no_lives_stops_before_switching_chapter(mock_client, mock_sleep, capsys):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _hero_info([], lives=0, active_chapter=0)
    mock_call.side_effect = [_res_from(info)]
    result = run_invasion(client, engine=_FakeEngine())
    assert result.is_failure is True
    assert result.error == "no lives left"
    assert _call_names(mock_call) == [ApiAction.INVASION_GET_INFO]
    assert ApiAction.INVASION_SET_ACTIVE_CHAPTER not in _call_names(mock_call)
    assert "no lives left" in capsys.readouterr().out

    mock_call.reset_mock()
    matching_active = _hero_info([], lives=0, active_chapter=CHAPTER_ID_HERO)
    mock_call.side_effect = [_res_from(matching_active)]
    dry = run_invasion(client, dry_run=True)
    assert dry.is_failure is True
    assert dry.error == "no lives left"
    assert _call_names(mock_call) == [ApiAction.INVASION_GET_INFO]


def test_run_invasion_farm_reenters_and_aggregates(monkeypatch, mock_client, capsys):
    from hw_genie.commands import invasion

    client, mock_call = mock_client
    infos = iter(
        [
            _hero_info([_boss_payload(2624, wins=0)]),
            _hero_info([], lives=0, active_chapter=0),
        ]
    )
    monkeypatch.setattr(invasion, "fetch_invasion_info", lambda c: next(infos))
    cycle_results = [
        invasion.InvasionResult(
            chapter_id=CHAPTER_ID_HERO,
            bosses_won=3,
            items_bought=2,
            losses=1,
            lives_exhausted=True,
            error="lost boss 2629 and no lives left",
        ),
        invasion.InvasionResult(
            chapter_id=CHAPTER_ID_HERO,
            bosses_won=2,
            items_bought=1,
            chapter_completed=True,
        ),
    ]
    seen_runs: list[dict] = []

    def fake_run(client_arg, **kwargs):
        seen_runs.append(kwargs)
        return cycle_results.pop(0)

    monkeypatch.setattr(invasion, "run_invasion", fake_run)
    mock_call.side_effect = lambda payload, **kwargs: _res_from({"invasion": {}})
    result = invasion.run_invasion_farm(
        client, engine=_FakeEngine(), max_wins=5, account_alias="Alice"
    )
    assert result.is_failure is False
    assert result.cycles == 2
    assert result.bosses_won == 5
    assert result.items_bought == 3
    assert result.losses == 1
    assert result.max_wins == 5
    assert result.reached_max_wins is True
    assert [r["max_wins"] for r in seen_runs] == [5, 2]
    calls = _all_calls(mock_call)
    assert [c["name"] for c in calls] == [ApiAction.INVASION_SET_ACTIVE_CHAPTER]
    assert calls[0]["args"] == {"chapterId": CHAPTER_ID_HERO}
    out = capsys.readouterr().out
    assert "Invasion farm complete: 5/5" in out


def test_run_invasion_farm_reenters_first_when_closed(monkeypatch, mock_client):
    from hw_genie.commands import invasion

    client, mock_call = mock_client
    monkeypatch.setattr(
        invasion,
        "fetch_invasion_info",
        lambda c: _hero_info([], lives=0, active_chapter=0),
    )
    run_calls: list[dict] = []

    def fake_run(client_arg, **kwargs):
        run_calls.append(kwargs)
        return invasion.InvasionResult(
            chapter_id=CHAPTER_ID_HERO,
            bosses_won=1,
            chapter_completed=True,
        )

    monkeypatch.setattr(invasion, "run_invasion", fake_run)
    mock_call.side_effect = lambda payload, **kwargs: _res_from({"invasion": {}})
    result = invasion.run_invasion_farm(client, engine=_FakeEngine(), max_wins=1)
    assert result.is_failure is False
    assert result.bosses_won == 1
    assert result.cycles == 1
    calls = _all_calls(mock_call)
    assert [c["name"] for c in calls] == [ApiAction.INVASION_SET_ACTIVE_CHAPTER]
    assert calls[0]["args"] == {"chapterId": CHAPTER_ID_HERO}
    assert run_calls[0]["chapter_id"] == CHAPTER_ID_HERO
    assert all(
        c.kwargs.get("max_retries") == 0
        for c in mock_call.call_args_list
        if c.args[0]["calls"][0]["name"] == ApiAction.INVASION_SET_ACTIVE_CHAPTER
    )


def test_run_invasion_farm_stops_on_fatal_cycle_error(monkeypatch, mock_client):
    from hw_genie.commands import invasion

    client, mock_call = mock_client
    monkeypatch.setattr(
        invasion,
        "fetch_invasion_info",
        lambda c: _hero_info([_boss_payload(2624, wins=0)]),
    )

    def fake_run(client_arg, **kwargs):
        return invasion.InvasionResult(
            chapter_id=CHAPTER_ID_HERO,
            failed=1,
            last_error="invasion_bossEnd failed (invalidBattle)",
        )

    monkeypatch.setattr(invasion, "run_invasion", fake_run)
    result = invasion.run_invasion_farm(client, engine=_FakeEngine(), max_wins=5)
    assert result.is_failure is True
    assert "invalidBattle" in (result.last_error or "")
    assert _call_names(mock_call) == []


def test_run_invasion_farm_aborts_after_zero_win_cycles(monkeypatch, mock_client, capsys):
    from hw_genie.commands import invasion

    client, mock_call = mock_client
    monkeypatch.setattr(
        invasion,
        "fetch_invasion_info",
        lambda c: _hero_info([_boss_payload(2624, wins=0)]),
    )
    monkeypatch.setattr(
        invasion,
        "run_invasion",
        lambda client_arg, **kwargs: invasion.InvasionResult(
            chapter_id=CHAPTER_ID_HERO,
            lives_exhausted=True,
            error="lost boss 2624 and no lives left",
        ),
    )
    mock_call.side_effect = lambda payload, **kwargs: _res_from({"invasion": {}})
    result = invasion.run_invasion_farm(client, engine=_FakeEngine(), max_wins=5)
    assert result.is_failure is True
    assert "no boss wins" in (result.error or "")
    assert result.cycles == 3
    assert _call_names(mock_call).count(ApiAction.INVASION_SET_ACTIVE_CHAPTER) == 2
    assert "no boss wins" in capsys.readouterr().out


def test_farm_speed_limit_partial_wins_resets_zero_win_streak(
    monkeypatch, mock_client, capsys
):
    from hw_genie.commands import invasion

    client, mock_call = mock_client
    monkeypatch.setattr(
        invasion,
        "fetch_invasion_info",
        lambda c: _hero_info([_boss_payload(2624, wins=0)]),
    )
    zero_cycle = dict(
        chapter_id=CHAPTER_ID_HERO,
        lives_exhausted=True,
        error="lost boss 2624 and no lives left",
    )
    cycle_results = [
        invasion.InvasionResult(**zero_cycle),
        invasion.InvasionResult(**zero_cycle),
        invasion.InvasionResult(
            chapter_id=CHAPTER_ID_HERO,
            speed_limited=True,
            bosses_won=1,
            last_error="invasion speed limit reached",
            failed=1,
        ),
        invasion.InvasionResult(**zero_cycle),
        invasion.InvasionResult(**zero_cycle),
        invasion.InvasionResult(**zero_cycle),
    ]
    seen: list[dict] = []

    def fake_run(client_arg, **kwargs):
        seen.append(kwargs)
        return cycle_results.pop(0)

    monkeypatch.setattr(invasion, "run_invasion", fake_run)
    mock_call.side_effect = lambda payload, **kwargs: _res_from({"invasion": {}})
    result = invasion.run_invasion_farm(
        client,
        engine=_FakeEngine(),
        max_wins=5,
        speed_limit_wait=0,
    )
    assert len(seen) == 6
    assert result.bosses_won == 1
    assert result.cycles == 5
    assert result.is_failure is True
    assert "no boss wins in 3 consecutive farm cycles" in (result.error or "")
    assert "no boss wins" in capsys.readouterr().out


def test_run_invasion_farm_dry_run_defaults_to_59_and_plans_reentry(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.invasion import run_invasion_farm

    client, mock_call = mock_client
    info = _hero_info([], lives=0, active_chapter=0)
    mock_call.side_effect = [
        _res_from(info),
        _err_res("InternalError"),
        _res_from(info),
    ]
    result = run_invasion_farm(client, dry_run=True, account_alias="Alice")
    assert result.is_failure is False
    assert result.max_wins == 59
    assert result.chapter_id == CHAPTER_ID_HERO
    assert _call_names(mock_call) == [
        ApiAction.INVASION_GET_INFO,
        ApiAction.QUEST_GET_ALL,
        ApiAction.INVASION_GET_INFO,
    ]
    out = capsys.readouterr().out
    assert "Farm target: 59 win(s)" in out
    assert "would re-enter chapter" in out
    assert "Dry-run: no Invasion operations executed." in out


def test_run_invasion_max_wins_stops_mid_chapter(mock_client, mock_sleep):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    state = {"wins": 0}

    def info_for_state() -> dict:
        if state["wins"] >= 1:
            actions = [
                _boss_payload(2758, wins=1),
                _boss_payload(2759, wins=0, prev_defeated=True),
            ]
        else:
            actions = [
                _boss_payload(2758, wins=0),
                _boss_payload(2759, wins=0, prev_defeated=False),
            ]
        return _info(
            actions,
            fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
        )

    def fake_call(payload, **kwargs):
        call = payload["calls"][0]
        name = call["name"]
        if name == ApiAction.INVASION_GET_INFO:
            return _res_from(info_for_state())
        if name == ApiAction.SHOP_GET_ALL:
            return _res_from(TITAN_SHOP_ALL)
        if name == ApiAction.INVASION_ROLL_EMBLEMS:
            return _res_from({"emblemIds": []})
        if name == ApiAction.INVENTORY_GET:
            return _res_from({"coin": {"1080": 0}})
        if name == ApiAction.SHOP_GET:
            return _res_from({"id": 2064, "slots": {}})
        if name == ApiAction.INVASION_BOSS_START:
            return _res_from(_battle(int(call["args"]["id"])))
        if name == ApiAction.INVASION_BOSS_END:
            state["wins"] += 1
            return _res_from({"replay": {}, "reward": {"coin": {"1080": 36}}})
        raise AssertionError(f"unexpected call: {name}")

    mock_call.side_effect = fake_call
    engine = _FakeEngine()
    result = run_invasion(
        client,
        chapter_id=CHAPTER_ID,
        engine=engine,
        max_wins=1,
    )
    assert result.is_failure is False
    assert result.bosses_won == 1
    assert result.reached_max_wins is True
    assert result.chapter_completed is False
    assert result.max_wins == 1
    names = _call_names(mock_call)
    assert names.count(ApiAction.INVASION_BOSS_START) == 1
    assert names.count(ApiAction.INVASION_BOSS_END) == 1


def test_cmd_invasion_rejects_max_wins_without_farm(monkeypatch, capsys):
    import hw_genie.main as main_mod

    args = type("A", (), {"account": "Alice", "max_wins": 5, "farm": False})()
    with pytest.raises(SystemExit) as exc:
        main_mod.cmd_invasion(args)
    assert exc.value.code == 2
    assert "--max-wins requires --farm" in capsys.readouterr().err


def test_cmd_invasion_farm_forwards_to_farm_runner(monkeypatch):
    import hw_genie.main as main_mod
    from hw_genie.commands.invasion import InvasionResult

    captured: dict = {}
    build_calls: list = []
    monkeypatch.setattr(main_mod, "resolve_account", lambda account: "Alice")
    monkeypatch.setattr(main_mod, "_ensure_session", lambda args, account=None: {})
    monkeypatch.setattr(main_mod, "HWClient", lambda headers: MagicMock())
    monkeypatch.setattr(
        "hw_genie.commands.invasion.build_invasion_engine",
        lambda *a, **k: build_calls.append((a, k)) or None,
    )

    def fake_farm(client, **kwargs):
        captured.update(kwargs)
        return InvasionResult(chapter_id=CHAPTER_ID_HERO, max_wins=3)

    monkeypatch.setattr("hw_genie.commands.invasion.run_invasion_farm", fake_farm)
    args = type(
        "A",
        (),
        {
            "account": "Alice",
            "dry_run": True,
            "chapter_id": None,
            "engine": "hybrid",
            "auth_server_url": "http://127.0.0.1:8765",
            "stop_before_last": False,
            "surrender_before_last": False,
            "farm": True,
            "max_wins": 3,
            "battle_delay": 7.5,
        },
    )()
    main_mod.cmd_invasion(args)
    assert build_calls == []
    assert captured["dry_run"] is True
    assert captured["chapter_id"] is None
    assert captured["max_wins"] == 3
    assert captured["battle_delay"] == 7.5


def test_event_with_id_is_active_even_before_chapter_entry(
    monkeypatch, mock_client, capsys
):
    from hw_genie.commands import invasion

    client, mock_call = mock_client
    info = _hero_info([], fragments={}, lives=3, active_chapter=0)
    infos = iter([info, info])
    monkeypatch.setattr(invasion, "fetch_invasion_info", lambda c: next(infos))
    run_calls: list[dict] = []

    def fake_run(client_arg, **kwargs):
        run_calls.append(kwargs)
        return invasion.InvasionResult(chapter_id=CHAPTER_ID_HERO, bosses_won=1)

    monkeypatch.setattr(invasion, "run_invasion", fake_run)
    mock_call.side_effect = lambda payload, **kwargs: _res_from({"invasion": {}})
    assert invasion._event_inactive(info) is False
    result = invasion.run_invasion_farm(client, engine=_FakeEngine(), max_wins=1)
    assert result.is_failure is False
    assert result.bosses_won == 1
    calls = _all_calls(mock_call)
    assert [c["name"] for c in calls] == [ApiAction.INVASION_SET_ACTIVE_CHAPTER]
    assert calls[0]["args"] == {"chapterId": CHAPTER_ID_HERO}
    assert run_calls[0]["chapter_id"] == CHAPTER_ID_HERO


def test_battle_delay_sleeps_before_boss_end(mock_client, mock_sleep):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    responses = iter(
        [
            _res_from(info),
            _res_from(TITAN_SHOP_ALL),
            _res_from({"emblemIds": []}),
            _res_from({"coin": {"1080": 0}}),
            _res_from({"id": 2064, "slots": {}}),
            _res_from(info),
            _res_from(_battle(2758)),
            _res_from({"replay": {}, "reward": {"coin": {"1080": 36}}}),
            _res_from(info),
        ]
    )
    events: list[tuple[str, object]] = []

    def recording_sleep(seconds):
        events.append(("sleep", seconds))

    def recording_call(payload, **kwargs):
        events.append(("call", payload["calls"][0]["name"]))
        return next(responses)

    mock_sleep.side_effect = recording_sleep
    mock_call.side_effect = recording_call
    result = run_invasion(
        client,
        chapter_id=CHAPTER_ID,
        engine=_FakeEngine(),
        battle_delay=7.5,
    )
    assert result.is_failure is True  # chapter still incomplete after fake info
    delay_indices = [
        i
        for i, (kind, value) in enumerate(events)
        if kind == "sleep" and value == 0.5
    ]
    boss_end_indices = [
        i
        for i, (kind, value) in enumerate(events)
        if kind == "call" and value == ApiAction.INVASION_BOSS_END
    ]
    assert len(delay_indices) >= 15
    assert boss_end_indices
    assert max(delay_indices) < boss_end_indices[0]


def test_speed_limit_not_available_waits_and_retries(mock_client, mock_sleep):
    from hw_genie.battle.engine import BattleEstimate
    from hw_genie.commands.invasion import _end_boss_battle

    client, mock_call = mock_client
    desc = "We detected an abnormal speed of completing invasion on your account."
    limit_res = MagicMock()
    limit_res.is_success = False
    limit_res.status = ResponseStatus.ERROR
    limit_res.error_name = "NotAvailable"
    limit_res.detail = {"name": "NotAvailable", "description": desc}
    mock_call.side_effect = [
        limit_res,
        _res_from({"replay": {}, "reward": {"coin": {"1080": 36}}}),
    ]
    est = BattleEstimate(
        win=True,
        stars=3,
        progress=[
            {"attackers": {"heroes": {"0": {"hp": 1, "isDead": False}}}}
        ],
        server_version=308,
    )
    response = _end_boss_battle(
        client,
        2630,
        est,
        "",
        battle_delay=0,
        speed_limit_wait=12.0,
        speed_limit_retries=1,
    )
    assert response["reward"]["coin"]["1080"] == 36
    chunks = [c.args[0] for c in mock_sleep.call_args_list if c.args and c.args[0] == 0.5]
    assert len(chunks) >= 24
    assert _call_names(mock_call).count(ApiAction.INVASION_BOSS_END) == 2


def test_send_refreshes_auth_on_expired_session(
    mock_client, mock_sleep, monkeypatch
):
    from hw_genie.commands.invasion import _send, attach_auth_refresher
    from hw_genie.core.client import HWAuthError

    client, mock_call = mock_client
    client.update_headers({"x-auth-token": "old"})
    tokens = iter(
        [
            {"x-auth-token": "old"},
            {"x-auth-token": "old"},
            {"x-auth-token": "new"},
        ]
    )

    def fake_load(alias, fresh=False):
        return next(tokens)

    monkeypatch.setattr("hw_genie.commands.invasion.load_session_headers", fake_load)
    attach_auth_refresher(client, "Alice")
    ok = _res_from({"ok": True})
    mock_call.side_effect = [HWAuthError("expired"), ok]
    result = _send(client, ApiAction.INVASION_GET_INFO)
    assert result is ok
    assert mock_call.call_count == 2
    assert client.headers["x-auth-token"] == "new"
    sleeps = [c.args[0] for c in mock_sleep.call_args_list if c.args]
    assert sleeps.count(0.5) >= 8


def test_hero_shop_allows_upgrades_below_five_heroes():
    from hw_genie.commands.invasion import _desired_slot_key

    levels = {10: 3, 41: 3}
    powers = {
        10: 187000,
        41: 38000,
        4: 189000,
        46: 189000,
        2: 75000,
        17: 45000,
    }
    upgrade_slot = {
        "id": 1,
        "reward": {"invasionFragmentHero": {"10": 2, "41": 2}},
        "bought": False,
        "cost": {"coin": {"1080": 32}},
    }
    new_pair_slot = {
        "id": 2,
        "reward": {"invasionFragmentHero": {"4": 1, "46": 1}},
        "bought": False,
        "cost": {"coin": {"1080": 32}},
    }
    low_pair_slot = {
        "id": 3,
        "reward": {"invasionFragmentHero": {"2": 1, "17": 1}},
        "bought": False,
        "cost": {"coin": {"1080": 32}},
    }
    k_upgrade = _desired_slot_key(1, upgrade_slot, levels, (), "hero", powers)
    k_new = _desired_slot_key(2, new_pair_slot, levels, (), "hero", powers)
    k_low = _desired_slot_key(3, low_pair_slot, levels, (), "hero", powers)
    assert k_upgrade is not None
    assert k_upgrade < k_new < k_low
    # レベル7到達済みの強化枠は対象外。
    maxed = {10: 7, 41: 7}
    assert _desired_slot_key(1, upgrade_slot, maxed, (), "hero", powers) is None


def test_farm_reenters_after_insufficient_units(monkeypatch, mock_client, capsys):
    from hw_genie.commands import invasion

    client, mock_call = mock_client
    monkeypatch.setattr(
        invasion,
        "fetch_invasion_info",
        lambda c: _hero_info([_boss_payload(2623, wins=0)]),
    )
    cycles = [
        invasion.InvasionResult(
            chapter_id=CHAPTER_ID_HERO,
            insufficient_units=True,
            last_error="need 5 unlocked heroes (have 4)",
            failed=1,
        ),
        invasion.InvasionResult(
            chapter_id=CHAPTER_ID_HERO,
            bosses_won=1,
            chapter_completed=True,
        ),
    ]
    seen: list[dict] = []

    def fake_run(client_arg, **kwargs):
        seen.append(kwargs)
        return cycles.pop(0)

    monkeypatch.setattr(invasion, "run_invasion", fake_run)
    mock_call.side_effect = lambda payload, **kwargs: _res_from({"invasion": {}})
    result = invasion.run_invasion_farm(client, engine=_FakeEngine(), max_wins=1)
    assert result.is_failure is False
    assert result.bosses_won == 1
    assert result.failed == 0
    assert result.cycles == 2
    calls = _all_calls(mock_call)
    assert [c["name"] for c in calls] == [ApiAction.INVASION_SET_ACTIVE_CHAPTER]
    assert len(seen) == 2


def test_farm_speed_limit_waits_and_retries_same_chapter(
    monkeypatch, mock_client, mock_sleep, capsys
):
    from hw_genie.commands import invasion

    client, mock_call = mock_client
    monkeypatch.setattr(
        invasion,
        "fetch_invasion_info",
        lambda c: _hero_info([_boss_payload(2623, wins=0)]),
    )
    cycles = [
        invasion.InvasionResult(
            chapter_id=CHAPTER_ID_HERO,
            speed_limited=True,
            last_error="invasion speed limit reached",
            failed=1,
        ),
        invasion.InvasionResult(
            chapter_id=CHAPTER_ID_HERO,
            bosses_won=1,
            chapter_completed=True,
        ),
    ]
    seen: list[dict] = []

    def fake_run(client_arg, **kwargs):
        seen.append(kwargs)
        return cycles.pop(0)

    monkeypatch.setattr(invasion, "run_invasion", fake_run)
    result = invasion.run_invasion_farm(client, engine=_FakeEngine(), max_wins=1)
    assert result.is_failure is False
    assert result.bosses_won == 1
    assert result.failed == 0
    assert result.cycles == 1
    assert len(seen) == 2
    assert seen[0]["speed_limit_retries"] == 2
    assert seen[1]["speed_limit_retries"] == 0
    assert seen[1]["battle_delay"] == 45
    assert _call_names(mock_call) == []
    chunks = [c.args[0] for c in mock_sleep.call_args_list if c.args and c.args[0] == 0.5]
    assert len(chunks) >= 240
    out = capsys.readouterr().out
    assert "retrying same chapter" in out


def test_run_invasion_stops_after_repeated_losses_without_life_loss(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2630, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )

    def fake_call(payload, **kwargs):
        call = payload["calls"][0]
        name = call["name"]
        if name == ApiAction.INVASION_GET_INFO:
            return _res_from(info)
        if name == ApiAction.SHOP_GET_ALL:
            return _res_from(TITAN_SHOP_ALL)
        if name == ApiAction.INVASION_ROLL_EMBLEMS:
            return _res_from({"emblemIds": []})
        if name == ApiAction.INVENTORY_GET:
            return _res_from({"coin": {"1080": 0}})
        if name == ApiAction.SHOP_GET:
            return _res_from({"id": 2064, "slots": {}})
        if name == ApiAction.INVASION_BOSS_START:
            return _res_from(_battle(2630))
        if name == ApiAction.INVASION_BOSS_END:
            return _res_from({"replay": {}, "reward": {}})
        raise AssertionError(f"unexpected call: {name}")

    mock_call.side_effect = fake_call
    engine = _FakeEngine(win=False, stars=0)
    result = run_invasion(client, chapter_id=CHAPTER_ID, engine=engine)
    assert result.boss_stalled is True
    assert result.losses == 3
    assert "3 times in a row" in (result.error or "")
    names = _call_names(mock_call)
    assert names.count(ApiAction.INVASION_BOSS_START) == 3
    assert names.count(ApiAction.INVASION_BOSS_END) == 3


def test_farm_reenters_after_boss_stalled(monkeypatch, mock_client, capsys):
    from hw_genie.commands import invasion

    client, mock_call = mock_client
    monkeypatch.setattr(
        invasion,
        "fetch_invasion_info",
        lambda c: _hero_info([_boss_payload(2630, wins=0)]),
    )
    cycles = [
        invasion.InvasionResult(
            chapter_id=CHAPTER_ID_HERO,
            bosses_won=7,
            boss_stalled=True,
            error="lost boss 2630 3 times in a row; re-enter chapter to continue",
        ),
        invasion.InvasionResult(
            chapter_id=CHAPTER_ID_HERO,
            bosses_won=1,
        ),
    ]
    monkeypatch.setattr(invasion, "run_invasion", lambda c, **k: cycles.pop(0))
    mock_call.side_effect = lambda payload, **kwargs: _res_from({"invasion": {}})
    result = invasion.run_invasion_farm(client, engine=_FakeEngine(), max_wins=8)
    assert result.is_failure is False
    assert result.bosses_won == 8
    assert result.cycles == 2
    assert _call_names(mock_call) == [ApiAction.INVASION_SET_ACTIVE_CHAPTER]
    out = capsys.readouterr().out
    assert "Invasion farm complete: 8/8" in out


def test_detect_invasion_win_progress_and_complete():
    from hw_genie.commands.invasion import detect_invasion_win_progress

    season_reward = {
        "battlePassExp": {"154": 300},
        "coin": {"3121001120": 5},
    }
    quests = [
        {"id": 3130900009, "state": 2, "progress": 32, "reward": season_reward},
        {"id": 3130900010, "state": 1, "progress": 32, "reward": season_reward},
        {"id": 3130900017, "state": 1, "progress": 0, "reward": {"coin": {"3121001126": 100}}},
    ]
    assert detect_invasion_win_progress(quests, 3121000034) == 32
    # 勝利数クエスト群が全て受取済みで消えていても、同イベント系クエストが残っていれば完了扱い。
    complete_quests = [
        {"id": 3130900017, "state": 1, "progress": 0, "reward": {"coin": {"3121001126": 100}}},
        {"id": 3130900031, "state": 1, "progress": 1200, "reward": {"coin": {"3121001120": 3}}},
    ]
    assert detect_invasion_win_progress(complete_quests, 3121000034) == 59
    # questGetAll 成功でイベント系クエストが 0 件ならクエスト完了（59 到達）扱い。
    assert detect_invasion_win_progress([{"id": 1, "reward": {"coin": {"9": 1}}}], 3121000034) == 59
    assert detect_invasion_win_progress([], 3121000034) == 59
    # イベント ID が無い場合のみ判定不能。
    assert detect_invasion_win_progress([], 0) is None


def test_resolve_farm_target_uses_remaining_quest_wins(mock_client, mock_sleep):
    from hw_genie.commands.invasion import resolve_farm_target

    client, mock_call = mock_client
    info = _hero_info([_boss_payload(2623, wins=0)])
    season_reward = {"battlePassExp": {"154": 300}, "coin": {"3121001120": 5}}
    quests = [
        {"id": 3130900009, "state": 1, "progress": 32, "reward": season_reward},
        {"id": 3130900010, "state": 1, "progress": 32, "reward": season_reward},
        {"id": 3130900017, "state": 1, "progress": 0, "reward": {"coin": {"3121001126": 100}}},
    ]
    mock_call.side_effect = [_res_from(info), _res_from(quests)]
    assert resolve_farm_target(client, None) == (27, 32, "quest")
    # 明示指定は API を読まずにそのまま使う。
    mock_call.reset_mock()
    assert resolve_farm_target(client, 5) == (5, None, "option")
    assert mock_call.call_count == 0


def test_run_invasion_farm_skips_when_quest_already_complete(
    monkeypatch, mock_client, capsys
):
    from hw_genie.commands import invasion

    client, mock_call = mock_client
    monkeypatch.setattr(
        invasion, "resolve_farm_target", lambda c, m: (0, 59, "quest")
    )
    called = []
    monkeypatch.setattr(
        invasion, "run_invasion", lambda c, **k: called.append(k)
    )
    result = invasion.run_invasion_farm(client, account_alias="Alice")
    assert result.is_failure is False
    assert result.max_wins == 0
    assert result.reached_max_wins is True
    assert called == []
    assert _call_names(mock_call) == []
    out = capsys.readouterr().out
    assert "already complete" in out


def test_summarize_invasion_quest_complete_note(capsys):
    from hw_genie.commands.invasion import InvasionResult
    from hw_genie.runner import summarize_invasion

    res = InvasionResult(
        chapter_id=CHAPTER_ID_HERO,
        max_wins=0,
        reached_max_wins=True,
    )
    assert summarize_invasion([("Alice", (res, None))]) == 0
    assert "win quest already complete" in capsys.readouterr().out


def test_bridge_timeout_retries_battle_simulation(mock_client, mock_sleep):
    from hw_genie.battle.engine import BridgeTimeoutError
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    responses = iter(
        [
            _res_from(info),
            _res_from(TITAN_SHOP_ALL),
            _res_from({"emblemIds": []}),
            _res_from({"coin": {"1080": 0}}),
            _res_from({"id": 2064, "slots": {}}),
            _res_from(info),
            _res_from(_battle(2758)),
            _res_from({"replay": {}, "reward": {"coin": {"1080": 36}}}),
            _res_from(info),
        ]
    )
    mock_call.side_effect = lambda *a, **k: next(responses)

    class FlakyEngine(_FakeEngine):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def calc(self, battle: dict) -> BattleEstimate:
            self.calls += 1
            if self.calls == 1:
                raise BridgeTimeoutError(
                    "userscript did not finish battle within 30.0s (job queue stalled)"
                )
            return super().calc(battle)

    engine = FlakyEngine()
    result = run_invasion(
        client, chapter_id=CHAPTER_ID, engine=engine, battle_delay=0
    )
    assert result.bosses_won == 1
    assert engine.calls == 2
    chunks = [c.args[0] for c in mock_sleep.call_args_list if c.args and c.args[0] == 0.5]
    assert len(chunks) >= 20


def test_chapter_already_complete_requires_matching_active_chapter():
    from hw_genie.commands.invasion import _chapter_already_complete

    other_active = _info([_boss_payload(2758, wins=1)], active_chapter=111)
    assert _chapter_already_complete(other_active, CHAPTER_ID) is False
    assert _chapter_already_complete(other_active, 111) is True
    closed = _info([], active_chapter=111)
    closed["finishedChapters"] = [str(CHAPTER_ID)]
    assert _chapter_already_complete(closed, CHAPTER_ID) is False
    closed["activeChapterId"] = 0
    assert _chapter_already_complete(closed, CHAPTER_ID) is True


def test_switch_chapter_from_other_completed_active_chapter(
    mock_client, mock_sleep
):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    old_info = _info([_boss_payload(2758, wins=1)], active_chapter=111)
    complete_info = _info([_boss_payload(2758, wins=1)], active_chapter=CHAPTER_ID)
    mock_call.side_effect = [
        _res_from(old_info),
        _res_from({"invasion": complete_info}),
        _res_from(complete_info),
    ]
    result = run_invasion(client, chapter_id=CHAPTER_ID, engine=_FakeEngine())
    assert result.already_complete is True
    assert result.is_failure is False
    names = _call_names(mock_call)
    assert names == [
        ApiAction.INVASION_GET_INFO,
        ApiAction.INVASION_SET_ACTIVE_CHAPTER,
        ApiAction.INVASION_GET_INFO,
    ]
    set_call = next(
        c for c in _all_calls(mock_call) if c["name"] == ApiAction.INVASION_SET_ACTIVE_CHAPTER
    )
    assert set_call["args"] == {"chapterId": CHAPTER_ID}


@pytest.mark.parametrize("dry_run", [False, True])
def test_unresolved_chapter_id_fails_with_hint(mock_client, mock_sleep, capsys, dry_run):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info([], active_chapter=0)
    info["id"] = 123
    mock_call.side_effect = [_res_from(info)]
    result = run_invasion(client, dry_run=dry_run, engine=_FakeEngine())
    assert result.is_failure is True
    assert "--chapter-id" in (result.error or "")
    assert _call_names(mock_call) == [ApiAction.INVASION_GET_INFO]
    assert "--chapter-id" in capsys.readouterr().out


@pytest.mark.parametrize("dry_run", [False, True])
def test_farm_unresolved_chapter_id_fails_with_hint(
    mock_client, mock_sleep, capsys, dry_run
):
    from hw_genie.commands.invasion import run_invasion_farm

    client, mock_call = mock_client
    info = _info([], active_chapter=0)
    info["id"] = 123
    mock_call.side_effect = [_res_from(info), _res_from(info)]
    result = run_invasion_farm(
        client, dry_run=dry_run, max_wins=1, engine=_FakeEngine()
    )
    assert result.is_failure is True
    assert "--chapter-id" in (result.error or "")
    assert ApiAction.INVASION_SET_ACTIVE_CHAPTER not in _call_names(mock_call)
    assert "--chapter-id" in capsys.readouterr().out


def test_resolve_farm_target_quest_complete_and_rpc_failure(mock_client, mock_sleep):
    from hw_genie.commands.invasion import resolve_farm_target

    client, mock_call = mock_client
    info = _hero_info([_boss_payload(2623, wins=0)])
    mock_call.side_effect = [_res_from(info), _res_from([])]
    assert resolve_farm_target(client, None) == (0, 59, "quest")

    mock_call.reset_mock()
    mock_call.side_effect = [_res_from(info), _err_res("InternalError")]
    assert resolve_farm_target(client, None) == (59, None, "fallback")

    mock_call.reset_mock()
    mock_call.side_effect = [_res_from(info), _unexpected_res("network_or_parse_error")]
    assert resolve_farm_target(client, None) == (59, None, "fallback")


def test_run_invasion_cancel_before_loop_stops_cleanly(mock_client, mock_sleep):
    from hw_genie import runner
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    mock_call.side_effect = [_res_from(info), _res_from(TITAN_SHOP_ALL)]
    runner.request_cancel()
    try:
        result = run_invasion(
            client, chapter_id=CHAPTER_ID, engine=_FakeEngine(), battle_delay=0
        )
    finally:
        runner.reset_cancel()
    assert result.interrupted is True
    assert result.is_failure is False
    assert result.error is None
    assert result.bosses_won == 0
    assert ApiAction.INVASION_BOSS_START not in _call_names(mock_call)


def test_run_invasion_cancel_preserves_partial_result(
    mock_client, mock_sleep, monkeypatch
):
    from hw_genie.commands import invasion

    client, mock_call = mock_client
    state = {"won": False, "cancel": False}
    info = _info(
        [
            _boss_payload(2758, wins=0),
            _boss_payload(2759, wins=0, prev_defeated=False),
        ],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    after = _info(
        [
            _boss_payload(2758, wins=1),
            _boss_payload(2759, wins=0, prev_defeated=True),
        ],
        fragments={"4050": 4, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    slots = {
        "1": {
            "id": 1,
            "reward": {"invasionFragmentTitan": {"4050": 1, "4051": 1}},
            "bought": False,
            "cost": {"coin": {"1080": 24}},
        }
    }

    def fake_call(payload, **kwargs):
        call = payload["calls"][0]
        name = call["name"]
        if name == ApiAction.INVASION_GET_INFO:
            return _res_from(after if state["won"] else info)
        if name == ApiAction.SHOP_GET_ALL:
            return _res_from(TITAN_SHOP_ALL)
        if name == ApiAction.INVASION_ROLL_EMBLEMS:
            return _res_from({"emblemIds": []})
        if name == ApiAction.INVENTORY_GET:
            return _res_from({"coin": {"1080": 40 if state["won"] else 30}})
        if name == ApiAction.SHOP_GET:
            return _res_from({"id": 2064, "slots": slots})
        if name == ApiAction.SHOP_BUY:
            return _res_from({"invasionFragmentTitan": {"4050": 1, "4051": 1}})
        if name == ApiAction.INVASION_BOSS_START:
            return _res_from(_battle(2758))
        if name == ApiAction.INVASION_BOSS_END:
            state["won"] = True
            state["cancel"] = True
            return _res_from({"replay": {}, "reward": {"coin": {"1080": 36}}})
        raise AssertionError(f"unexpected call: {name}")

    monkeypatch.setattr(invasion, "_cancel_requested", lambda: state["cancel"])
    mock_call.side_effect = fake_call
    result = invasion.run_invasion(
        client, chapter_id=CHAPTER_ID, engine=_FakeEngine(), battle_delay=0
    )
    assert result.interrupted is True
    assert result.is_failure is False
    assert result.error is None
    assert result.bosses_won == 1
    assert result.items_bought == 1
    assert result.losses == 0


def test_emblem_step_cancel_before_select_sends_no_select(
    mock_client, mock_sleep, monkeypatch
):
    from hw_genie.commands import invasion

    client, mock_call = mock_client
    mock_call.side_effect = [_res_from({"emblemIds": [8001]})]
    flags = iter([False, True])
    monkeypatch.setattr(invasion, "_cancel_requested", lambda: next(flags, True))
    result = invasion.InvasionResult(chapter_id=CHAPTER_ID)
    with pytest.raises(invasion.InvasionInterruptedError):
        invasion._run_emblem_step(client, result, "")
    assert _call_names(mock_call) == [ApiAction.INVASION_ROLL_EMBLEMS]
    assert result.emblems_selected == []


def test_shop_phase_cancel_at_start_sends_no_rpc(
    mock_client, mock_sleep, monkeypatch
):
    from hw_genie.commands import invasion

    client, mock_call = mock_client
    info = _info([_boss_payload(2758, wins=0)])
    monkeypatch.setattr(invasion, "_cancel_requested", lambda: True)
    result = invasion.InvasionResult(chapter_id=CHAPTER_ID)
    with pytest.raises(invasion.InvasionInterruptedError):
        invasion.run_shop_phase(client, info, result, "", shop_id=2064)
    assert _call_names(mock_call) == []


def test_shop_phase_cancel_during_purchase_loop_stops_before_next_buy(
    mock_client, mock_sleep, monkeypatch
):
    from hw_genie.commands import invasion

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    slots = {
        "1": {
            "id": 1,
            "reward": {"invasionFragmentTitan": {"4050": 1}},
            "bought": False,
            "cost": {"coin": {"1080": 12}},
        },
        "2": {
            "id": 2,
            "reward": {"invasionFragmentTitan": {"4051": 1}},
            "bought": False,
            "cost": {"coin": {"1080": 12}},
        },
    }
    mock_call.side_effect = [
        _res_from({"coin": {"1080": 100}}),
        _res_from({"id": 2064, "slots": slots}),
        _res_from({"invasionFragmentTitan": {"4050": 1}}),
    ]
    flags = iter([False, False, False, False, True])
    monkeypatch.setattr(invasion, "_cancel_requested", lambda: next(flags, True))
    result = invasion.InvasionResult(chapter_id=CHAPTER_ID)
    with pytest.raises(invasion.InvasionInterruptedError):
        invasion.run_shop_phase(client, info, result, "", shop_id=2064)
    assert _call_names(mock_call).count(ApiAction.SHOP_BUY) == 1
    assert ApiAction.SHOP_REFRESH not in _call_names(mock_call)
    assert result.items_bought == 1


def test_cancel_after_shop_stops_before_boss_start(
    mock_client, mock_sleep, monkeypatch
):
    from hw_genie.commands import invasion

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    state = {"cancel": False}

    def fake_call(payload, **kwargs):
        call = payload["calls"][0]
        if call["name"] == ApiAction.INVASION_GET_INFO:
            return _res_from(info)
        if call["name"] == ApiAction.SHOP_GET_ALL:
            return _res_from(TITAN_SHOP_ALL)
        if call["name"] == ApiAction.INVASION_ROLL_EMBLEMS:
            return _res_from({"emblemIds": []})
        raise AssertionError(f"unexpected call: {call['name']}")

    def fake_shop(client_arg, info_arg, result_arg, prefix, targets, **kwargs):
        state["cancel"] = True
        return info

    monkeypatch.setattr(invasion, "run_shop_phase", fake_shop)
    monkeypatch.setattr(
        invasion, "_cancel_requested", lambda: state["cancel"]
    )
    mock_call.side_effect = fake_call
    result = invasion.run_invasion(
        client, chapter_id=CHAPTER_ID, engine=_FakeEngine(), battle_delay=0
    )
    assert result.interrupted is True
    assert result.is_failure is False
    assert result.error is None
    names = _call_names(mock_call)
    assert ApiAction.INVASION_BOSS_START not in names
    assert ApiAction.INVASION_BOSS_END not in names


def test_shop_buy_not_enough_stops_purchases(mock_client, mock_sleep):
    from hw_genie.commands.invasion import InvasionResult, run_shop_phase

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    slot = {
        "id": 1,
        "reward": {"invasionFragmentTitan": {"4050": 1, "4051": 1}},
        "bought": False,
        "cost": {"coin": {"1080": 24}},
    }
    mock_call.side_effect = [
        _res_from({"coin": {"1080": 40}}),
        _res_from({"id": 2064, "slots": {"1": slot}}),
        _err_res("NotEnough"),
        _res_from(info),
    ]
    result = InvasionResult(chapter_id=CHAPTER_ID)
    updated = run_shop_phase(client, info, result, "", shop_id=2064)
    assert updated is info
    assert result.coin_balance == 0
    assert result.items_bought == 0
    assert result.failed == 0
    assert "NotEnough" in (result.last_error or "")
    assert _call_names(mock_call).count(ApiAction.SHOP_BUY) == 1
    assert ApiAction.SHOP_REFRESH not in _call_names(mock_call)


def test_run_invasion_shop_buy_failure_stops_before_boss(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    slot = {
        "id": 1,
        "reward": {"invasionFragmentTitan": {"4050": 1, "4051": 1}},
        "bought": False,
        "cost": {"coin": {"1080": 24}},
    }
    mock_call.side_effect = [
        _res_from(info),
        _res_from(TITAN_SHOP_ALL),
        _res_from({"emblemIds": []}),
        _res_from({"coin": {"1080": 40}}),
        _res_from({"id": 2064, "slots": {"1": slot}}),
        _err_res("ServerError"),
    ]
    result = run_invasion(
        client, chapter_id=CHAPTER_ID, engine=_FakeEngine(), battle_delay=0
    )
    assert result.is_failure is True
    assert result.failed == 1
    assert "shopBuy failed (ServerError)" in (result.last_error or "")
    names = _call_names(mock_call)
    assert ApiAction.INVASION_BOSS_START not in names
    assert ApiAction.INVASION_BOSS_END not in names
    assert "shopBuy failed (ServerError)" in capsys.readouterr().out


def test_farm_stops_on_shop_buy_failure_without_hiding_it(
    monkeypatch, mock_client, capsys
):
    from hw_genie.commands import invasion

    client, mock_call = mock_client
    monkeypatch.setattr(
        invasion,
        "fetch_invasion_info",
        lambda c: _hero_info([_boss_payload(2623, wins=0)]),
    )
    monkeypatch.setattr(
        invasion,
        "run_invasion",
        lambda c, **k: invasion.InvasionResult(
            chapter_id=CHAPTER_ID_HERO,
            failed=1,
            last_error="shopBuy failed (ServerError)",
        ),
    )
    result = invasion.run_invasion_farm(client, engine=_FakeEngine(), max_wins=5)
    assert result.is_failure is True
    assert result.failed == 1
    assert "shopBuy failed (ServerError)" in (result.last_error or "")
    assert result.cycles == 1
    assert _call_names(mock_call) == []
    assert "shopBuy failed (ServerError)" in capsys.readouterr().out


def test_shop_phase_requires_shop_id(mock_client, mock_sleep):
    from hw_genie.commands.invasion import InvasionReadError, InvasionResult, run_shop_phase

    client, mock_call = mock_client
    info = _info([_boss_payload(2758, wins=0)])
    with pytest.raises(InvasionReadError, match="shop id is required"):
        run_shop_phase(client, info, InvasionResult(chapter_id=CHAPTER_ID), "")
    assert _call_names(mock_call) == []


def test_shop_get_failure_warns_and_continues_to_battle_state(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.invasion import InvasionResult, run_shop_phase

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    updated = _info([_boss_payload(2758, wins=0)], fragments=info["fragments"])
    mock_call.side_effect = [
        _res_from({"coin": {"1080": 40}}),
        _err_res("SomeError"),
        _res_from(updated),
    ]
    result = InvasionResult(chapter_id=CHAPTER_ID)
    returned = run_shop_phase(client, info, result, "", shop_id=2064)
    assert returned is updated
    assert result.items_bought == 0
    assert result.failed == 0
    assert _call_names(mock_call) == [
        ApiAction.INVENTORY_GET,
        ApiAction.SHOP_GET,
        ApiAction.INVASION_GET_INFO,
    ]
    assert "Failed to fetch invasion shop" in capsys.readouterr().out


def test_shop_refresh_failure_warns_and_continues_to_battle_state(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.invasion import InvasionResult, run_shop_phase

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    slot = {
        "id": 1,
        "reward": {"invasionFragmentTitan": {"4001": 1}},
        "bought": False,
        "cost": {"coin": {"1080": 24}},
    }
    updated = _info([_boss_payload(2758, wins=0)], fragments=info["fragments"])
    mock_call.side_effect = [
        _res_from({"coin": {"1080": 40}}),
        _res_from({"id": 2064, "slots": {"1": slot}}),
        _unexpected_res("network_or_parse_error"),
        _res_from(updated),
    ]
    result = InvasionResult(chapter_id=CHAPTER_ID)
    returned = run_shop_phase(client, info, result, "", shop_id=2064)
    assert returned is updated
    assert result.refreshes == 0
    assert result.failed == 0
    assert _call_names(mock_call) == [
        ApiAction.INVENTORY_GET,
        ApiAction.SHOP_GET,
        ApiAction.SHOP_REFRESH,
        ApiAction.INVASION_GET_INFO,
    ]
    assert "shopRefresh failed" in capsys.readouterr().out


def test_titan_team_hits_allowed_with_full_team_and_level7_guard():
    from hw_genie.commands.invasion import TARGET_TITAN_IDS, _desired_slot_key

    levels = {4054: 3, 4014: 3, 4051: 3, 4050: 3, 4010: 3, 4001: 1}
    in_team_slot = {
        "id": 1,
        "reward": {"invasionFragmentTitan": {"4010": 1}},
        "bought": False,
        "cost": {"coin": {"1080": 12}},
    }
    outside_slot = {
        "id": 2,
        "reward": {"invasionFragmentTitan": {"4001": 1}},
        "bought": False,
        "cost": {"coin": {"1080": 12}},
    }
    key = _desired_slot_key(1, in_team_slot, levels, TARGET_TITAN_IDS)
    assert key is not None and key[0] == 2
    assert _desired_slot_key(2, outside_slot, levels, TARGET_TITAN_IDS) is None

    empty_slot = {
        "id": 3,
        "reward": {"invasionFragmentTitan": {}},
        "bought": False,
        "cost": {"coin": {"1080": 12}},
    }
    assert _desired_slot_key(3, empty_slot, levels, TARGET_TITAN_IDS) is None

    short_levels = {4050: 7, 4051: 7, 4054: 7}
    all_max_slot = {
        "id": 4,
        "reward": {"invasionFragmentTitan": {"4050": 1, "4051": 1}},
        "bought": False,
        "cost": {"coin": {"1080": 12}},
    }
    assert _desired_slot_key(4, all_max_slot, short_levels, TARGET_TITAN_IDS) is None
    new_slot = {
        "id": 5,
        "reward": {"invasionFragmentTitan": {"4010": 1}},
        "bought": False,
        "cost": {"coin": {"1080": 12}},
    }
    assert _desired_slot_key(5, new_slot, short_levels, TARGET_TITAN_IDS) is not None


def test_hero_unknown_power_excluded_and_buy_level_capped():
    from hw_genie.commands.invasion import _apply_buy_response, _desired_slot_key

    levels = {10: 3, 41: 3}
    powers = {10: 187000, 41: 38000}
    unknown_slot = {
        "id": 1,
        "reward": {"invasionFragmentHero": {"4": 1, "46": 1}},
        "bought": False,
        "cost": {"coin": {"1080": 32}},
    }
    assert _desired_slot_key(1, unknown_slot, levels, (), "hero", powers) is None

    hero_levels = {10: 6}
    _apply_buy_response(
        {"invasionFragmentHero": {"10": 5}},
        hero_levels,
        "hero",
    )
    assert hero_levels[10] == 7
    titan_levels = {4050: 5}
    _apply_buy_response(
        {"invasionFragmentTitan": {"4050": 4}, "fragments": {"4051": 9}},
        titan_levels,
        "titan",
    )
    assert titan_levels[4050] == 7
    assert titan_levels[4051] == 7


def test_parse_slots_uses_shared_shape_contract():
    from hw_genie.commands.invasion import InvasionReadError, _parse_slots

    with pytest.raises(InvasionReadError, match="missing 'slots'"):
        _parse_slots({"id": 1})
    parsed = _parse_slots(
        {"id": 1, "slots": {"2": {"reward": {}, "bought": False}}}
    )
    assert list(parsed) == [2]


def test_resolve_invasion_shop_converts_shop_read_error(mock_client, mock_sleep):
    from hw_genie.commands.invasion import InvasionReadError, resolve_invasion_shop

    client, mock_call = mock_client
    mock_call.side_effect = [_err_res("SomeError")]
    with pytest.raises(InvasionReadError, match="shopGetAll failed"):
        resolve_invasion_shop(client)


def test_attach_auth_refresher_reloads_fresh_session(monkeypatch):
    from hw_genie.commands.invasion import attach_auth_refresher

    client = MagicMock()
    seen: dict = {}

    def fake_load(alias, fresh=False):
        seen["alias"] = alias
        seen["fresh"] = fresh
        return {"x-auth-token": "fresh"}

    monkeypatch.setattr("hw_genie.commands.invasion.load_session_headers", fake_load)
    attach_auth_refresher(client, "Alice")
    client._invasion_refresh_auth()
    assert seen == {"alias": "Alice", "fresh": True}
    client.update_headers.assert_called_once_with({"x-auth-token": "fresh"})


def test_attach_auth_refresher_logs_load_failure(monkeypatch, caplog):
    import logging

    from hw_genie.commands.invasion import attach_auth_refresher

    client = MagicMock()

    def boom(alias, fresh=False):
        raise RuntimeError("session store unavailable")

    monkeypatch.setattr("hw_genie.commands.invasion.load_session_headers", boom)
    attach_auth_refresher(client, "Alice")
    with caplog.at_level(logging.WARNING, logger="hw_genie.commands.invasion"):
        assert client._invasion_refresh_auth() is None
    assert "auth refresh load failed for Alice: session store unavailable" in caplog.text


def test_send_propagates_second_auth_error(
    mock_client, mock_sleep, monkeypatch
):
    from hw_genie.commands.invasion import _send, attach_auth_refresher
    from hw_genie.core.client import HWAuthError

    client, mock_call = mock_client
    client.update_headers({"x-auth-token": "old"})
    tokens = iter([{"x-auth-token": "old"}, {"x-auth-token": "new"}])

    def fake_load(alias, fresh=False):
        return next(tokens)

    monkeypatch.setattr("hw_genie.commands.invasion.load_session_headers", fake_load)
    attach_auth_refresher(client, "Alice")
    mock_call.side_effect = [HWAuthError("expired"), HWAuthError("still expired")]
    with pytest.raises(HWAuthError, match="still expired"):
        _send(client, ApiAction.INVASION_GET_INFO)
    assert mock_call.call_count == 2
    assert client.headers["x-auth-token"] == "new"


def test_farm_speed_limit_retry_budget_and_delay_backoff(
    monkeypatch, mock_client, capsys
):
    from hw_genie.commands import invasion

    client, mock_call = mock_client
    monkeypatch.setattr(
        invasion,
        "fetch_invasion_info",
        lambda c: _hero_info([_boss_payload(2623, wins=0)]),
    )
    seen: list[dict] = []

    def fake_run(client_arg, **kwargs):
        seen.append(kwargs)
        return invasion.InvasionResult(
            chapter_id=CHAPTER_ID_HERO,
            speed_limited=True,
            last_error="invasion speed limit reached",
            failed=1,
        )

    monkeypatch.setattr(invasion, "run_invasion", fake_run)
    result = invasion.run_invasion_farm(
        client, engine=_FakeEngine(), max_wins=1, battle_delay=0, speed_limit_wait=0
    )
    assert result.is_failure is True
    assert "speed limit" in (result.error or "")
    assert result.bosses_won == 0
    assert result.max_wins == 1
    assert result.bosses_won < result.max_wins
    assert len(seen) == 3
    assert [r["speed_limit_retries"] for r in seen] == [2, 0, 0]
    assert [r["battle_delay"] for r in seen] == [0, 15, 30]
    assert _call_names(mock_call) == []


def test_farm_speed_limit_delay_caps_at_90(monkeypatch, mock_client):
    from hw_genie.commands import invasion

    client, _mock_call = mock_client
    monkeypatch.setattr(
        invasion,
        "fetch_invasion_info",
        lambda c: _hero_info([_boss_payload(2623, wins=0)]),
    )
    seen: list[dict] = []

    def fake_run(client_arg, **kwargs):
        seen.append(kwargs)
        return invasion.InvasionResult(
            chapter_id=CHAPTER_ID_HERO,
            speed_limited=True,
            last_error="invasion speed limit reached",
            failed=1,
        )

    monkeypatch.setattr(invasion, "run_invasion", fake_run)
    result = invasion.run_invasion_farm(
        client, engine=_FakeEngine(), max_wins=1, battle_delay=85, speed_limit_wait=0
    )
    assert result.is_failure is True
    assert result.bosses_won == 0
    assert result.max_wins == 1
    assert result.bosses_won < result.max_wins
    assert [r["battle_delay"] for r in seen] == [85, 90, 90]


def test_missing_lives_defaults_to_three_after_loss_and_warning_emoji(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2630, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    info.pop("lives")

    def fake_call(payload, **kwargs):
        call = payload["calls"][0]
        name = call["name"]
        if name == ApiAction.INVASION_GET_INFO:
            return _res_from(info)
        if name == ApiAction.SHOP_GET_ALL:
            return _res_from(TITAN_SHOP_ALL)
        if name == ApiAction.INVASION_ROLL_EMBLEMS:
            return _res_from({"emblemIds": []})
        if name == ApiAction.INVENTORY_GET:
            return _res_from({"coin": {"1080": 0}})
        if name == ApiAction.SHOP_GET:
            return _res_from({"id": 2064, "slots": {}})
        if name == ApiAction.INVASION_BOSS_START:
            return _res_from(_battle(2630))
        if name == ApiAction.INVASION_BOSS_END:
            return _res_from({"replay": {}, "reward": {}})
        raise AssertionError(f"unexpected call: {name}")

    mock_call.side_effect = fake_call
    engine = _FakeEngine(win=False, stars=0)
    result = run_invasion(
        client, chapter_id=CHAPTER_ID, engine=engine, battle_delay=0
    )
    assert result.losses == 3
    assert result.lives_exhausted is False
    assert result.boss_stalled is True
    out = capsys.readouterr().out
    assert "Boss 1: id=2630 level=80 lives=3 kind=titan" in out
    assert "lives=None" not in out
    assert "⚠️" in out
    assert "🏆 " not in out


def test_progress_has_heroes_accepts_either_side_and_rejects_both_empty():
    from hw_genie.commands.invasion import _progress_has_heroes

    assert (
        _progress_has_heroes(
            [
                {
                    "attackers": {"heroes": {}},
                    "defenders": {"heroes": {"0": {"hp": 1}}},
                }
            ]
        )
        is True
    )
    assert (
        _progress_has_heroes(
            [{"attackers": {"heroes": {"0": {"hp": 1}}}}]
        )
        is True
    )
    assert (
        _progress_has_heroes(
            [
                {
                    "attackers": {"heroes": {}},
                    "defenders": {"heroes": {}},
                }
            ]
        )
        is False
    )


def test_all_dead_defeat_progress_is_sent_and_retries_same_boss(
    mock_client, mock_sleep
):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    fragments = {"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1}
    state = {"losses": 0}

    def info_for():
        return _info(
            [_boss_payload(2758, wins=0)],
            fragments=fragments,
            lives=max(0, 3 - state["losses"]),
        )

    def fake_call(payload, **kwargs):
        call = payload["calls"][0]
        name = call["name"]
        if name == ApiAction.INVASION_GET_INFO:
            return _res_from(info_for())
        if name == ApiAction.SHOP_GET_ALL:
            return _res_from(TITAN_SHOP_ALL)
        if name == ApiAction.INVASION_ROLL_EMBLEMS:
            return _res_from({"emblemIds": []})
        if name == ApiAction.INVENTORY_GET:
            return _res_from({"coin": {"1080": 0}})
        if name == ApiAction.SHOP_GET:
            return _res_from({"id": 2064, "slots": {}})
        if name == ApiAction.INVASION_BOSS_START:
            return _res_from(_battle(2758))
        if name == ApiAction.INVASION_BOSS_END:
            assert call["args"]["result"]["win"] is False
            state["losses"] += 1
            return _res_from({"replay": {}, "reward": {}})
        raise AssertionError(f"unexpected call: {name}")

    mock_call.side_effect = fake_call
    engine = _FakeEngine(
        win=False,
        stars=0,
        progress=[
            {
                "attackers": {"heroes": {}},
                "defenders": {"heroes": {"0": {"hp": 1}}},
            }
        ],
    )
    result = run_invasion(
        client, chapter_id=CHAPTER_ID, engine=engine, battle_delay=0
    )
    assert result.losses == 3
    assert result.lives_exhausted is True
    calls = _all_calls(mock_call)
    boss_ends = [c for c in calls if c["name"] == ApiAction.INVASION_BOSS_END]
    assert len(boss_ends) == 3
    assert all(c["args"]["id"] == 2758 for c in boss_ends)
    assert _call_names(mock_call).count(ApiAction.INVASION_BOSS_START) == 3


def test_run_invasion_unentered_event_sends_set_active_chapter(
    mock_client, mock_sleep
):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _hero_info([], fragments={}, lives=3, active_chapter=0)
    complete = _hero_info(
        [_boss_payload(2623, wins=1)],
        fragments={"10": 1, "41": 1, "4": 1, "46": 1, "2": 1},
        active_chapter=CHAPTER_ID_HERO,
    )
    mock_call.side_effect = [
        _res_from(info),
        _res_from({"invasion": complete}),
        _res_from(complete),
    ]
    result = run_invasion(client, engine=_FakeEngine())
    assert result.is_failure is False
    assert result.already_complete is True
    names = _call_names(mock_call)
    assert names == [
        ApiAction.INVASION_GET_INFO,
        ApiAction.INVASION_SET_ACTIVE_CHAPTER,
        ApiAction.INVASION_GET_INFO,
    ]
    set_call = next(
        c for c in _all_calls(mock_call) if c["name"] == ApiAction.INVASION_SET_ACTIVE_CHAPTER
    )
    assert set_call["args"] == {"chapterId": CHAPTER_ID_HERO}


def test_invasion_reset_chapter_failure_marks_failure(mock_client, mock_sleep):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info(
        [
            _boss_payload(2758, wins=1),
            _boss_payload(2759, wins=0, prev_defeated=True),
        ],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    mock_call.side_effect = [
        _res_from(info),
        _res_from(TITAN_SHOP_ALL),
        _err_res("SomeError"),
    ]
    result = run_invasion(
        client,
        chapter_id=CHAPTER_ID,
        engine=_FakeEngine(),
        surrender_before_last=True,
        battle_delay=0,
    )
    assert result.is_failure is True
    assert result.failed == 1
    assert result.surrendered is False
    assert "invasion_resetChapter failed" in (result.last_error or "")


def test_bridge_timeout_retries_capped_at_two(mock_client, mock_sleep):
    from hw_genie.battle.engine import BridgeTimeoutError
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    responses = iter(
        [
            _res_from(info),
            _res_from(TITAN_SHOP_ALL),
            _res_from({"emblemIds": []}),
            _res_from({"coin": {"1080": 0}}),
            _res_from({"id": 2064, "slots": {}}),
            _res_from(info),
            _res_from(_battle(2758)),
        ]
    )
    mock_call.side_effect = lambda *a, **k: next(responses)

    class AlwaysTimeoutEngine(_FakeEngine):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def calc(self, battle: dict) -> BattleEstimate:
            self.calls += 1
            raise BridgeTimeoutError(
                "userscript did not finish battle within 30.0s (job queue stalled)"
            )

    engine = AlwaysTimeoutEngine()
    result = run_invasion(
        client, chapter_id=CHAPTER_ID, engine=engine, battle_delay=0
    )
    assert result.is_failure is True
    assert engine.calls == 3
    assert ApiAction.INVASION_BOSS_END not in _call_names(mock_call)
    assert "battle simulation failed" in (result.last_error or "")
    chunks = [c.args[0] for c in mock_sleep.call_args_list if c.args and c.args[0] == 0.5]
    assert len(chunks) == 40


def test_non_timeout_bridge_error_is_not_retried(mock_client, mock_sleep):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    responses = iter(
        [
            _res_from(info),
            _res_from(TITAN_SHOP_ALL),
            _res_from({"emblemIds": []}),
            _res_from({"coin": {"1080": 0}}),
            _res_from({"id": 2064, "slots": {}}),
            _res_from(info),
            _res_from(_battle(2758)),
        ]
    )
    mock_call.side_effect = lambda *a, **k: next(responses)

    class FailingEngine(_FakeEngine):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def calc(self, battle: dict) -> BattleEstimate:
            self.calls += 1
            raise ValueError("engine exploded")

    engine = FailingEngine()
    result = run_invasion(
        client, chapter_id=CHAPTER_ID, engine=engine, battle_delay=0
    )
    assert result.is_failure is True
    assert engine.calls == 1
    assert "engine exploded" in (result.last_error or "")
    assert ApiAction.INVASION_BOSS_END not in _call_names(mock_call)
    chunks = [c.args[0] for c in mock_sleep.call_args_list if c.args and c.args[0] == 0.5]
    assert chunks == []


def test_summarize_invasion_interrupted_keeps_partial_counts(capsys):
    from hw_genie.commands.invasion import InvasionResult
    from hw_genie.runner import summarize_invasion

    partial = InvasionResult(
        chapter_id=CHAPTER_ID,
        bosses_won=3,
        items_bought=2,
        refreshes=1,
        max_wins=5,
        cycles=2,
        interrupted=True,
    )
    failed = summarize_invasion(
        [
            ("Alice", (partial, None)),
            ("Bob", (None, InterruptedError("interrupted by user"))),
        ]
    )
    assert failed == 0
    out = capsys.readouterr().out
    assert "⏸ Interrupted (2): Alice, Bob" in out
    assert "interrupted (farm 3/5 wins in 2 cycle(s))" in out
    assert "3" in out and "2" in out and "1" in out
    assert "✅ 0 account(s) completed, ⏸ 2 interrupted, ❌ 0 failed." in out


def test_invasion_run_log_interrupted_and_failure_summary():
    from hw_genie.commands.invasion import InvasionResult
    from hw_genie.main import _build_run_log_summary

    interrupted = InvasionResult(
        chapter_id=CHAPTER_ID,
        bosses_won=2,
        items_bought=1,
        cycles=1,
        interrupted=True,
    )
    failed_res = InvasionResult(
        chapter_id=CHAPTER_ID,
        failed=1,
        last_error="shopBuy failed (ServerError)",
    )
    entries, summary = _build_run_log_summary(
        "invasion",
        {
            "Alice": (interrupted, None),
            "Bob": (failed_res, None),
            "Carol": (None, InterruptedError("interrupted by user")),
        },
    )
    assert entries[0] == {
        "account": "Alice",
        "ok": True,
        "error": None,
        "interrupted": True,
    }
    assert entries[1]["ok"] is False
    assert entries[1]["interrupted"] is False
    assert entries[1]["error"] == "invasion failed: shopBuy failed (ServerError)"
    assert entries[2] == {
        "account": "Carol",
        "ok": True,
        "error": None,
        "interrupted": True,
    }
    assert summary == (
        "1 account(s) failed: Bob (invasion failed: shopBuy failed (ServerError))"
    )


def test_state_changing_helpers_use_zero_retries(mock_client, mock_sleep):
    from hw_genie.commands.invasion import (
        InvasionResult,
        _reenter_invasion_chapter,
        _run_emblem_step,
        _surrender_chapter,
        run_shop_phase,
    )

    client, mock_call = mock_client

    def state_calls():
        names = {
            ApiAction.INVASION_SELECT_EMBLEM,
            ApiAction.INVASION_ROLL_EMBLEMS,
            ApiAction.SHOP_BUY,
            ApiAction.SHOP_REFRESH,
            ApiAction.INVASION_SET_ACTIVE_CHAPTER,
            ApiAction.INVASION_RESET_CHAPTER,
        }
        return [
            call
            for call in mock_call.call_args_list
            if call.args[0]["calls"][0]["name"] in names
        ]

    # emblem roll + select
    mock_call.side_effect = [
        _res_from({"emblemIds": [8003]}),
        _res_from(None),
    ]
    result = InvasionResult(chapter_id=CHAPTER_ID)
    _run_emblem_step(client, result, "")

    # re-enter + surrender
    mock_call.side_effect = [
        _res_from({"invasion": {}}),
        _res_from({"invasion": {}}),
    ]
    _reenter_invasion_chapter(client, CHAPTER_ID, "")
    _surrender_chapter(client, result, "")

    # shop buy + refresh
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    slot = {
        "id": 1,
        "reward": {"invasionFragmentTitan": {"4050": 1}},
        "bought": False,
        "cost": {"coin": {"1080": 12}},
    }
    empty = {"id": 2064, "slots": {}}
    updated = _info([_boss_payload(2758, wins=0)], fragments=info["fragments"])
    mock_call.side_effect = [
        _res_from({"coin": {"1080": 27}}),
        _res_from({"id": 2064, "slots": {"1": slot}}),
        _res_from({"invasionFragmentTitan": {"4050": 1}}),
        _res_from(empty),
        _res_from(updated),
    ]
    shop_result = InvasionResult(chapter_id=CHAPTER_ID)
    run_shop_phase(client, info, shop_result, "", shop_id=2064)

    calls = state_calls()
    assert calls
    assert all(call.kwargs.get("max_retries") == 0 for call in calls)


def test_resolve_invasion_shop_refreshes_auth_retries_and_sleeps(
    mock_client, mock_sleep, monkeypatch
):
    from hw_genie.commands.invasion import attach_auth_refresher, resolve_invasion_shop
    from hw_genie.core.client import HWAuthError

    client, mock_call = mock_client
    client.update_headers({"x-auth-token": "old"})
    tokens = iter([{"x-auth-token": "old"}, {"x-auth-token": "new"}])

    def fake_load(alias, fresh=False):
        return next(tokens)

    monkeypatch.setattr("hw_genie.commands.invasion.load_session_headers", fake_load)
    attach_auth_refresher(client, "Alice")
    mock_call.side_effect = [HWAuthError("expired"), _res_from(TITAN_SHOP_ALL)]
    assert resolve_invasion_shop(client) == (2064, "titan")
    assert mock_call.call_count == 2
    assert client.headers["x-auth-token"] == "new"
    assert mock_sleep.call_count >= 1


def test_run_invasion_initial_fetch_cancel_stops_before_other_rpcs(
    mock_client, mock_sleep, monkeypatch, capsys
):
    from hw_genie import runner
    from hw_genie.commands import invasion

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )

    def fake_fetch(_client):
        runner.request_cancel()
        return info

    monkeypatch.setattr(invasion, "fetch_invasion_info", fake_fetch)
    try:
        result = invasion.run_invasion(
            client, chapter_id=CHAPTER_ID, engine=_FakeEngine(), battle_delay=0
        )
    finally:
        runner.reset_cancel()
    assert result.interrupted is True
    assert result.is_failure is False
    assert result.error is None
    assert mock_call.call_count == 0
    assert "Interrupted by user" in capsys.readouterr().out


def test_farm_cancel_just_before_reentry_stops_without_state_rpc(
    mock_client, mock_sleep, monkeypatch, capsys
):
    from hw_genie.commands import invasion

    client, mock_call = mock_client
    info = _hero_info([_boss_payload(2623, wins=0)], lives=0, active_chapter=0)
    monkeypatch.setattr(invasion, "fetch_invasion_info", lambda c: info)
    flags = iter([False, False, True])
    monkeypatch.setattr(invasion, "_cancel_requested", lambda: next(flags, True))
    result = invasion.run_invasion_farm(
        client, max_wins=1, engine=_FakeEngine(), battle_delay=0
    )
    assert result.interrupted is True
    assert result.is_failure is False
    assert result.error is None
    assert ApiAction.INVASION_SET_ACTIVE_CHAPTER not in _call_names(mock_call)
    assert "Interrupted by user" in capsys.readouterr().out


def test_quest_parsing_failures_fallback_to_59(
    mock_client, mock_sleep, monkeypatch
):
    from hw_genie.commands.invasion import (
        InvasionReadError,
        _fetch_quests,
        detect_invasion_win_progress,
        resolve_farm_target,
    )

    client, mock_call = mock_client
    info = _hero_info([_boss_payload(2623, wins=0)])
    season_reward = {"coin": {"3121001120": 5}}

    # Non-dict quest entry fails fetch.
    mock_call.side_effect = [_res_from([{"id": 1, "reward": {}}, "bad"])]
    with pytest.raises(InvasionReadError, match="invalid quest entry"):
        _fetch_quests(client)

    # Event reward quests with missing id or non-numeric progress fail parsing.
    with pytest.raises(InvasionReadError, match="invalid quest id"):
        detect_invasion_win_progress(
            [{"progress": 1, "reward": season_reward}], 3121000034
        )
    with pytest.raises(InvasionReadError, match="invalid quest progress"):
        detect_invasion_win_progress(
            [
                {
                    "id": 3130900009,
                    "progress": "not-a-number",
                    "reward": season_reward,
                }
            ],
            3121000034,
        )

    # Unexpected transport exceptions from _send are wrapped and fall back.
    mock_call.reset_mock()
    mock_call.side_effect = [RuntimeError("network down")]
    with pytest.raises(InvasionReadError, match="questGetAll failed: network down"):
        _fetch_quests(client)
    mock_call.reset_mock()
    mock_call.side_effect = [_res_from(info), RuntimeError("network down")]
    assert resolve_farm_target(client, None) == (59, None, "fallback")

    # resolve_farm_target converts all parse failures to the 59 fallback.
    bad_payloads = [
        [{"id": 1, "reward": {}}, "bad"],
        [{"progress": 1, "reward": season_reward}],
        [
            {
                "id": 3130900009,
                "progress": "not-a-number",
                "reward": season_reward,
            }
        ],
    ]
    for payload in bad_payloads:
        mock_call.reset_mock()
        mock_call.side_effect = [_res_from(info), _res_from(payload)]
        assert resolve_farm_target(client, None) == (59, None, "fallback")


def test_resolve_farm_target_unexpected_failures_fallback_but_preserve_errors(
    mock_client, monkeypatch
):
    from hw_genie.commands import invasion
    from hw_genie.commands.invasion import (
        InvasionInterruptedError,
        resolve_farm_target,
    )
    from hw_genie.core.client import HWAuthError

    client, _ = mock_client
    info = _hero_info([_boss_payload(2623, wins=0)])

    def raiser(exc: Exception):
        def _raise(*_args, **_kwargs):
            raise exc

        return _raise

    monkeypatch.setattr(
        invasion, "fetch_invasion_info", raiser(RuntimeError("info boom"))
    )
    assert resolve_farm_target(client, None) == (59, None, "fallback")

    monkeypatch.setattr(invasion, "fetch_invasion_info", lambda c: info)
    monkeypatch.setattr(invasion, "_fetch_quests", lambda c: [])
    monkeypatch.setattr(
        invasion,
        "detect_invasion_win_progress",
        raiser(RuntimeError("quest parse boom")),
    )
    assert resolve_farm_target(client, None) == (59, None, "fallback")

    for exc in (HWAuthError("expired"), InvasionInterruptedError("stop")):
        monkeypatch.setattr(invasion, "fetch_invasion_info", raiser(exc))
        with pytest.raises(type(exc)):
            resolve_farm_target(client, None)
        monkeypatch.setattr(invasion, "fetch_invasion_info", lambda c: info)
        monkeypatch.setattr(invasion, "_fetch_quests", raiser(exc))
        with pytest.raises(type(exc)):
            resolve_farm_target(client, None)
        monkeypatch.setattr(invasion, "_fetch_quests", lambda c: [])


def test_speed_limit_detected_in_success_framed_response(
    mock_client, mock_sleep
):
    from hw_genie.battle.engine import BattleEstimate
    from hw_genie.commands.invasion import (
        InvasionSpeedLimitError,
        _end_boss_battle,
    )

    client, mock_call = mock_client
    desc = "We detected an abnormal speed of completing invasion on your account."
    mock_call.side_effect = [
        _res_from(
            {
                "error": True,
                "reason": "NotAvailable",
                "description": desc,
                "serverVersion": 308,
            }
        )
    ]
    est = BattleEstimate(
        win=True,
        stars=3,
        progress=[{"attackers": {"heroes": {"0": {"hp": 1, "isDead": False}}}}],
        server_version=308,
    )
    with pytest.raises(InvasionSpeedLimitError, match="abnormal speed"):
        _end_boss_battle(
            client,
            2630,
            est,
            "",
            battle_delay=0,
            speed_limit_wait=0,
            speed_limit_retries=0,
        )


def test_dry_run_inventory_failure_sets_error_and_fails(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    mock_call.side_effect = [
        _res_from(info),
        _res_from(TITAN_SHOP_ALL),
        _err_res("InternalError"),
    ]
    result = run_invasion(client, dry_run=True, account_alias="Alice")
    assert result.is_failure is True
    assert result.failed == 1
    assert "inventoryGet failed" in (result.error or "")
    assert ApiAction.SHOP_GET not in _call_names(mock_call)
    assert "inventoryGet failed" in capsys.readouterr().out


def test_dry_run_hero_roster_failure_sets_error_and_fails(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _hero_info(
        [_boss_payload(2623, wins=0)],
        fragments={"10": 3, "41": 3, "4": 1, "46": 1, "2": 1},
    )
    mock_call.side_effect = [
        _res_from(info),
        _res_from(HERO_SHOP_ALL),
        _err_res("InternalError"),
    ]
    result = run_invasion(client, dry_run=True, account_alias="Alice")
    assert result.is_failure is True
    assert result.failed == 1
    assert "hero roster" in (result.error or "")
    assert ApiAction.INVENTORY_GET not in _call_names(mock_call)
    assert "hero roster" in capsys.readouterr().out


@pytest.mark.parametrize(
    "action",
    [
        ApiAction.SHOP_GET,
        ApiAction.SHOP_REFRESH,
        ApiAction.INVASION_BOSS_START,
        ApiAction.INVASION_SET_ACTIVE_CHAPTER,
        ApiAction.HERO_GET_ALL,
        ApiAction.INVASION_ROLL_EMBLEMS,
    ],
)
def test_success_response_rejects_error_payload(mock_client, mock_sleep, action):
    from hw_genie.commands.invasion import InvasionReadError, _success_response

    client, mock_call = mock_client
    mock_call.side_effect = [
        _res_from({"error": True, "reason": "SomeFailure"})
    ]
    with pytest.raises(InvasionReadError, match="SomeFailure"):
        _success_response(client, action, {})


def test_shop_buy_success_frame_error_fails(mock_client, mock_sleep):
    from hw_genie.commands.invasion import (
        InvasionReadError,
        InvasionResult,
        run_shop_phase,
    )

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    slot = {
        "id": 1,
        "reward": {"invasionFragmentTitan": {"4050": 1}},
        "bought": False,
        "cost": {"coin": {"1080": 12}},
    }
    mock_call.side_effect = [
        _res_from({"coin": {"1080": 100}}),
        _res_from({"id": 2064, "slots": {"1": slot}}),
        _res_from({"error": True, "reason": "NotAvailable"}),
    ]
    with pytest.raises(InvasionReadError, match=r"shopBuy failed \(NotAvailable\)"):
        run_shop_phase(
            client,
            info,
            InvasionResult(chapter_id=CHAPTER_ID),
            "",
            shop_id=2064,
        )
    assert ApiAction.INVASION_GET_INFO not in _call_names(mock_call)


def test_farm_reentry_flag_cleared_and_reenters_once(
    monkeypatch, mock_client, capsys
):
    from hw_genie.commands import invasion

    client, mock_call = mock_client
    monkeypatch.setattr(
        invasion,
        "fetch_invasion_info",
        lambda c: _hero_info([_boss_payload(2623, wins=0)]),
    )
    cycles = [
        invasion.InvasionResult(
            chapter_id=CHAPTER_ID_HERO,
            bosses_won=1,
            stopped_before_last=True,
        ),
        invasion.InvasionResult(
            chapter_id=CHAPTER_ID_HERO,
            bosses_won=1,
            chapter_completed=True,
        ),
    ]
    reentries: list[int] = []

    def fake_run(client_arg, **kwargs):
        reentries.append(_call_names(mock_call).count(ApiAction.INVASION_SET_ACTIVE_CHAPTER))
        return cycles.pop(0)

    monkeypatch.setattr(invasion, "run_invasion", fake_run)
    mock_call.side_effect = lambda payload, **kwargs: _res_from({"invasion": {}})
    result = invasion.run_invasion_farm(client, engine=_FakeEngine(), max_wins=2)
    assert result.is_failure is False
    assert result.bosses_won == 2
    assert result.cycles == 2
    assert _call_names(mock_call).count(ApiAction.INVASION_SET_ACTIVE_CHAPTER) == 1
    assert reentries == [0, 1]


def test_run_invasion_keyboard_interrupt_returns_partial_result(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    slot = {
        "id": 1,
        "reward": {"invasionFragmentTitan": {"4050": 1}},
        "bought": False,
        "cost": {"coin": {"1080": 12}},
    }
    responses = iter(
        [
            _res_from(info),
            _res_from(TITAN_SHOP_ALL),
            _res_from({"emblemIds": []}),
            _res_from({"coin": {"1080": 15}}),
            _res_from({"id": 2064, "slots": {"1": slot}}),
            _res_from({"invasionFragmentTitan": {"4050": 1}}),
            _res_from(info),
            _res_from(_battle(2758)),
        ]
    )
    mock_call.side_effect = lambda *a, **k: next(responses)

    class InterruptEngine(_FakeEngine):
        def calc(self, battle: dict) -> BattleEstimate:
            raise KeyboardInterrupt

    result = run_invasion(
        client,
        chapter_id=CHAPTER_ID,
        engine=InterruptEngine(),
        battle_delay=0,
    )
    assert result.interrupted is True
    assert result.is_failure is False
    assert result.error is None
    assert result.items_bought == 1
    assert result.bosses_won == 0
    assert ApiAction.INVASION_BOSS_END not in _call_names(mock_call)
    assert "Interrupted by user" in capsys.readouterr().out


def test_run_invasion_farm_keyboard_interrupt_returns_interrupted(
    monkeypatch, mock_client, capsys
):
    from hw_genie.commands import invasion

    client, mock_call = mock_client

    def interrupt(_client):
        raise KeyboardInterrupt

    monkeypatch.setattr(invasion, "fetch_invasion_info", interrupt)
    result = invasion.run_invasion_farm(client, engine=_FakeEngine(), max_wins=1)
    assert result.interrupted is True
    assert result.is_failure is False
    assert result.error is None
    assert _call_names(mock_call) == []
    assert "Interrupted by user" in capsys.readouterr().out


def test_cmd_invasion_keyboard_interrupt_shows_partial_and_exits_zero(
    monkeypatch, capsys
):
    import hw_genie.main as main_mod
    from hw_genie.commands.invasion import InvasionResult

    monkeypatch.setattr(main_mod, "resolve_account", lambda account: "Alice")
    monkeypatch.setattr(main_mod, "_ensure_session", lambda args, account=None: {})
    monkeypatch.setattr(main_mod, "HWClient", lambda headers: MagicMock())
    monkeypatch.setattr(
        "hw_genie.commands.invasion.build_invasion_engine",
        lambda *a, **k: None,
    )
    monkeypatch.setattr(
        "hw_genie.commands.invasion.run_invasion",
        lambda *a, **k: InvasionResult(
            chapter_id=CHAPTER_ID,
            interrupted=True,
            bosses_won=2,
            items_bought=3,
        ),
    )
    args = type(
        "A",
        (),
        {
            "account": "Alice",
            "dry_run": False,
            "chapter_id": CHAPTER_ID,
            "engine": "hybrid",
            "auth_server_url": "http://127.0.0.1:8765",
        },
    )()
    main_mod.cmd_invasion(args)
    out = capsys.readouterr().out
    assert "Invasion interrupted" in out
    assert "wins=2" in out and "buys=3" in out


def test_run_invasion_farm_dry_run_without_reentry_shows_dry_run_plan(
    monkeypatch, mock_client, capsys
):
    from hw_genie.commands import invasion

    client, mock_call = mock_client
    info = _hero_info([_boss_payload(2623, wins=0)])
    monkeypatch.setattr(invasion, "fetch_invasion_info", lambda c: info)
    seen: list[dict] = []

    def fake_run(client_arg, **kwargs):
        seen.append(kwargs)
        return invasion.InvasionResult(
            chapter_id=CHAPTER_ID_HERO,
            dry_run=True,
            battle_kind="hero",
            team=(4, 46, 10, 2, 41),
        )

    monkeypatch.setattr(invasion, "run_invasion", fake_run)
    result = invasion.run_invasion_farm(
        client, dry_run=True, max_wins=3, account_alias="Alice"
    )
    assert result.is_failure is False
    assert result.dry_run is True
    assert result.max_wins == 3
    assert len(seen) == 1
    assert seen[0]["dry_run"] is True
    assert mock_call.call_count == 0
    out = capsys.readouterr().out
    assert "Farm target: 3 win(s)" in out
    assert seen[0]["chapter_id"] == CHAPTER_ID_HERO


def test_dry_run_shop_get_all_failure_sets_error_and_fails(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    mock_call.side_effect = [_res_from(info), _err_res("InternalError")]
    result = run_invasion(client, dry_run=True, account_alias="Alice")
    assert result.is_failure is True
    assert result.failed == 1
    assert "shopGetAll failed" in (result.error or "")
    assert _call_names(mock_call) == [
        ApiAction.INVASION_GET_INFO,
        ApiAction.SHOP_GET_ALL,
    ]
    assert "shopGetAll failed" in capsys.readouterr().out


def test_playwright_battle_js_finds_store_with_fewer_than_25_data_keys():
    import json
    import shutil
    import subprocess

    from hw_genie.battle.engine import PLAYWRIGHT_BATTLE_JS

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required to execute the embedded Playwright JS")
    harness = """
const PLAYWRIGHT_BATTLE_JS = %s;
function BattleConfigStorage() {}
BattleConfigStorage.prototype.__properties__ = { g: "get_config" };
const config = { id: 1 };
const store = { __class__: BattleConfigStorage, g: () => config };
const ds = { a: {}, b: {}, moved: store };
function BattlePresets() {}
function BattleInstantPlay() {
  const progress = [{ attackers: { heroes: { "0": { hp: 1 } } } }];
  const result = { win: true, stars: 3 };
  let cb = null;
  this.sig = { add: (f) => { cb = f; }, dispatch: () => {} };
  this.start = () => cb({ r: () => ({ p: () => progress, r: () => result }) });
}
BattleInstantPlay.prototype.__properties__ = { r: "get_result" };
function MultiBattleResult() {}
MultiBattleResult.prototype.__properties__ = { p: "get_progress", r: "get_result" };
global.window = { Game: { BattlePresets, BattleInstantPlay, DataStorage: ds, BattleConfigStorage, MultiBattleResult } };
global.setTimeout = () => 0;
const fn = eval("(" + PLAYWRIGHT_BATTLE_JS + ")");
Promise.resolve(fn({ battle: JSON.stringify({ type: "invasion_boss_2758" }), configGetter: "get_config" }))
  .then((res) => {
    if (!res) process.exit(1);
    const parsed = JSON.parse(res);
    if (!parsed.progress.length || parsed.result.win !== true) process.exit(2);
    process.exit(0);
  })
  .catch((err) => { console.error(String(err)); process.exit(3); });
""" % json.dumps(PLAYWRIGHT_BATTLE_JS)
    proc = subprocess.run(
        [node, "-e", harness], capture_output=True, text=True, timeout=20
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_playwright_battle_js_finds_store_without_class_link():
    import json
    import shutil
    import subprocess

    from hw_genie.battle.engine import PLAYWRIGHT_BATTLE_JS

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required to execute the embedded Playwright JS")
    harness = """
const PLAYWRIGHT_BATTLE_JS = %s;
function BattleConfigStorage() {}
BattleConfigStorage.prototype.__properties__ = { g: "get_config" };
const config = { id: 1 };
const store = { g: () => config };
const ds = { a: {}, b: {}, moved: store };
function BattlePresets() {}
function BattleInstantPlay() {
  const progress = [{ attackers: { heroes: { "0": { hp: 1 } } } }];
  const result = { win: true, stars: 3 };
  let cb = null;
  this.sig = { add: (f) => { cb = f; }, dispatch: () => {} };
  this.start = () => cb({ r: () => ({ p: () => progress, r: () => result }) });
}
BattleInstantPlay.prototype.__properties__ = { r: "get_result" };
function MultiBattleResult() {}
MultiBattleResult.prototype.__properties__ = { p: "get_progress", r: "get_result" };
global.window = { Game: { BattlePresets, BattleInstantPlay, DataStorage: ds, BattleConfigStorage, MultiBattleResult } };
global.setTimeout = () => 0;
const fn = eval("(" + PLAYWRIGHT_BATTLE_JS + ")");
Promise.resolve(fn({ battle: JSON.stringify({ type: "invasion_boss_2758" }), configGetter: "get_config" }))
  .then((res) => {
    if (!res) process.exit(1);
    const parsed = JSON.parse(res);
    if (!parsed.progress.length || parsed.result.win !== true) process.exit(2);
    process.exit(0);
  })
  .catch((err) => { console.error(String(err)); process.exit(3); });
""" % json.dumps(PLAYWRIGHT_BATTLE_JS)
    proc = subprocess.run(
        [node, "-e", harness], capture_output=True, text=True, timeout=20
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_invasion_routine_non_farm_builds_engine_and_forwards_options(
    monkeypatch,
):
    from hw_genie import runner
    from hw_genie.commands import invasion

    client = MagicMock()
    client.headers = {"x-auth-user-id": "1"}
    captured: dict = {}
    monkeypatch.setattr(
        invasion,
        "attach_auth_refresher",
        lambda c, a: captured.setdefault("attach", (c, a)),
    )

    def fake_build(headers, **kwargs):
        captured["build"] = (headers, kwargs)
        return "ENGINE"

    monkeypatch.setattr(invasion, "build_invasion_engine", fake_build)

    def fake_run(c, **kwargs):
        captured["run"] = (c, kwargs)
        return "RESULT"

    monkeypatch.setattr(invasion, "run_invasion", fake_run)
    result = runner.invasion_routine(
        client,
        "Alice",
        dry_run=False,
        chapter_id="3961000024",
        engine="playwright",
        auth_server_url="http://bridge:9999",
        stop_before_last=True,
        surrender_before_last=True,
        farm=False,
        max_wins=None,
        battle_delay=None,
    )
    assert result == "RESULT"
    assert captured["attach"] == (client, "Alice")
    assert captured["build"] == (
        {"x-auth-user-id": "1"},
        {
            "engine_mode": "playwright",
            "auth_server_url": "http://bridge:9999",
            "account_alias": "Alice",
            "client": client,
        },
    )
    run_client, kwargs = captured["run"]
    assert run_client is client
    assert kwargs == {
        "dry_run": False,
        "chapter_id": 3961000024,
        "engine": "ENGINE",
        "account_alias": "Alice",
        "stop_before_last": True,
        "surrender_before_last": True,
        "battle_delay": 30.0,
    }


def test_invasion_routine_farm_dry_run_skips_engine_build(monkeypatch):
    from hw_genie import runner
    from hw_genie.commands import invasion

    client = MagicMock()
    client.headers = {}
    captured: dict = {}
    monkeypatch.setattr(invasion, "attach_auth_refresher", lambda c, a: None)

    def fail_build(*args, **kwargs):
        raise AssertionError("dry-run must not build the battle engine")

    monkeypatch.setattr(invasion, "build_invasion_engine", fail_build)

    def fake_farm(c, **kwargs):
        captured["farm"] = (c, kwargs)
        return "FARM"

    monkeypatch.setattr(invasion, "run_invasion_farm", fake_farm)
    result = runner.invasion_routine(
        client,
        "Alice",
        dry_run=True,
        chapter_id=3121000024,
        engine="hybrid",
        stop_before_last=True,
        surrender_before_last=False,
        farm=True,
        max_wins=7,
        battle_delay=12.5,
    )
    assert result == "FARM"
    farm_client, kwargs = captured["farm"]
    assert farm_client is client
    assert kwargs == {
        "dry_run": True,
        "chapter_id": 3121000024,
        "engine": None,
        "account_alias": "Alice",
        "stop_before_last": True,
        "surrender_before_last": False,
        "max_wins": 7,
        "battle_delay": 12.5,
    }


def test_invasion_routine_farm_non_dry_builds_engine(monkeypatch):
    from hw_genie import runner
    from hw_genie.commands import invasion

    client = MagicMock()
    client.headers = {"x-auth-user-id": "2"}
    captured: dict = {}
    monkeypatch.setattr(invasion, "attach_auth_refresher", lambda c, a: None)
    def fake_build(headers, **kwargs):
        captured["build"] = kwargs
        return "ENGINE"

    monkeypatch.setattr(invasion, "build_invasion_engine", fake_build)

    def fake_farm(c, **kwargs):
        captured["farm"] = kwargs
        return "FARM"

    monkeypatch.setattr(invasion, "run_invasion_farm", fake_farm)
    result = runner.invasion_routine(
        client,
        "Alice",
        dry_run=False,
        chapter_id=None,
        farm=True,
        battle_delay=0,
    )
    assert result == "FARM"
    assert captured["build"]["account_alias"] == "Alice"
    assert captured["farm"]["engine"] == "ENGINE"
    assert captured["farm"]["chapter_id"] is None
    assert captured["farm"]["battle_delay"] == 0.0


def test_shop_phase_inventory_failure_fails_without_shop_or_boss(
    mock_client, mock_sleep
):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    mock_call.side_effect = [
        _res_from(info),
        _res_from(TITAN_SHOP_ALL),
        _res_from({"emblemIds": []}),
        _err_res("InternalError"),
    ]
    result = run_invasion(
        client, chapter_id=CHAPTER_ID, engine=_FakeEngine(), battle_delay=0
    )
    assert result.is_failure is True
    assert result.failed == 1
    assert "Failed to fetch stall coin balance" in (result.last_error or "")
    assert "inventoryGet failed (InternalError)" in (result.last_error or "")
    names = _call_names(mock_call)
    assert ApiAction.SHOP_GET not in names
    assert ApiAction.INVASION_BOSS_START not in names


def test_run_invasion_requires_engine_and_sends_no_boss_start(
    mock_client, mock_sleep
):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    mock_call.side_effect = [_res_from(info), _res_from(TITAN_SHOP_ALL)]
    result = run_invasion(client, chapter_id=CHAPTER_ID)
    assert result.is_failure is True
    assert result.failed == 1
    assert "battle engine is required" in (result.error or "")
    names = _call_names(mock_call)
    assert names == [ApiAction.INVASION_GET_INFO]
    assert ApiAction.INVASION_BOSS_START not in names


@pytest.mark.parametrize("max_wins", [0, -1])
def test_run_invasion_farm_rejects_non_positive_max_wins(
    mock_client, mock_sleep, max_wins
):
    from hw_genie.commands.invasion import run_invasion_farm

    client, mock_call = mock_client
    result = run_invasion_farm(client, max_wins=max_wins)
    assert result.is_failure is True
    assert result.failed == 1
    assert result.error == "max_wins must be positive"
    assert mock_call.call_count == 0


def test_final_boss_closed_completion_state_is_not_error(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )

    def closed_info():
        closed = _info([], fragments=info["fragments"], active_chapter=0)
        closed["finishedChapters"] = [str(CHAPTER_ID)]
        return closed

    responses = iter(
        [
            _res_from(info),
            _res_from(TITAN_SHOP_ALL),
            _res_from({"emblemIds": []}),
            _res_from({"coin": {"1080": 0}}),
            _res_from({"id": 2064, "slots": {}}),
            _res_from(info),
            _res_from(_battle(2758)),
            _res_from({"replay": {}, "reward": {"coin": {"1080": 36}}}),
            _res_from(closed_info()),
        ]
    )
    mock_call.side_effect = lambda *a, **k: next(responses)
    result = run_invasion(
        client,
        chapter_id=CHAPTER_ID,
        engine=_FakeEngine(),
        battle_delay=0,
    )
    assert result.is_failure is False
    assert result.error is None
    assert result.bosses_won == 1
    assert result.chapter_completed is True
    out = capsys.readouterr().out
    assert "no available boss found" not in out
    assert "Invasion chapter 3961000024 complete" in out


@pytest.mark.parametrize(
    "kwargs,expected_note",
    [
        ({"stopped_before_last": True}, "stopped before last"),
        ({"surrendered": True}, "surrendered before last"),
    ],
)
def test_summarize_invasion_stop_notes(kwargs, expected_note, capsys):
    from hw_genie.commands.invasion import InvasionResult
    from hw_genie.runner import summarize_invasion

    res = InvasionResult(chapter_id=CHAPTER_ID, bosses_won=7, **kwargs)
    assert summarize_invasion([("Alice", (res, None))]) == 0
    out = capsys.readouterr().out
    assert expected_note in out
    assert "✅ 1 account(s) completed, ⏸ 0 interrupted, ❌ 0 failed." in out


def test_invasion_run_log_and_summary_interrupted_with_real_error(capsys):
    from hw_genie.commands.invasion import InvasionResult
    from hw_genie.main import _build_run_log_summary
    from hw_genie.runner import summarize_invasion

    res = InvasionResult(
        chapter_id=CHAPTER_ID,
        bosses_won=1,
        interrupted=True,
        failed=1,
        last_error="shopBuy failed (ServerError)",
    )
    entries, summary = _build_run_log_summary("invasion", {"Alice": (res, None)})
    assert entries == [
        {
            "account": "Alice",
            "ok": False,
            "error": "invasion failed: shopBuy failed (ServerError)",
            "interrupted": True,
        }
    ]
    assert summary == (
        "1 account(s) failed: Alice (invasion failed: shopBuy failed (ServerError))"
    )

    failed = summarize_invasion([("Alice", (res, None))])
    assert failed == 1
    out = capsys.readouterr().out
    assert "❌ Failed (1): Alice (invasion failed: shopBuy failed (ServerError))" in out
    assert "⏸ Interrupted" not in out
    assert "✅ 0 account(s) completed, ⏸ 0 interrupted, ❌ 1 failed." in out


def test_playwright_engine_headers_follow_auth_refresh(monkeypatch):
    from hw_genie.commands.invasion import attach_auth_refresher, build_invasion_engine
    from hw_genie.core.client import HWClient

    client = HWClient(headers={"x-auth-token": "old"})
    seen: dict = {}

    def fake_load(alias, fresh=False):
        seen["alias"] = alias
        seen["fresh"] = fresh
        return {"x-auth-token": "fresh"}

    monkeypatch.setattr("hw_genie.commands.invasion.load_session_headers", fake_load)
    attach_auth_refresher(client, "Alice")
    engine = build_invasion_engine(
        {"x-auth-token": "old"},
        engine_mode="playwright",
        account_alias="Alice",
        client=client,
    )
    assert engine.headers["x-auth-token"] == "old"
    client._invasion_refresh_auth()
    assert seen == {"alias": "Alice", "fresh": True}
    assert client.headers["x-auth-token"] == "fresh"
    assert engine.headers["x-auth-token"] == "fresh"


def test_shop_phase_shop_get_invalid_shape_warns_and_continues(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.invasion import InvasionResult, run_shop_phase

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    updated = _info([_boss_payload(2758, wins=0)], fragments=info["fragments"])
    mock_call.side_effect = [
        _res_from({"coin": {"1080": 40}}),
        _res_from({"id": 2064}),
        _res_from(updated),
    ]
    result = InvasionResult(chapter_id=CHAPTER_ID)
    returned = run_shop_phase(client, info, result, "", shop_id=2064)
    assert returned is updated
    assert result.failed == 0
    assert result.items_bought == 0
    assert ApiAction.SHOP_BUY not in _call_names(mock_call)
    assert "Failed to fetch invasion shop" in capsys.readouterr().out


def test_shop_phase_shop_refresh_invalid_shape_warns_and_stops_refreshing(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.invasion import InvasionResult, run_shop_phase

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    slot = {
        "id": 1,
        "reward": {"invasionFragmentTitan": {"4001": 1}},
        "bought": False,
        "cost": {"coin": {"1080": 24}},
    }
    updated = _info([_boss_payload(2758, wins=0)], fragments=info["fragments"])
    mock_call.side_effect = [
        _res_from({"coin": {"1080": 40}}),
        _res_from({"id": 2064, "slots": {"1": slot}}),
        _res_from({"id": 2064}),
        _res_from(updated),
    ]
    result = InvasionResult(chapter_id=CHAPTER_ID)
    returned = run_shop_phase(client, info, result, "", shop_id=2064)
    assert returned is updated
    assert result.failed == 0
    assert result.refreshes == 1
    assert result.coins_spent == 3
    assert result.coin_balance == 37
    assert _call_names(mock_call) == [
        ApiAction.INVENTORY_GET,
        ApiAction.SHOP_GET,
        ApiAction.SHOP_REFRESH,
        ApiAction.INVASION_GET_INFO,
    ]
    assert "shopRefresh failed" in capsys.readouterr().out


def test_dry_run_shop_get_api_failure_warns_and_exits_zero(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    mock_call.side_effect = [
        _res_from(info),
        _res_from(TITAN_SHOP_ALL),
        _res_from({"coin": {"1080": 40}}),
        _err_res("SomeError"),
    ]
    result = run_invasion(client, dry_run=True, account_alias="Alice")
    assert result.is_failure is False
    assert result.failed == 0
    assert result.shop_id == 2064
    assert result.coin_balance == 40
    assert _call_names(mock_call) == [
        ApiAction.INVASION_GET_INFO,
        ApiAction.SHOP_GET_ALL,
        ApiAction.INVENTORY_GET,
        ApiAction.SHOP_GET,
    ]
    assert "shopGet failed" in capsys.readouterr().out


def test_result_payload_prefers_estimate_server_version_over_progress_v():
    from hw_genie.commands.invasion import _result_payload_from_estimate

    est = BattleEstimate(
        win=True,
        stars=3,
        progress=[{"v": 307, "attackers": {"heroes": {"0": {"hp": 1}}}}],
        server_version=308,
    )
    payload = _result_payload_from_estimate(est)
    assert payload == {"win": True, "stars": 3, "serverVersion": 308}


def test_dry_run_early_return_flags_and_summary_notes(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.invasion import run_invasion, run_invasion_farm
    from hw_genie.runner import summarize_invasion

    client, mock_call = mock_client
    fragments = {"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1}

    # Already complete dry-run keeps battle_kind/fragments like a real run.
    complete_info = _info([_boss_payload(2758, wins=1)], fragments=fragments)
    mock_call.side_effect = [_res_from(complete_info)]
    complete = run_invasion(client, dry_run=True)
    assert complete.already_complete is True
    assert complete.chapter_completed is True
    assert complete.battle_kind == "titan"
    assert complete.fragments == {4050: 3, 4051: 3, 4054: 3, 4010: 1, 4014: 1}
    assert summarize_invasion([("Alice", (complete, None))], dry_run=True) == 0
    assert "already complete" in capsys.readouterr().out

    # No lives dry-run sets lives_exhausted and has a non-dash Note.
    dead_info = _info([_boss_payload(2758, wins=0)], fragments=fragments, lives=0)
    mock_call.reset_mock()
    mock_call.side_effect = [_res_from(dead_info)]
    dead = run_invasion(client, dry_run=True)
    assert dead.lives_exhausted is True
    assert dead.error == "no lives left"
    assert summarize_invasion([("Bob", (dead, None))], dry_run=True) == 1
    out = capsys.readouterr().out
    assert "no lives left" in out

    # Farm dry-run re-entry path carries kind/fragments and a re-entry Note.
    reenter_info = _hero_info([_boss_payload(2623, wins=0)], active_chapter=0)
    mock_call.reset_mock()
    mock_call.side_effect = [_res_from(reenter_info)]
    reenter = run_invasion_farm(client, dry_run=True, max_wins=1)
    assert reenter.is_failure is False
    assert reenter.dry_run_reentry is True
    assert reenter.battle_kind == "hero"
    assert reenter.fragments == {10: 3, 41: 3}
    assert reenter.last_error == "dry-run: would re-enter chapter 3121000024"
    assert summarize_invasion([("Carol", (reenter, None))], dry_run=True) == 0
    assert "would re-enter chapter" in capsys.readouterr().out

    # Farm dry-run with no lives reports lives exhausted in the Note.
    dead_hero = _hero_info(
        [_boss_payload(2623, wins=0)], lives=0, active_chapter=CHAPTER_ID_HERO
    )
    mock_call.reset_mock()
    mock_call.side_effect = [_res_from(dead_hero)]
    dead_farm = run_invasion_farm(client, dry_run=True, max_wins=1)
    assert dead_farm.lives_exhausted is True
    assert dead_farm.dry_run_reentry is True
    assert dead_farm.last_error is None
    assert dead_farm.battle_kind == "hero"
    assert dead_farm.fragments == {10: 3, 41: 3}
    assert summarize_invasion([("Dave", (dead_farm, None))], dry_run=True) == 0
    assert "lives exhausted" in capsys.readouterr().out


def test_summarize_invasion_already_complete_and_unavailable(capsys):
    from hw_genie.commands.invasion import InvasionResult
    from hw_genie.runner import summarize_invasion

    complete = InvasionResult(
        chapter_id=CHAPTER_ID,
        already_complete=True,
        chapter_completed=True,
    )
    assert summarize_invasion([("Alice", (complete, None))]) == 0
    assert "already complete" in capsys.readouterr().out

    assert summarize_invasion([("Bob", (None, None))]) == 1
    out = capsys.readouterr().out
    assert "Bob (invasion result unavailable)" in out
    assert "❌ 1 failed." in out


def test_boss_win_is_preserved_when_post_boss_info_fetch_fails(
    mock_client, mock_sleep
):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    mock_call.side_effect = [
        _res_from(info),
        _res_from(TITAN_SHOP_ALL),
        _res_from({"emblemIds": []}),
        _res_from({"coin": {"1080": 0}}),
        _res_from({"id": 2064, "slots": {}}),
        _res_from(info),
        _res_from(_battle(2758)),
        _res_from({"replay": {}, "reward": {"coin": {"1080": 36}}}),
        _err_res("InternalError"),
    ]
    result = run_invasion(
        client, chapter_id=CHAPTER_ID, engine=_FakeEngine(), battle_delay=0
    )
    assert result.is_failure is True
    assert result.bosses_won == 1
    assert result.failed == 1
    assert "invasion_getInfo failed" in (result.last_error or "")


def test_titan_shop_ignores_non_positive_and_empty_random_rewards():
    from hw_genie.commands.invasion import TARGET_TITAN_IDS, _desired_slot_key

    levels = {4050: 3, 4051: 3, 4054: 3, 4010: 1, 4014: 1}
    base_slot = {
        "id": 1,
        "bought": False,
        "cost": {"coin": {"1080": 12}},
    }
    zero_slot = {
        **base_slot,
        "reward": {"invasionFragmentTitan": {"4050": 0}},
    }
    negative_slot = {
        **base_slot,
        "reward": {"invasionFragmentTitan": {"4050": -1}},
    }
    empty_random_slot = {
        **base_slot,
        "reward": {"invasionFragmentTitanRand": []},
    }
    zero_random_slot = {
        **base_slot,
        "reward": {"invasionFragmentTitanRand": [0, 1]},
    }
    positive_random_slot = {
        **base_slot,
        "reward": {"invasionFragmentTitanRand": [1, 1]},
    }
    assert _desired_slot_key(1, zero_slot, levels, TARGET_TITAN_IDS) is None
    assert _desired_slot_key(1, negative_slot, levels, TARGET_TITAN_IDS) is None
    assert _desired_slot_key(1, empty_random_slot, levels, TARGET_TITAN_IDS) is None
    assert _desired_slot_key(1, zero_random_slot, levels, TARGET_TITAN_IDS) is None
    assert (
        _desired_slot_key(1, positive_random_slot, levels, TARGET_TITAN_IDS)
        is not None
    )


def test_end_boss_battle_clamps_negative_speed_limit_retries(mock_client, mock_sleep):
    from hw_genie.battle.engine import BattleEstimate
    from hw_genie.commands.invasion import _end_boss_battle

    client, mock_call = mock_client
    mock_call.side_effect = [_res_from({"replay": {}, "reward": {}})]
    est = BattleEstimate(
        win=True,
        stars=3,
        progress=[{"attackers": {"heroes": {"0": {"hp": 1, "isDead": False}}}}],
        server_version=308,
    )
    response = _end_boss_battle(
        client,
        2630,
        est,
        "",
        battle_delay=0,
        speed_limit_wait=0,
        speed_limit_retries=-5,
    )
    assert response["reward"] == {}
    assert mock_call.call_count == 1


def test_multi_invasion_non_dry_forwards_farm_options_without_retry_on_auth(
    monkeypatch,
):
    import hw_genie.main as main_mod
    import hw_genie.runner as runner_mod

    monkeypatch.setattr(
        main_mod,
        "_preflight_multi_accounts",
        lambda accounts: (list(dict.fromkeys(accounts or [])), {}),
    )
    captured: dict = {}

    def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        captured["routine"] = routine
        captured["max_parallel"] = max_parallel
        captured["cooperative_wait"] = cooperative_wait
        return {acc: (None, None) for acc in accounts or []}

    monkeypatch.setattr(main_mod, "run_all_accounts", fake_run)
    monkeypatch.setattr("hw_genie.runner.summarize_invasion", lambda items, dry_run=False: 0)
    monkeypatch.setattr("hw_genie.core.run_log.record_run_log", lambda **k: None)
    args = type(
        "A",
        (),
        {
            "mode": "invasion",
            "accounts": ["Alice"],
            "parallel": 4,
            "debug": False,
            "dry_run": False,
            "chapter_id": CHAPTER_ID,
            "engine": "playwright",
            "auth_server_url": "http://127.0.0.1:9999",
            "stop_before_last": True,
            "surrender_before_last": True,
            "farm": True,
            "max_wins": 7,
            "battle_delay": 12.5,
        },
    )()
    main_mod.cmd_multi(args)
    assert captured["max_parallel"] == 4
    assert captured["cooperative_wait"] is True
    assert captured["routine"].func is runner_mod.invasion_routine
    assert getattr(captured["routine"], "retry_on_auth", False) is False
    assert getattr(runner_mod.invasion_routine, "retry_on_auth", False) is False
    assert captured["routine"].keywords == {
        "dry_run": False,
        "chapter_id": CHAPTER_ID,
        "engine": "playwright",
        "auth_server_url": "http://127.0.0.1:9999",
        "stop_before_last": True,
        "surrender_before_last": True,
        "farm": True,
        "max_wins": 7,
        "battle_delay": 12.5,
    }


def test_send_auth_wait_cancellation_raises_interrupted(
    mock_client, mock_sleep, monkeypatch
):
    from hw_genie import runner
    from hw_genie.commands.invasion import (
        InvasionInterruptedError,
        _send,
        attach_auth_refresher,
    )
    from hw_genie.core.client import HWAuthError

    client, mock_call = mock_client
    client.update_headers({"x-auth-token": "old"})
    monkeypatch.setattr(
        "hw_genie.commands.invasion.load_session_headers",
        lambda alias, fresh=False: {"x-auth-token": "old"},
    )
    attach_auth_refresher(client, "Alice")
    mock_call.side_effect = [HWAuthError("expired")]

    def cancel_on_sleep(_seconds):
        runner.request_cancel()

    mock_sleep.side_effect = cancel_on_sleep
    try:
        with pytest.raises(InvasionInterruptedError):
            _send(client, ApiAction.INVASION_GET_INFO)
    finally:
        runner.reset_cancel()
    assert mock_call.call_count == 1


def test_send_gives_up_when_auth_token_never_changes(
    mock_client, mock_sleep, monkeypatch
):
    from hw_genie import runner
    from hw_genie.commands.invasion import _send, attach_auth_refresher
    from hw_genie.core.client import HWAuthError

    client, mock_call = mock_client
    client.update_headers({"x-auth-token": "old"})
    monkeypatch.setattr(
        "hw_genie.commands.invasion.load_session_headers",
        lambda alias, fresh=False: {"x-auth-token": "old"},
    )
    monkeypatch.setattr(runner, "_AUTH_REFRESH_POLLS", 2)
    attach_auth_refresher(client, "Alice")
    mock_call.side_effect = [HWAuthError("expired")]
    with pytest.raises(HWAuthError, match="expired"):
        _send(client, ApiAction.INVASION_GET_INFO)
    assert mock_call.call_count == 1
    sleeps = [c.args[0] for c in mock_sleep.call_args_list if c.args]
    assert sleeps.count(0.5) >= 8


@pytest.mark.parametrize(
    "fresh_headers",
    [{"x-auth-token": ""}, {}],
)
def test_send_rejects_empty_or_missing_new_token(
    mock_client, mock_sleep, monkeypatch, fresh_headers
):
    from hw_genie import runner
    from hw_genie.commands.invasion import _send, attach_auth_refresher
    from hw_genie.core.client import HWAuthError

    client, mock_call = mock_client
    client.update_headers({"x-auth-token": "old"})
    monkeypatch.setattr(
        "hw_genie.commands.invasion.load_session_headers",
        lambda alias, fresh=False: fresh_headers,
    )
    monkeypatch.setattr(runner, "_AUTH_REFRESH_POLLS", 1)
    attach_auth_refresher(client, "Alice")
    mock_call.side_effect = [HWAuthError("expired")]
    with pytest.raises(HWAuthError, match="expired"):
        _send(client, ApiAction.INVASION_GET_INFO)
    assert mock_call.call_count == 1


def test_send_auth_refresh_zero_poll_budget_gives_up_without_sleep(
    mock_client, mock_sleep, monkeypatch
):
    from hw_genie import runner
    from hw_genie.commands.invasion import _send, attach_auth_refresher
    from hw_genie.core.client import HWAuthError

    client, mock_call = mock_client
    client.update_headers({"x-auth-token": "old"})
    monkeypatch.setattr(
        "hw_genie.commands.invasion.load_session_headers",
        lambda alias, fresh=False: {"x-auth-token": "old"},
    )
    monkeypatch.setattr(runner, "_AUTH_REFRESH_POLLS", 0)
    attach_auth_refresher(client, "Alice")
    mock_call.side_effect = [HWAuthError("expired")]
    with pytest.raises(HWAuthError, match="expired"):
        _send(client, ApiAction.INVASION_GET_INFO)
    assert mock_call.call_count == 1
    assert mock_sleep.call_count == 0


def test_send_pre_request_refresh_failure_is_best_effort(mock_client, mock_sleep):
    from hw_genie.commands.invasion import _send

    client, mock_call = mock_client

    def boom():
        raise RuntimeError("session store locked")

    setattr(client, "_invasion_refresh_auth", boom)
    ok = _res_from({"ok": True})
    mock_call.side_effect = [ok]
    assert _send(client, ApiAction.INVASION_GET_INFO) is ok
    assert mock_call.call_count == 1


def test_nine_boss_chapter_with_losses_completes_within_dynamic_iterations(
    mock_client, mock_sleep
):
    from hw_genie.commands.invasion import (
        MAX_LOSSES_PER_BOSS,
        _max_battle_iterations,
        run_invasion,
    )

    client, mock_call = mock_client
    fragments = {"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1}
    boss_ids = list(range(2758, 2767))
    wins = {boss_id: 0 for boss_id in boss_ids}

    def info_for():
        actions = [
            _boss_payload(boss_id, wins=wins[boss_id], prev_defeated=True)
            for boss_id in boss_ids
        ]
        return _info(actions, fragments=fragments, active_chapter=CHAPTER_ID)

    assert _max_battle_iterations(info_for()) > 9 * MAX_LOSSES_PER_BOSS

    def fake_call(payload, **kwargs):
        call = payload["calls"][0]
        name = call["name"]
        if name == ApiAction.INVASION_GET_INFO:
            return _res_from(info_for())
        if name == ApiAction.SHOP_GET_ALL:
            return _res_from(TITAN_SHOP_ALL)
        if name == ApiAction.INVASION_ROLL_EMBLEMS:
            return _res_from({"emblemIds": []})
        if name == ApiAction.INVENTORY_GET:
            return _res_from({"coin": {"1080": 0}})
        if name == ApiAction.SHOP_GET:
            return _res_from({"id": 2064, "slots": {}})
        if name == ApiAction.INVASION_BOSS_START:
            return _res_from(_battle(int(call["args"]["id"])))
        if name == ApiAction.INVASION_BOSS_END:
            if call["args"]["result"]["win"]:
                wins[int(call["args"]["id"])] = 1
            return _res_from({"replay": {}, "reward": {}})
        raise AssertionError(f"unexpected call: {name}")

    mock_call.side_effect = fake_call

    class LossThenWinEngine(_FakeEngine):
        def __init__(self):
            super().__init__()
            self.attempts: dict[int, int] = {}

        def calc(self, battle: dict) -> BattleEstimate:
            self.battles.append(battle)
            boss_id = int(battle["type"].rsplit("_", 1)[1])
            attempt = self.attempts.get(boss_id, 0) + 1
            self.attempts[boss_id] = attempt
            return BattleEstimate(
                win=attempt >= MAX_LOSSES_PER_BOSS,
                stars=3 if attempt >= MAX_LOSSES_PER_BOSS else 0,
                progress=self.progress,
                server_version=308,
            )

    result = run_invasion(
        client,
        chapter_id=CHAPTER_ID,
        engine=LossThenWinEngine(),
        battle_delay=0,
    )
    assert result.is_failure is False
    assert result.error is None
    assert result.chapter_completed is True
    assert result.bosses_won == 9
    assert result.losses == 9 * (MAX_LOSSES_PER_BOSS - 1)
    assert result.battles_attempted == 9 * MAX_LOSSES_PER_BOSS


def test_invasion_auth_failure_does_not_rerun_and_exceed_max_wins(monkeypatch):
    from functools import partial

    from hw_genie import runner
    from hw_genie.commands import invasion
    from hw_genie.core.client import HWAuthError

    monkeypatch.setattr(
        runner,
        "load_session_headers",
        lambda account, fresh=False: {
            "x-auth-token": "t",
            "x-auth-user-id": "1",
        },
    )
    monkeypatch.setattr(
        runner,
        "HWClient",
        lambda headers: MagicMock(headers=dict(headers or {})),
    )
    monkeypatch.setattr(invasion, "attach_auth_refresher", lambda c, a: None)
    calls = {"count": 0}
    wins = {"total": 0}

    def fake_farm(client, **kwargs):
        calls["count"] += 1
        wins["total"] += 4
        raise HWAuthError("expired")

    monkeypatch.setattr(invasion, "run_invasion_farm", fake_farm)
    routine = partial(
        runner.invasion_routine,
        dry_run=True,
        farm=True,
        max_wins=5,
    )
    account, result, err = runner.run_for_account("Alice", routine)
    assert account == "Alice"
    assert result is None
    assert isinstance(err, HWAuthError)
    assert calls["count"] == 1
    assert wins["total"] == 4
    assert wins["total"] <= 5


def test_farm_dry_run_reentry_plan_exits_zero_with_unknown_kind(
    mock_client, mock_sleep, capsys
):
    # --farm --dry-run re-entry plan is exit 0 even when kind/lives would make
    # the single-run dry-run path fail (see SKILL exit-code exception).
    from hw_genie.commands.invasion import run_invasion_farm

    client, mock_call = mock_client
    info = _info([], fragments={}, lives=0, active_chapter=0)
    mock_call.side_effect = [_res_from(info)]
    result = run_invasion_farm(client, dry_run=True, max_wins=1)
    assert result.is_failure is False
    assert result.dry_run_reentry is True
    assert result.lives_exhausted is True
    assert result.battle_kind is None
    out = capsys.readouterr().out
    assert "would re-enter chapter" in out
    assert "Dry-run: no Invasion operations executed." in out


def test_result_payload_ignores_non_positive_or_bool_server_version():
    from hw_genie.commands.invasion import _result_payload_from_estimate

    est_zero = BattleEstimate(
        win=True,
        stars=3,
        progress=[{"v": 307}],
        server_version=0,
    )
    assert _result_payload_from_estimate(est_zero)["serverVersion"] == 307

    est_negative = BattleEstimate(
        win=True,
        stars=3,
        progress=[{"v": 309}],
        server_version=-5,
    )
    assert _result_payload_from_estimate(est_negative)["serverVersion"] == 309

    est_bool = BattleEstimate(
        win=True,
        stars=3,
        progress=[
            {"v": True},
            {"v": 0},
            {"v": -2},
            {"v": 310},
        ],
        server_version=True,
    )
    assert _result_payload_from_estimate(est_bool)["serverVersion"] == 310

    est_none = BattleEstimate(
        win=True,
        stars=3,
        progress=[{"v": 0}, {"v": -1}, {"v": False}],
        server_version=None,
    )
    assert "serverVersion" not in _result_payload_from_estimate(est_none)


def test_farm_dry_run_completed_chapter_reentry_note_not_already_complete(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.invasion import run_invasion_farm
    from hw_genie.runner import summarize_invasion

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=1)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    mock_call.side_effect = [_res_from(info)]
    result = run_invasion_farm(client, dry_run=True, max_wins=1)
    assert result.is_failure is False
    assert result.already_complete is True
    assert result.chapter_completed is True
    assert result.battle_kind == "titan"
    assert result.fragments == {4050: 3, 4051: 3, 4054: 3, 4010: 1, 4014: 1}
    out = capsys.readouterr().out
    assert "would re-enter chapter" in out
    assert summarize_invasion([("Alice", (result, None))], dry_run=True) == 0
    summary_out = capsys.readouterr().out
    assert "would re-enter chapter" in summary_out
    assert "already complete" not in summary_out


def test_farm_dry_run_completed_chapter_with_zero_lives_note_is_lives_exhausted(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.invasion import run_invasion_farm
    from hw_genie.runner import summarize_invasion

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=1)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
        lives=0,
    )
    mock_call.side_effect = [_res_from(info)]
    result = run_invasion_farm(client, dry_run=True, max_wins=1)
    assert result.is_failure is False
    assert result.dry_run_reentry is True
    assert result.already_complete is True
    assert result.lives_exhausted is True
    assert result.last_error == f"dry-run: would re-enter chapter {CHAPTER_ID}"
    out = capsys.readouterr().out
    assert "would re-enter chapter" in out
    assert summarize_invasion([("Alice", (result, None))], dry_run=True) == 0
    summary_out = capsys.readouterr().out
    assert "lives exhausted" in summary_out
    assert "would re-enter chapter" not in summary_out
    assert "already complete" not in summary_out


def test_speed_limit_failure_does_not_count_simulated_loss(
    mock_client, mock_sleep
):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    desc = "We detected an abnormal speed of completing invasion on your account."
    limit_res = MagicMock()
    limit_res.is_success = False
    limit_res.status = ResponseStatus.ERROR
    limit_res.error_name = "NotAvailable"
    limit_res.detail = {"name": "NotAvailable", "description": desc}
    responses = iter(
        [
            _res_from(info),
            _res_from(TITAN_SHOP_ALL),
            _res_from({"emblemIds": []}),
            _res_from({"coin": {"1080": 0}}),
            _res_from({"id": 2064, "slots": {}}),
            _res_from(info),
            _res_from(_battle(2758)),
            limit_res,
        ]
    )
    mock_call.side_effect = lambda *a, **k: next(responses)
    engine = _FakeEngine(win=False, stars=0)
    result = run_invasion(
        client,
        chapter_id=CHAPTER_ID,
        engine=engine,
        battle_delay=0,
        speed_limit_wait=0,
        speed_limit_retries=0,
    )
    assert result.is_failure is True
    assert result.speed_limited is True
    assert result.losses == 0


def test_run_invasion_requires_engine_before_set_active_chapter(
    mock_client, mock_sleep
):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
        active_chapter=111,
    )
    mock_call.side_effect = [_res_from(info)]
    result = run_invasion(client, chapter_id=CHAPTER_ID)
    assert result.is_failure is True
    assert result.failed == 1
    assert "battle engine is required" in (result.error or "")
    assert _call_names(mock_call) == [ApiAction.INVASION_GET_INFO]
    assert ApiAction.INVASION_SET_ACTIVE_CHAPTER not in _call_names(mock_call)


def test_run_invasion_farm_requires_engine_before_reentry(
    mock_client, mock_sleep
):
    from hw_genie.commands.invasion import run_invasion_farm

    client, mock_call = mock_client
    info = _hero_info([_boss_payload(2623, wins=0)], active_chapter=0)
    mock_call.side_effect = [_res_from(info)]
    result = run_invasion_farm(client, max_wins=1)
    assert result.is_failure is True
    assert result.failed == 1
    assert "battle engine is required" in (result.error or "")
    assert ApiAction.INVASION_SET_ACTIVE_CHAPTER not in _call_names(mock_call)


def test_farm_speed_limit_delay_above_cap_is_not_lowered(monkeypatch, mock_client):
    from hw_genie.commands import invasion

    client, _mock_call = mock_client
    monkeypatch.setattr(
        invasion,
        "fetch_invasion_info",
        lambda c: _hero_info([_boss_payload(2623, wins=0)]),
    )
    seen: list[dict] = []

    def fake_run(client_arg, **kwargs):
        seen.append(kwargs)
        return invasion.InvasionResult(
            chapter_id=CHAPTER_ID_HERO,
            speed_limited=True,
            last_error="invasion speed limit reached",
            failed=1,
        )

    monkeypatch.setattr(invasion, "run_invasion", fake_run)
    result = invasion.run_invasion_farm(
        client, engine=_FakeEngine(), max_wins=1, battle_delay=120, speed_limit_wait=0
    )
    assert result.is_failure is True
    assert [r["battle_delay"] for r in seen] == [120, 120, 120]


@pytest.mark.parametrize(
    "fresh",
    [
        {},
        {"x-auth-token": ""},
        {"x-auth-token": None},
        None,
        "not-a-dict",
    ],
)
def test_attach_auth_refresher_ignores_empty_or_missing_token(
    monkeypatch, fresh
):
    from hw_genie.commands.invasion import attach_auth_refresher

    client = MagicMock()
    client.headers = {"x-auth-token": "old"}
    listener = MagicMock()
    client._invasion_engine_header_listeners = [listener]
    monkeypatch.setattr(
        "hw_genie.commands.invasion.load_session_headers",
        lambda alias, fresh=False, _v=fresh: _v,
    )
    attach_auth_refresher(client, "Alice")
    assert client._invasion_refresh_auth() is None
    client.update_headers.assert_not_called()
    listener.assert_not_called()


@pytest.mark.parametrize("max_wins", [0, -1])
def test_run_invasion_rejects_non_positive_max_wins_without_rpc(
    mock_client, mock_sleep, max_wins
):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    result = run_invasion(client, max_wins=max_wins, engine=_FakeEngine())
    assert result.is_failure is True
    assert result.failed == 1
    assert result.error == "max_wins must be positive"
    assert result.max_wins == max_wins
    assert mock_call.call_count == 0


def test_engine_interrupted_error_returns_partial_result_without_boss_end(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    wins = {"won_first": False}
    shop_gets = {"count": 0}

    def info_for():
        return _info(
            [
                _boss_payload(2758, wins=1 if wins["won_first"] else 0),
                _boss_payload(2759, wins=0, prev_defeated=True),
            ],
            fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
        )

    slot = {
        "id": 1,
        "reward": {"invasionFragmentTitan": {"4050": 1}},
        "bought": False,
        "cost": {"coin": {"1080": 12}},
    }

    def fake_call(payload, **kwargs):
        call = payload["calls"][0]
        name = call["name"]
        if name == ApiAction.INVASION_GET_INFO:
            return _res_from(info_for())
        if name == ApiAction.SHOP_GET_ALL:
            return _res_from(TITAN_SHOP_ALL)
        if name == ApiAction.INVASION_ROLL_EMBLEMS:
            return _res_from({"emblemIds": []})
        if name == ApiAction.INVENTORY_GET:
            return _res_from({"coin": {"1080": 25}})
        if name == ApiAction.SHOP_GET:
            shop_gets["count"] += 1
            slots = {"1": dict(slot)} if shop_gets["count"] == 1 else {}
            return _res_from({"id": 2064, "slots": slots})
        if name == ApiAction.SHOP_BUY:
            return _res_from({"invasionFragmentTitan": {"4050": 1}})
        if name == ApiAction.INVASION_BOSS_START:
            return _res_from(_battle(int(call["args"]["id"])))
        if name == ApiAction.INVASION_BOSS_END:
            wins["won_first"] = True
            return _res_from({"replay": {}, "reward": {}})
        raise AssertionError(f"unexpected call: {name}")

    class InterruptingEngine(_FakeEngine):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def calc(self, battle: dict) -> BattleEstimate:
            self.calls += 1
            if self.calls == 1:
                return super().calc(battle)
            raise InterruptedError("interrupted by user")

    mock_call.side_effect = fake_call
    result = run_invasion(
        client,
        chapter_id=CHAPTER_ID,
        engine=InterruptingEngine(),
        battle_delay=0,
    )
    assert result.interrupted is True
    assert result.is_failure is False
    assert result.error is None
    assert result.bosses_won == 1
    assert result.items_bought == 1
    assert _call_names(mock_call).count(ApiAction.INVASION_BOSS_END) == 1
    assert "Interrupted by user" in capsys.readouterr().out


def test_resolve_invasion_shop_prefers_known_kind_over_multi_slot_pet_shop(
    mock_client, mock_sleep
):
    from hw_genie.commands.invasion import resolve_invasion_shop

    client, mock_call = mock_client
    pet_shop = {
        "1234": {
            "id": 1234,
            "slots": {
                "1": {"reward": {"invasionFragmentPet": {"7": 1}}},
                "2": {"reward": {"invasionFragmentPetRand": [1, 1]}},
                "3": {"reward": {"invasionFragmentSkillRand": [1, 1]}},
                "4": {"reward": {"invasionFragmentSkillRand": [1, 1]}},
            },
        },
        "9967": {
            "id": 9967,
            "slots": {
                "1": {"reward": {"invasionFragmentHero": {"4": 1, "46": 1}}},
            },
        },
    }
    titan_mixed = {
        "1234": pet_shop["1234"],
        "2064": {
            "id": 2064,
            "slots": {
                "1": {"reward": {"invasionFragmentTitan": {"4050": 1}}},
            },
        },
    }
    mock_call.side_effect = [_res_from(pet_shop), _res_from(titan_mixed)]
    assert resolve_invasion_shop(client) == (9967, "hero")
    assert resolve_invasion_shop(client) == (2064, "titan")


def test_resolve_invasion_shop_detects_pet_and_skill_reward_keys(
    mock_client, mock_sleep
):
    from hw_genie.commands.invasion import resolve_invasion_shop

    client, mock_call = mock_client
    mock_call.side_effect = [
        _res_from(
            {
                "1234": {
                    "id": 1234,
                    "slots": {
                        "1": {"reward": {"invasionFragmentPet": {"7": 1}}},
                        "2": {"reward": {"invasionFragmentPetRand": [1, 1]}},
                        "3": {"reward": {"invasionFragmentSkillRand": [1, 1]}},
                    },
                }
            }
        )
    ]
    assert resolve_invasion_shop(client) == (1234, None)


def test_shop_phase_stops_after_max_refreshes(mock_client, mock_sleep):
    from hw_genie.commands.invasion import (
        MAX_REFRESHES_PER_BATTLE,
        InvasionResult,
        run_shop_phase,
    )

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 1, "4051": 1, "4054": 1, "4010": 1, "4014": 1},
    )
    updated = _info([_boss_payload(2758, wins=0)], fragments=info["fragments"])
    empty_shop = {"id": 2064, "slots": {}}
    responses: list = [_res_from({"coin": {"1080": 100}}), _res_from(empty_shop)]
    for _ in range(MAX_REFRESHES_PER_BATTLE):
        responses.append(_res_from(empty_shop))
    responses.append(_res_from(updated))
    mock_call.side_effect = list(responses)
    result = InvasionResult(chapter_id=CHAPTER_ID)
    returned = run_shop_phase(client, info, result, "", shop_id=2064)
    assert returned is updated
    assert result.refreshes == MAX_REFRESHES_PER_BATTLE
    assert result.coins_spent == MAX_REFRESHES_PER_BATTLE * 3
    assert result.coin_balance == 100 - MAX_REFRESHES_PER_BATTLE * 3
    names = _call_names(mock_call)
    assert names.count(ApiAction.SHOP_REFRESH) == MAX_REFRESHES_PER_BATTLE
    assert names[-1] == ApiAction.INVASION_GET_INFO


def test_shop_phase_skips_shop_rpcs_when_team_all_level_7(
    mock_client, mock_sleep
):
    from hw_genie.commands.invasion import InvasionResult, run_shop_phase

    client, mock_call = mock_client
    maxed = {"4050": 7, "4051": 7, "4054": 7, "4010": 7, "4014": 7, "4052": 7}
    info = _info([_boss_payload(2758, wins=0)], fragments=maxed)
    updated = _info([_boss_payload(2758, wins=0)], fragments=maxed)
    mock_call.side_effect = [
        _res_from({"coin": {"1080": 100}}),
        _res_from(updated),
    ]
    result = InvasionResult(chapter_id=CHAPTER_ID)
    returned = run_shop_phase(client, info, result, "", shop_id=2064)
    assert returned is updated
    assert _call_names(mock_call) == [
        ApiAction.INVENTORY_GET,
        ApiAction.INVASION_GET_INFO,
    ]
    assert ApiAction.SHOP_GET not in _call_names(mock_call)
    assert ApiAction.SHOP_REFRESH not in _call_names(mock_call)


def test_farm_stops_at_max_farm_cycles(monkeypatch, mock_client, capsys):
    from hw_genie.commands import invasion

    client, mock_call = mock_client
    monkeypatch.setattr(invasion, "MAX_FARM_CYCLES", 2)
    monkeypatch.setattr(
        invasion,
        "fetch_invasion_info",
        lambda c: _hero_info([_boss_payload(2623, wins=0)]),
    )

    def fake_run(client_arg, **kwargs):
        return invasion.InvasionResult(
            chapter_id=CHAPTER_ID_HERO,
            bosses_won=1,
            chapter_completed=True,
        )

    monkeypatch.setattr(invasion, "run_invasion", fake_run)
    mock_call.side_effect = lambda payload, **kwargs: _res_from({"invasion": {}})
    result = invasion.run_invasion_farm(
        client, engine=_FakeEngine(), max_wins=5, account_alias="Alice"
    )
    assert result.is_failure is True
    assert result.cycles == 2
    assert result.bosses_won == 2
    assert result.error == "farm cycle limit exceeded (2)"
    assert _call_names(mock_call).count(ApiAction.INVASION_SET_ACTIVE_CHAPTER) == 1
    assert "farm cycle limit exceeded (2)" in capsys.readouterr().out


def test_shop_buy_success_frame_not_enough_stops_purchases(mock_client, mock_sleep):
    from hw_genie.commands.invasion import InvasionResult, run_shop_phase

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    slot = {
        "id": 1,
        "reward": {"invasionFragmentTitan": {"4050": 1, "4051": 1}},
        "bought": False,
        "cost": {"coin": {"1080": 24}},
    }
    updated = _info([_boss_payload(2758, wins=0)], fragments=info["fragments"])
    mock_call.side_effect = [
        _res_from({"coin": {"1080": 40}}),
        _res_from({"id": 2064, "slots": {"1": slot}}),
        _res_from({"error": True, "reason": "NotEnough"}),
        _res_from(updated),
    ]
    result = InvasionResult(chapter_id=CHAPTER_ID)
    returned = run_shop_phase(client, info, result, "", shop_id=2064)
    assert returned is updated
    assert result.coin_balance == 0
    assert result.items_bought == 0
    assert result.failed == 0
    assert result.last_error == "shopBuy failed (NotEnough)"
    assert _call_names(mock_call).count(ApiAction.SHOP_BUY) == 1


def test_farm_target_reached_with_info_fetch_failure_is_failure(
    monkeypatch, mock_client, capsys
):
    from hw_genie.commands import invasion

    client, mock_call = mock_client
    monkeypatch.setattr(
        invasion,
        "fetch_invasion_info",
        lambda c: _hero_info([_boss_payload(2623, wins=0)]),
    )
    monkeypatch.setattr(
        invasion,
        "run_invasion",
        lambda c, **k: invasion.InvasionResult(
            chapter_id=CHAPTER_ID_HERO,
            bosses_won=5,
            failed=1,
            last_error="invasion_getInfo failed (InternalError)",
        ),
    )
    result = invasion.run_invasion_farm(
        client, engine=_FakeEngine(), max_wins=5, account_alias="Alice"
    )
    assert result.is_failure is True
    assert result.failed == 1
    assert result.reached_max_wins is False
    assert result.last_error == "invasion_getInfo failed (InternalError)"
    assert "farm stopped" in capsys.readouterr().out
    assert _call_names(mock_call) == []


def test_select_emblem_description_only_error_preserves_detail(mock_client, mock_sleep):
    from hw_genie.commands.invasion import (
        InvasionReadError,
        InvasionResult,
        _run_emblem_step,
    )

    client, mock_call = mock_client
    mock_call.side_effect = [
        _res_from({"emblemIds": [8003]}),
        _res_from({"error": True, "description": "emblem locked detail"}),
    ]
    result = InvasionResult(chapter_id=CHAPTER_ID)
    with pytest.raises(InvasionReadError, match="emblem locked detail"):
        _run_emblem_step(client, result, "")
    assert result.emblems_selected == []


def test_surrender_description_only_error_preserves_detail(mock_client, mock_sleep):
    from hw_genie.commands.invasion import (
        InvasionReadError,
        InvasionResult,
        _surrender_chapter,
    )

    client, mock_call = mock_client
    mock_call.side_effect = [
        _res_from({"error": True, "description": "reset locked detail"})
    ]
    result = InvasionResult(chapter_id=CHAPTER_ID)
    with pytest.raises(InvasionReadError, match="reset locked detail"):
        _surrender_chapter(client, result, "")
    assert result.surrendered is False


def test_farm_inactive_event_errors_without_fallback_display(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.invasion import run_invasion_farm

    client, mock_call = mock_client
    info = {
        "id": 0,
        "actions": [],
        "fragments": {},
        "lives": 0,
        "activeChapterId": 0,
        "finishedChapters": [],
        "farmedChapters": [],
    }
    mock_call.side_effect = [_res_from(info)]
    result = run_invasion_farm(
        client, dry_run=True, engine=_FakeEngine(), account_alias="Alice"
    )
    assert result.is_failure is True
    assert result.error == "Invasion event is not active"
    out = capsys.readouterr().out
    assert "Invasion event is not active" in out
    assert "Farm target" not in out
    assert "fallback" not in out


@pytest.mark.parametrize(
    "cycle_kwargs",
    [{"stopped_before_last": True}, {"surrendered": True}],
)
def test_farm_reenters_after_stop_cycle(
    monkeypatch, mock_client, cycle_kwargs
):
    from hw_genie.commands import invasion

    client, mock_call = mock_client
    infos = iter(
        [
            _hero_info([_boss_payload(2623, wins=0)]),
            _hero_info([_boss_payload(2623, wins=0)]),
        ]
    )
    monkeypatch.setattr(invasion, "fetch_invasion_info", lambda c: next(infos))
    cycles = [
        invasion.InvasionResult(
            chapter_id=CHAPTER_ID_HERO, bosses_won=2, **cycle_kwargs
        ),
        invasion.InvasionResult(
            chapter_id=CHAPTER_ID_HERO,
            bosses_won=1,
            chapter_completed=True,
        ),
    ]
    monkeypatch.setattr(invasion, "run_invasion", lambda c, **k: cycles.pop(0))
    mock_call.side_effect = lambda payload, **kwargs: _res_from({"invasion": {}})
    result = invasion.run_invasion_farm(
        client, engine=_FakeEngine(), max_wins=3
    )
    assert result.is_failure is False
    assert result.bosses_won == 3
    assert result.cycles == 2
    assert _call_names(mock_call) == [ApiAction.INVASION_SET_ACTIVE_CHAPTER]


def test_farm_merges_cycle_totals(monkeypatch, mock_client):
    from hw_genie.commands import invasion

    client, mock_call = mock_client
    infos = iter(
        [
            _hero_info([_boss_payload(2623, wins=0)]),
            _hero_info([_boss_payload(2623, wins=0)]),
        ]
    )
    monkeypatch.setattr(invasion, "fetch_invasion_info", lambda c: next(infos))
    cycles = [
        invasion.InvasionResult(
            chapter_id=CHAPTER_ID_HERO,
            bosses_won=2,
            losses=1,
            battles_attempted=2,
            emblems_selected=[1],
            items_bought=1,
            refreshes=1,
            coins_spent=10,
            coins_earned=20,
            coin_balance=50,
            team=(4001, 4002, 4003, 4004, 4005),
            fragments={4001: 4},
            rewards={"coin:1080": 20},
            battle_kind="titan",
            shop_id=2064,
            lives_exhausted=True,
        ),
        invasion.InvasionResult(
            chapter_id=CHAPTER_ID_HERO,
            bosses_won=1,
            losses=0,
            battles_attempted=1,
            emblems_selected=[2],
            items_bought=2,
            refreshes=2,
            coins_spent=30,
            coins_earned=40,
            coin_balance=60,
            team=(4010, 4011, 4012, 4013, 4014),
            fragments={4001: 5},
            rewards={"coin:1080": 40, "item:1": 2},
            battle_kind="hero",
            shop_id=9967,
            chapter_completed=True,
        ),
    ]
    monkeypatch.setattr(invasion, "run_invasion", lambda c, **k: cycles.pop(0))
    mock_call.side_effect = lambda payload, **kwargs: _res_from({"invasion": {}})
    result = invasion.run_invasion_farm(
        client, engine=_FakeEngine(), max_wins=3
    )
    assert result.is_failure is False
    assert result.cycles == 2
    assert result.bosses_won == 3
    assert result.losses == 1
    assert result.battles_attempted == 3
    assert result.emblems_selected == [1, 2]
    assert result.items_bought == 3
    assert result.refreshes == 3
    assert result.coins_spent == 40
    assert result.coins_earned == 60
    assert result.coin_balance == 60
    assert result.team == (4010, 4011, 4012, 4013, 4014)
    assert result.fragments == {4001: 5}
    assert result.battle_kind == "hero"
    assert result.shop_id == 9967
    assert result.rewards == {"coin:1080": 60, "item:1": 2}
    assert result.reached_max_wins is True


def test_apply_buy_response_ignores_zero_and_negative_amounts():
    from hw_genie.commands.invasion import _apply_buy_response

    levels = {4050: 3, 4051: 6}
    _apply_buy_response(
        {
            "invasionFragmentTitan": {
                "4050": 0,
                "4051": -2,
                "4010": -1,
            },
            "fragments": {"4050": 0, "4010": -3},
        },
        levels,
        "titan",
    )
    assert levels == {4050: 3, 4051: 6}

    _apply_buy_response(
        {"invasionFragmentTitan": {"4050": 2, "4010": 1}},
        levels,
        "titan",
    )
    assert levels == {4050: 5, 4051: 6, 4010: 1}


@pytest.mark.parametrize(
    ("session_data", "expected_user_id"),
    [
        ({"player": {"id": 777}}, "777"),
        ({"player": {"userId": 888}}, "888"),
        ({"player": {"id": 777, "userId": 888}}, "777"),
        ({}, ""),
        ({"player": "not-a-dict"}, ""),
        ("not-a-dict", ""),
    ],
)
def test_build_invasion_engine_falls_back_to_stored_session_player(
    monkeypatch, session_data, expected_user_id
):
    from hw_genie.commands import invasion
    from hw_genie.core.session_manager import SessionManager

    seen: dict = {}
    loaded_aliases: list[str] = []

    def fake_default_engine(mode="estimate", *, auth_server_url="", user_id="", headers=None):
        seen.update(mode=mode, auth_server_url=auth_server_url, user_id=user_id)
        return "engine"

    def fake_load(alias):
        loaded_aliases.append(alias)
        if isinstance(session_data, BaseException):
            raise session_data
        return session_data

    monkeypatch.setattr("hw_genie.battle.engine.get_default_engine", fake_default_engine)
    monkeypatch.setattr(SessionManager, "load", staticmethod(fake_load))
    result = invasion.build_invasion_engine(
        {}, engine_mode="hybrid", account_alias="Alice"
    )
    assert result == "engine"
    assert seen["user_id"] == expected_user_id
    assert loaded_aliases == ["Alice"]


def test_build_invasion_engine_swallows_session_load_error(monkeypatch, caplog):
    import logging

    from hw_genie.commands import invasion
    from hw_genie.core.session_manager import SessionManager

    seen: dict = {}

    def fake_default_engine(mode="estimate", *, auth_server_url="", user_id="", headers=None):
        seen.update(user_id=user_id)
        return "engine"

    def raising_load(alias):
        raise RuntimeError("db unavailable")

    monkeypatch.setattr("hw_genie.battle.engine.get_default_engine", fake_default_engine)
    monkeypatch.setattr(SessionManager, "load", staticmethod(raising_load))
    with caplog.at_level(logging.WARNING, logger="hw_genie.commands.invasion"):
        assert (
            invasion.build_invasion_engine({}, engine_mode="hybrid", account_alias="Alice")
            == "engine"
        )
    assert seen["user_id"] == ""
    assert (
        "Invasion user_id fallback session load failed for Alice: db unavailable"
        in caplog.text
    )


def test_dry_run_unknown_kind_noncomplete_fails_after_shop_detection_failure(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={},
        lives=3,
        active_chapter=CHAPTER_ID,
    )
    mock_call.side_effect = [_res_from(info), _res_from({"9999": {"id": 9999, "slots": {}}})]
    result = run_invasion(client, dry_run=True, account_alias="Alice")
    assert result.is_failure is True
    assert result.already_complete is False
    assert "could not detect Invasion battle kind" in (result.error or "")
    assert _call_names(mock_call) == [
        ApiAction.INVASION_GET_INFO,
        ApiAction.SHOP_GET_ALL,
    ]
    assert "could not detect Invasion battle kind" in capsys.readouterr().out


def test_dry_run_already_complete_unknown_kind_is_success(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=1)],
        fragments={},
        lives=3,
        active_chapter=CHAPTER_ID,
    )
    mock_call.side_effect = [_res_from(info)]
    result = run_invasion(client, dry_run=True, account_alias="Alice")
    assert result.is_failure is False
    assert result.already_complete is True
    assert result.chapter_completed is True
    assert result.battle_kind is None
    assert _call_names(mock_call) == [ApiAction.INVASION_GET_INFO]
    out = capsys.readouterr().out
    assert "Chapter is already complete." in out


def test_cmd_invasion_non_dry_builds_engine_and_forwards_options(monkeypatch):
    import hw_genie.main as main_mod
    from hw_genie.commands.invasion import InvasionResult

    client_obj = MagicMock()
    captured: dict = {}
    monkeypatch.setattr(main_mod, "resolve_account", lambda account: "Alice")
    monkeypatch.setattr(
        main_mod, "_ensure_session", lambda args, account=None: {"x-auth-token": "t"}
    )
    monkeypatch.setattr(main_mod, "HWClient", lambda headers: client_obj)

    def fake_build(headers, **kwargs):
        captured["build"] = (headers, kwargs)
        return "ENGINE"

    monkeypatch.setattr("hw_genie.commands.invasion.build_invasion_engine", fake_build)

    def fake_run(client, **kwargs):
        captured["run"] = (client, kwargs)
        return InvasionResult(chapter_id=CHAPTER_ID)

    monkeypatch.setattr("hw_genie.commands.invasion.run_invasion", fake_run)
    args = type(
        "A",
        (),
        {
            "account": "Alice",
            "dry_run": False,
            "chapter_id": CHAPTER_ID,
            "engine": "playwright",
            "auth_server_url": "http://127.0.0.1:9999",
            "stop_before_last": True,
            "surrender_before_last": True,
            "battle_delay": 12.5,
        },
    )()
    main_mod.cmd_invasion(args)
    assert captured["build"] == (
        {"x-auth-token": "t"},
        {
            "engine_mode": "playwright",
            "auth_server_url": "http://127.0.0.1:9999",
            "account_alias": "Alice",
            "client": client_obj,
        },
    )
    run_client, kwargs = captured["run"]
    assert run_client is client_obj
    assert kwargs == {
        "dry_run": False,
        "chapter_id": CHAPTER_ID,
        "engine": "ENGINE",
        "account_alias": "Alice",
        "stop_before_last": True,
        "surrender_before_last": True,
        "battle_delay": 12.5,
    }


def test_poll_refreshed_auth_token_cancel_during_final_refresh(
    monkeypatch, mock_client, mock_sleep
):
    from hw_genie import runner
    from hw_genie.commands.invasion import (
        InvasionInterruptedError,
        _send,
    )
    from hw_genie.core.client import HWAuthError

    client, mock_call = mock_client
    client.update_headers({"x-auth-token": "old"})
    monkeypatch.setattr(runner, "_AUTH_REFRESH_POLLS", 1)
    monkeypatch.setattr(runner, "_AUTH_REFRESH_WAIT", 0)
    refresh_calls = {"n": 0}

    def refresh():
        refresh_calls["n"] += 1
        if refresh_calls["n"] >= 2:
            runner.request_cancel()
        return {"x-auth-token": "old"}

    client._invasion_refresh_auth = refresh
    mock_call.side_effect = [HWAuthError("expired")]
    try:
        with pytest.raises(InvasionInterruptedError):
            _send(client, ApiAction.INVASION_GET_INFO)
    finally:
        runner.reset_cancel()
    assert mock_call.call_count == 1


def test_refresh_headers_best_effort_reraises_interrupted():
    from hw_genie.commands.invasion import (
        InvasionInterruptedError,
        _refresh_headers_best_effort,
    )

    def refresh():
        raise InvasionInterruptedError("interrupted by user")

    with pytest.raises(InvasionInterruptedError):
        _refresh_headers_best_effort(refresh, context="auth retry")


def test_farm_defensive_unexpected_cycle_result_fails_visibly(
    monkeypatch, mock_client, capsys
):
    from hw_genie.commands import invasion

    client, mock_call = mock_client
    monkeypatch.setattr(
        invasion,
        "fetch_invasion_info",
        lambda c: _hero_info([_boss_payload(2623, wins=0)]),
    )
    monkeypatch.setattr(
        invasion,
        "run_invasion",
        lambda c, **k: invasion.InvasionResult(chapter_id=CHAPTER_ID_HERO),
    )
    mock_call.side_effect = lambda payload, **kwargs: _res_from({"invasion": {}})
    result = invasion.run_invasion_farm(
        client, engine=_FakeEngine(), max_wins=1, account_alias="Alice"
    )
    assert result.is_failure is True
    assert result.error == "farm cycle stopped unexpectedly"
    assert "farm cycle stopped unexpectedly" in capsys.readouterr().out


def test_resolve_farm_target_malformed_info_falls_back_and_logs(
    mock_client, mock_sleep, caplog
):
    import logging

    from hw_genie.commands.invasion import resolve_farm_target

    client, mock_call = mock_client
    mock_call.side_effect = [_res_from({"actions": "not-a-list"})]
    with caplog.at_level(logging.WARNING, logger="hw_genie.commands.invasion"):
        assert resolve_farm_target(client, None) == (59, None, "fallback")
    assert "Invasion target detection failed while reading event info" in caplog.text
    assert "invalid 'actions'" in caplog.text


def test_resolve_farm_target_malformed_quest_falls_back_and_logs(
    mock_client, mock_sleep, caplog
):
    import logging

    from hw_genie.commands.invasion import resolve_farm_target

    client, mock_call = mock_client
    info = _hero_info([_boss_payload(2623, wins=0)])
    mock_call.side_effect = [_res_from(info), _res_from(["not-a-dict"])]
    with caplog.at_level(logging.WARNING, logger="hw_genie.commands.invasion"):
        assert resolve_farm_target(client, None) == (59, None, "fallback")
    assert "Invasion target detection failed while reading quests" in caplog.text
    assert "invalid quest entry" in caplog.text


def test_send_logs_poll_refresh_exception_and_falls_back(
    monkeypatch, mock_client, mock_sleep, caplog
):
    import logging

    from hw_genie import runner
    from hw_genie.commands.invasion import _send
    from hw_genie.core.client import HWAuthError

    client, mock_call = mock_client
    client.update_headers({"x-auth-token": "old"})
    monkeypatch.setattr(runner, "_AUTH_REFRESH_POLLS", 1)
    monkeypatch.setattr(runner, "_AUTH_REFRESH_WAIT", 0)
    refresh_calls = {"n": 0}

    def refresh():
        refresh_calls["n"] += 1
        if refresh_calls["n"] >= 2:
            raise RuntimeError("poll refresh boom")
        return {"x-auth-token": "old"}

    client._invasion_refresh_auth = refresh
    mock_call.side_effect = [HWAuthError("expired")]
    with caplog.at_level(logging.WARNING, logger="hw_genie.commands.invasion"):
        with pytest.raises(HWAuthError, match="expired"):
            _send(client, ApiAction.INVASION_GET_INFO)
    assert "Invasion auth refresh failed during auth retry: poll refresh boom" in caplog.text


def test_farm_fatal_error_preserved_when_cancel_flag_is_set(
    monkeypatch, mock_client
):
    from hw_genie import runner
    from hw_genie.commands import invasion

    client, mock_call = mock_client
    monkeypatch.setattr(
        invasion,
        "fetch_invasion_info",
        lambda c: _hero_info([_boss_payload(2623, wins=0)]),
    )

    def fake_run(client_arg, **kwargs):
        runner.request_cancel()
        return invasion.InvasionResult(
            chapter_id=CHAPTER_ID_HERO,
            error="invasion_getInfo failed (InternalError)",
            failed=0,
        )

    monkeypatch.setattr(invasion, "run_invasion", fake_run)
    mock_call.side_effect = lambda payload, **kwargs: _res_from({"invasion": {}})
    try:
        result = invasion.run_invasion_farm(
            client, engine=_FakeEngine(), max_wins=1
        )
    finally:
        runner.reset_cancel()
    assert result.is_failure is True
    assert result.error == "invasion_getInfo failed (InternalError)"
    assert _call_names(mock_call) == []


def test_cancel_after_boss_start_skips_engine_calc(mock_client, mock_sleep):
    from hw_genie import runner
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    responses = iter(
        [
            _res_from(info),
            _res_from(TITAN_SHOP_ALL),
            _res_from({"emblemIds": []}),
            _res_from({"coin": {"1080": 0}}),
            _res_from({"id": 2064, "slots": {}}),
            _res_from(info),
            _res_from(_battle(2758)),
        ]
    )

    def fake_call(payload, **kwargs):
        call = payload["calls"][0]
        result = next(responses)
        if call["name"] == ApiAction.INVASION_BOSS_START:
            runner.request_cancel()
        return result

    mock_call.side_effect = fake_call
    engine = _FakeEngine()
    try:
        result = run_invasion(
            client, chapter_id=CHAPTER_ID, engine=engine, battle_delay=0
        )
    finally:
        runner.reset_cancel()
    assert result.interrupted is True
    assert result.is_failure is False
    assert result.error is None
    assert engine.battles == []
    assert ApiAction.INVASION_BOSS_END not in _call_names(mock_call)


def test_cancel_during_calc_with_empty_progress_is_interrupted(
    mock_client, mock_sleep
):
    from hw_genie import runner
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
    )
    responses = iter(
        [
            _res_from(info),
            _res_from(TITAN_SHOP_ALL),
            _res_from({"emblemIds": []}),
            _res_from({"coin": {"1080": 0}}),
            _res_from({"id": 2064, "slots": {}}),
            _res_from(info),
            _res_from(_battle(2758)),
        ]
    )

    class CancelDuringCalcEngine(_FakeEngine):
        def calc(self, battle: dict) -> BattleEstimate:
            self.battles.append(battle)
            runner.request_cancel()
            return BattleEstimate(win=False, stars=0, progress=[])

    mock_call.side_effect = lambda *a, **k: next(responses)
    try:
        result = run_invasion(
            client,
            chapter_id=CHAPTER_ID,
            engine=CancelDuringCalcEngine(),
            battle_delay=0,
        )
    finally:
        runner.reset_cancel()
    assert result.interrupted is True
    assert result.is_failure is False
    assert result.error is None
    assert result.last_error is None
    assert result.losses == 0
    assert ApiAction.INVASION_BOSS_END not in _call_names(mock_call)


def test_attach_auth_refresher_logs_listener_failure(monkeypatch, caplog):
    import logging

    from hw_genie.commands.invasion import attach_auth_refresher

    client = MagicMock()
    client.headers = {"x-auth-token": "old"}
    listener = MagicMock(side_effect=RuntimeError("listener boom"))
    client._invasion_engine_header_listeners = [listener]
    monkeypatch.setattr(
        "hw_genie.commands.invasion.load_session_headers",
        lambda alias, fresh=False: {"x-auth-token": "fresh"},
    )
    attach_auth_refresher(client, "Alice")
    with caplog.at_level(logging.WARNING, logger="hw_genie.commands.invasion"):
        assert client._invasion_refresh_auth() == {"x-auth-token": "fresh"}
    client.update_headers.assert_called_once_with({"x-auth-token": "fresh"})
    assert (
        "Invasion engine header refresh listener failed for Alice: listener boom"
        in caplog.text
    )


def test_needs_more_shopping_aligns_with_desired_hero_and_titan_targets():
    from hw_genie.commands.invasion import (
        TARGET_TITAN_IDS,
        _desired_slot_key,
        _needs_more_shopping,
    )

    hero_levels = {10: 7, 41: 7, 2: 7, 16: 7, 4: 7}
    base_powers = {10: 1000, 41: 1000, 2: 1000, 16: 1000, 4: 1000}
    assert _needs_more_shopping(hero_levels, (), "hero", base_powers) is False
    high_powers = {**base_powers, 46: 2000}
    assert _needs_more_shopping(hero_levels, (), "hero", high_powers) is True
    low_powers = {**base_powers, 17: 500}
    assert _needs_more_shopping(hero_levels, (), "hero", low_powers) is False
    pet_powers = {**base_powers, 6001: 999999}
    assert _needs_more_shopping(hero_levels, (), "hero", pet_powers) is False
    hero_slot = {
        "reward": {"invasionFragmentHero": {"46": 1}},
        "bought": False,
        "cost": {"coin": {"1080": 12}},
    }
    assert _desired_slot_key(1, hero_slot, hero_levels, (), "hero", high_powers)

    titan_levels = {4054: 7, 4014: 7, 4051: 7, 4050: 7, 4010: 7}
    assert (
        _needs_more_shopping(titan_levels, TARGET_TITAN_IDS, "titan") is True
    )
    titan_slot = {
        "reward": {"invasionFragmentTitan": {"4052": 1}},
        "bought": False,
        "cost": {"coin": {"1080": 12}},
    }
    assert _desired_slot_key(
        1, titan_slot, titan_levels, TARGET_TITAN_IDS, "titan"
    )
    titan_all = {**titan_levels, 4052: 7}
    assert (
        _needs_more_shopping(titan_all, TARGET_TITAN_IDS, "titan") is False
    )


def test_run_invasion_unknown_kind_calls_shop_get_all_once(
    mock_client, mock_sleep
):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={},
        active_chapter=CHAPTER_ID,
    )
    mock_call.side_effect = [
        _res_from(info),
        _res_from(TITAN_SHOP_ALL),
    ]
    result = run_invasion(
        client,
        chapter_id=CHAPTER_ID,
        engine=_FakeEngine(),
        stop_before_last=True,
        battle_delay=0,
    )
    assert result.stopped_before_last is True
    assert result.is_failure is False
    names = _call_names(mock_call)
    assert names == [ApiAction.INVASION_GET_INFO, ApiAction.SHOP_GET_ALL]
    assert names.count(ApiAction.SHOP_GET_ALL) == 1


def test_switch_from_titan_to_hero_with_empty_fragments_uses_shop_kind(
    mock_client, mock_sleep
):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    old_info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3},
        active_chapter=111,
    )
    new_info = _hero_info(
        [_boss_payload(2623, wins=0)],
        fragments={},
        active_chapter=CHAPTER_ID_HERO,
    )
    mock_call.side_effect = [
        _res_from(old_info),
        _res_from({"invasion": new_info}),
        _res_from(new_info),
        _res_from(HERO_SHOP_ALL),
        _res_from(HERO_POWERS),
    ]
    engine = _FakeEngine()
    result = run_invasion(
        client,
        chapter_id=CHAPTER_ID_HERO,
        engine=engine,
        stop_before_last=True,
        battle_delay=0,
    )
    assert result.is_failure is False
    assert result.stopped_before_last is True
    assert result.battle_kind == "hero"
    assert result.shop_id == 9967
    assert engine.config_getter == "get_invasion"


def test_dry_run_active_chapter_mismatch_returns_before_plan(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3},
        active_chapter=111,
    )
    mock_call.side_effect = [_res_from(info)]
    result = run_invasion(client, dry_run=True, chapter_id=CHAPTER_ID)
    assert result.is_failure is False
    assert result.chapter_id == CHAPTER_ID
    assert result.last_error == f"dry-run: would set active chapter to {CHAPTER_ID}"
    assert result.fragments == {}
    assert result.team == ()
    assert result.shop_id is None
    assert _call_names(mock_call) == [ApiAction.INVASION_GET_INFO]
    out = capsys.readouterr().out
    assert f"would set active chapter to {CHAPTER_ID}" in out
    assert "Dry-run: no Invasion operations executed." in out


def test_dry_run_active_chapter_mismatch_with_zero_lives(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={"4050": 3, "4051": 3, "4054": 3},
        lives=0,
        active_chapter=111,
    )
    mock_call.side_effect = [_res_from(info)]
    result = run_invasion(client, dry_run=True, chapter_id=CHAPTER_ID)
    assert result.is_failure is True
    assert result.error == "no lives left"
    assert result.last_error is None
    assert result.lives_exhausted is True
    assert result.fragments == {}
    assert result.team == ()
    assert result.shop_id is None
    assert _call_names(mock_call) == [ApiAction.INVASION_GET_INFO]
    out = capsys.readouterr().out
    assert "No lives left" in out
    assert "would set active chapter" not in out
    assert "Chapter: active=" not in out
    assert "kind=titan" not in out
    assert "boss=2758" not in out


def test_dry_run_completed_closed_chapter_skips_chapter_mismatch_and_shop(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info([], fragments={}, lives=3, active_chapter=0)
    info["finishedChapters"] = [CHAPTER_ID]
    mock_call.side_effect = [_res_from(info)]
    result = run_invasion(client, dry_run=True, chapter_id=CHAPTER_ID)
    assert result.is_failure is False
    assert result.error is None
    assert result.last_error is None
    assert result.already_complete is True
    assert result.chapter_completed is True
    assert result.battle_kind is None
    assert result.fragments == {}
    assert _call_names(mock_call) == [ApiAction.INVASION_GET_INFO]
    out = capsys.readouterr().out
    assert "Chapter is already complete." in out
    assert "would set active chapter" not in out
    assert "Chapter: active=" not in out
    assert "kind=" not in out
    assert "boss=" not in out


def test_dry_run_active_chapter_mismatch_with_unknown_kind_and_shop_failure(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.invasion import run_invasion

    client, mock_call = mock_client
    info = _info(
        [_boss_payload(2758, wins=0)],
        fragments={},
        active_chapter=111,
    )
    # A failing shopGetAll response is queued to prove the mismatch path never
    # reaches shop detection.
    mock_call.side_effect = [_res_from(info), _err_res("NotAvailable")]
    result = run_invasion(client, dry_run=True, chapter_id=CHAPTER_ID)
    assert result.is_failure is False
    assert result.error is None
    assert result.last_error == f"dry-run: would set active chapter to {CHAPTER_ID}"
    assert result.fragments == {}
    assert result.team == ()
    assert result.shop_id is None
    assert _call_names(mock_call) == [ApiAction.INVASION_GET_INFO]
    out = capsys.readouterr().out
    assert f"would set active chapter to {CHAPTER_ID}" in out
    assert "Dry-run: no Invasion operations executed." in out
    assert "Could not detect Invasion shop yet" not in out
    assert "kind=" not in out
    assert "lives=" not in out
    assert "boss=" not in out


def test_farm_does_not_duplicate_interrupted_message(
    monkeypatch, mock_client, capsys
):
    from hw_genie.commands import invasion

    client, _mock_call = mock_client
    monkeypatch.setattr(
        invasion,
        "fetch_invasion_info",
        lambda c: _hero_info([_boss_payload(2623, wins=0)]),
    )

    def fake_run(client_arg, **kwargs):
        print("⚠️  [Alice] Interrupted by user.", flush=True)
        return invasion.InvasionResult(
            chapter_id=CHAPTER_ID_HERO, interrupted=True
        )

    monkeypatch.setattr(invasion, "run_invasion", fake_run)
    result = invasion.run_invasion_farm(
        client, engine=_FakeEngine(), max_wins=1, account_alias="Alice"
    )
    assert result.interrupted is True
    assert result.is_failure is False
    out = capsys.readouterr().out
    assert out.count("Interrupted by user.") == 1

def test_summarize_invasion_team_uses_library_names_and_fallback(capsys):
    from hw_genie.commands.invasion import InvasionResult
    from hw_genie.core.library import save_library
    from hw_genie.runner import summarize_invasion

    result = InvasionResult(chapter_id=CHAPTER_ID, team=(4054, 4014))
    save_library(
        {"hero": {"4054": "A", "4014": "B"}},
        locale="en",
        source={},
    )
    summarize_invasion([("Alice", (result, None))])
    out = capsys.readouterr().out
    assert "team 4054 (A),4014 (B)" in out

    save_library({}, locale="en", source={})
    summarize_invasion([("Alice", (result, None))])
    out = capsys.readouterr().out
    assert "team 4054,4014" in out

def test_invasion_dry_run_shows_library_names_for_fragments_and_team(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.invasion import run_invasion
    from hw_genie.core.library import save_library

    save_library(
        {
            "hero": {
                "4050": "Fifty",
                "4051": "FiftyOne",
                "4054": "FiftyFour",
                "4010": "Ten",
                "4014": "Fourteen",
            }
        },
        locale="en",
        source={},
    )
    client, mock_call = mock_client
    fragments = {"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1}
    info = _info([_boss_payload(2758, wins=0)], fragments=fragments)
    mock_call.side_effect = [
        _res_from(info),
        _res_from(TITAN_SHOP_ALL),
        _res_from({"coin": {"1080": 42}}),
        _res_from({"id": 2064, "slots": {}}),
    ]

    result = run_invasion(client, dry_run=True, account_alias="Alice")

    assert result.is_failure is False
    out = capsys.readouterr().out
    assert "4050 (Fifty): Lv3" in out
    assert "4051 (FiftyOne): Lv3" in out
    assert (
        "team: 4054 (FiftyFour),4014 (Fourteen),4051 (FiftyOne),"
        "4050 (Fifty),4010 (Ten)"
    ) in out


def test_invasion_boss_start_shows_library_names(mock_client, mock_sleep, capsys):
    from hw_genie.commands.invasion import run_invasion
    from hw_genie.core.library import save_library

    save_library(
        {
            "hero": {
                "4054": "FiftyFour",
                "4014": "Fourteen",
                "4051": "FiftyOne",
                "4050": "Fifty",
                "4010": "Ten",
            }
        },
        locale="en",
        source={},
    )
    client, mock_call = mock_client
    state = {"finished": 0}

    def info_for_state() -> dict:
        if state["finished"] >= 2:
            actions = [
                _boss_payload(2758, wins=1),
                _boss_payload(2759, wins=1, prev_defeated=True),
            ]
        elif state["finished"] == 1:
            actions = [
                _boss_payload(2758, wins=1),
                _boss_payload(2759, wins=0, prev_defeated=True),
            ]
        else:
            actions = [
                _boss_payload(2758, wins=0),
                _boss_payload(2759, wins=0, prev_defeated=False),
            ]
        return _info(
            actions,
            fragments={"4050": 3, "4051": 3, "4054": 3, "4010": 1, "4014": 1},
        )

    emblem_rolls = {"count": 0}

    def fake_call(payload, **kwargs):
        call = payload["calls"][0]
        name = call["name"]
        if name == ApiAction.INVASION_GET_INFO:
            return _res_from(info_for_state())
        if name == ApiAction.INVASION_ROLL_EMBLEMS:
            emblem_rolls["count"] += 1
            if emblem_rolls["count"] == 1:
                return _res_from({"emblemIds": [], "rerollsUsed": 0, "rerollsLeft": 0})
            return _res_from({"emblemIds": [8006, 8008], "rerollsUsed": 0, "rerollsLeft": 0})
        if name == ApiAction.INVASION_SELECT_EMBLEM:
            return _res_from({"error": False})
        if name == ApiAction.SHOP_GET_ALL:
            return _res_from(TITAN_SHOP_ALL)
        if name == ApiAction.INVENTORY_GET:
            return _res_from({"coin": {"1080": 0}})
        if name == ApiAction.SHOP_GET:
            return _res_from({"id": 2064, "slots": {}})
        if name == ApiAction.INVASION_BOSS_START:
            return _res_from(_battle(int(call["args"]["id"])))
        if name == ApiAction.INVASION_BOSS_END:
            state["finished"] += 1
            return _res_from(
                {"replay": {}, "reward": {"coin": {"1080": 36}}, "exchangeLivesReward": None}
            )
        raise AssertionError(f"unexpected call: {name}")

    mock_call.side_effect = fake_call
    result = run_invasion(
        client, chapter_id=CHAPTER_ID, engine=_FakeEngine(), account_alias="Alice"
    )

    assert result.is_failure is False
    out = capsys.readouterr().out
    assert (
        "team=4054 (FiftyFour),4014 (Fourteen),4051 (FiftyOne),"
        "4050 (Fifty),4010 (Ten) kind=titan"
    ) in out
