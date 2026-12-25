import logging
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from hw_genie.commands.asgard_raid import (
    DAMAGE_REWARD_THRESHOLDS,
    REWARD_KIND_BOSS,
    REWARD_KIND_DAMAGE,
    REWARD_KIND_STANDING,
    REWARD_STANDING_CLAN,
    REWARD_STANDING_USER,
    AsgardPendingRewards,
    AsgardRaidError,
    AsgardRaidRunResult,
    AsgardRaidTeamResult,
    AsgardRewardResult,
    AsgardTeam,
    claim_pending_rewards,
    detect_boss,
    detect_pending_rewards,
    import_teams_from_log,
    list_asgard_raid_teams,
    parse_end_detail,
    parse_favor_args,
    parse_heroes,
    parse_logged_teams,
    remove_asgard_raid_team,
    resolve_player_id,
    run_asgard_raid,
    set_asgard_raid_team,
    validate_boss,
    validate_pet,
    validate_slot,
    validate_team,
)
from hw_genie.core.client import HWAuthError, ResponseStatus
from hw_genie.core.session_manager import SessionManager
from hw_genie.runner import summarize_asgard_raid

# start / end / reward calls are spaced with client.sleep(); keep tests fast.
pytestmark = pytest.mark.usefixtures("mock_sleep")


def _register_alice(player_id: str = "11111111") -> None:
    SessionManager.save(
        "Alice",
        {"headers": {"x-auth-token": "test"}, "player": {"id": player_id, "name": "Alice"}},
    )


def _team(
    slot: int = 1,
    *,
    boss: str = "maestro",
    heroes: tuple[int, ...] = (50, 60, 58, 51, 72),
    pet: int | None = 6005,
    favor: dict[int, int] | None = None,
    enabled: bool = True,
    memo: str | None = None,
) -> AsgardTeam:
    return AsgardTeam(
        boss=boss,
        slot=slot,
        heroes=heroes,
        pet=pet,
        favor={heroes[0]: 6005} if favor is None else favor,
        enabled=enabled,
        memo=memo,
    )


def _info(
    *,
    maestro: bool = True,
    attempts: int = 5,
    damage: int = 0,
    points: int = 920,
    boss_killed: dict | None = None,
    boss_reward: dict | None = None,
    damage_reward: dict | None = None,
) -> dict:
    buff_ids = [113, 114, 115] if maestro else [63, 64]
    shop = {str(index + 6): {"buffId": buff_id} for index, buff_id in enumerate(buff_ids)}
    user_stats: dict = {"damage": str(damage), "points": str(points)}
    if boss_reward is not None:
        user_stats["bossReward"] = boss_reward
    if damage_reward is not None:
        user_stats["damageReward"] = damage_reward
    response: dict = {
        "shop": shop,
        "bossAttempts": attempts,
        "userStats": user_stats,
    }
    if boss_killed is not None:
        response["stats"] = {"bossKilled": boss_killed}
    return {"response": response}


def _ok(detail: dict) -> MagicMock:
    res = MagicMock()
    res.is_success = True
    res.error_name = None
    res.status = ResponseStatus.SUCCESS
    res.detail = detail
    return res


def _err(name: str = "NotAvailable") -> MagicMock:
    res = MagicMock()
    res.is_success = False
    res.error_name = name
    res.status = ResponseStatus.ERROR
    res.detail = {"name": name}
    return res


def _start_detail() -> dict:
    return {"response": {"battle": {"type": "clan_raid", "seed": 878872284}}}


def _end_detail(
    damage: int = 35_790_884, replay: str = "r1", after_invalid: bool = True
) -> dict:
    result = {"win": False, "stars": 0, "damage": {"1": damage, "2": 0}}
    if after_invalid:
        result["afterInvalid"] = True
    return {"response": {"result": result, "replay": replay}}


def _reward_ok() -> MagicMock:
    return _ok({"response": {}})


def _battle_entry(
    start_time: int,
    heroes: list[int],
    pet: int | None,
    favor: dict[int, int],
    battle_id: int,
    damage: int = 0,
) -> dict:
    attackers = {}
    for hero in heroes:
        attackers[str(hero)] = {
            "id": hero,
            "type": "hero",
            "favorPetId": favor.get(hero, 0),
        }
    if pet is not None:
        attackers[str(pet)] = {
            "id": pet,
            "type": "pet",
            "petId": None,
            "favorPetId": None,
        }
    return {
        "id": str(battle_id),
        "startTime": start_time,
        "type": "clan_raid",
        "attackers": attackers,
        "result": {"damage": {"1": damage, "2": 0}},
    }


# --- validation -----------------------------------------------------------


@pytest.mark.parametrize("slot", [1, 2, 3, 4, 5])
def test_validate_slot_accepts_1_to_5(slot):
    assert validate_slot(slot) == slot


@pytest.mark.parametrize("slot", [0, 6, -1, "x"])
def test_validate_slot_rejects_out_of_range(slot):
    with pytest.raises(AsgardRaidError):
        validate_slot(slot)


@pytest.mark.parametrize("boss", ["osh", "maestro", " Maestro "])
def test_validate_boss_accepts_known_keys(boss):
    assert validate_boss(boss) == boss.strip().lower()


def test_validate_boss_rejects_unknown():
    with pytest.raises(AsgardRaidError):
        validate_boss("orchestra")


def test_parse_heroes_requires_five_unique_positive_ids():
    assert parse_heroes([1, 2, 3, 4, 5]) == (1, 2, 3, 4, 5)
    with pytest.raises(AsgardRaidError):
        parse_heroes(None)
    with pytest.raises(AsgardRaidError):
        parse_heroes([1, 2, 3, 4])
    with pytest.raises(AsgardRaidError):
        parse_heroes([1, 2, 3, 4, 4])
    with pytest.raises(AsgardRaidError):
        parse_heroes([1, 2, 3, 4, 0])
    with pytest.raises(AsgardRaidError):
        parse_heroes([1, 2, 3, 4, "x"])


def test_parse_favor_args():
    assert parse_favor_args(["1=6001", "2=6002"]) == {1: 6001, 2: 6002}
    assert parse_favor_args(None) == {}
    with pytest.raises(AsgardRaidError):
        parse_favor_args(["1"])
    with pytest.raises(AsgardRaidError):
        parse_favor_args(["1=6001", "1=6002"])


def test_validate_pet():
    assert validate_pet(None) is None
    assert validate_pet(6005) == 6005
    with pytest.raises(AsgardRaidError):
        validate_pet(0)
    with pytest.raises(AsgardRaidError):
        validate_pet("x")


def test_validate_team_rejects_favor_outside_team():
    team = _team(favor={99: 6001})
    with pytest.raises(AsgardRaidError):
        validate_team(team)


# --- storage --------------------------------------------------------------


def test_team_storage_roundtrip_and_upsert():
    _register_alice()
    team = _team(slot=1, memo="template")
    set_asgard_raid_team("Alice", team)
    assert list_asgard_raid_teams("Alice", "maestro") == [team]

    updated = _team(
        slot=1,
        heroes=(13, 46, 40, 64, 29),
        pet=6002,
        favor={13: 6003},
        enabled=False,
        memo="updated",
    )
    set_asgard_raid_team("Alice", updated)
    teams = list_asgard_raid_teams("Alice", "maestro")
    assert teams == [updated]

    set_asgard_raid_team("Alice", _team(slot=2, heroes=(1, 2, 3, 4, 5)))
    assert [t.slot for t in list_asgard_raid_teams("Alice", "maestro")] == [1, 2]


def test_team_storage_is_per_boss():
    _register_alice()
    set_asgard_raid_team("Alice", _team(slot=1, boss="osh"))
    set_asgard_raid_team("Alice", _team(slot=1, boss="maestro"))
    assert len(list_asgard_raid_teams("Alice")) == 2
    assert len(list_asgard_raid_teams("Alice", "osh")) == 1
    assert len(list_asgard_raid_teams("Alice", "maestro")) == 1


def test_remove_team_and_unknown_raises():
    _register_alice()
    set_asgard_raid_team("Alice", _team(slot=1))
    remove_asgard_raid_team("Alice", "maestro", 1)
    assert list_asgard_raid_teams("Alice", "maestro") == []
    with pytest.raises(AsgardRaidError, match="No Maestro team"):
        remove_asgard_raid_team("Alice", "maestro", 1)


# --- detection / parsing --------------------------------------------------


def test_detect_boss_from_shop_signature():
    assert detect_boss(_info(maestro=True)["response"]) == "maestro"
    assert detect_boss(_info(maestro=False)["response"]) == "osh"
    assert detect_boss({"shop": {}}) is None
    assert detect_boss({"shop": {"6": {"buffId": 999}}}) is None


def test_detect_boss_falls_back_to_active_buffs():
    assert detect_boss({"shop": {}, "buffs": {"113": {"id": 113}, "114": {"id": 114}}}) == "maestro"
    assert detect_boss({"buffs": {"63": {"id": 63}, "64": {"id": 64}}}) == "osh"
    assert detect_boss({"buffs": {"30": {"id": 30}}}) is None


def test_parse_end_detail_sums_damage_and_reads_replay():
    damage, win, stars, replay, after_invalid = parse_end_detail(
        _end_detail(12345, "r9")
    )
    assert (damage, win, stars, replay, after_invalid) == (
        12345,
        False,
        0,
        "r9",
        True,
    )


def test_parse_end_detail_tolerates_string_damage_and_int_replay():
    detail = {
        "response": {
            "result": {"win": True, "stars": 3, "damage": {"1": "123", "2": 0}},
            "replay": 456,
        }
    }
    # result.afterInvalid missing -> False (damage may be unreliable)
    assert parse_end_detail(detail) == (123, True, 3, "456", False)


def test_parse_end_detail_falls_back_to_response_damage():
    detail = {
        "response": {
            "result": {"win": True, "stars": 3, "afterInvalid": True},
            "damage": {"1": 100, "2": "25"},
        }
    }
    assert parse_end_detail(detail) == (125, True, 3, None, True)


# --- import-log -----------------------------------------------------------


def test_parse_logged_teams_extracts_heroes_pet_favor_in_attack_order():
    log = {
        "111": {
            "second": _battle_entry(200, [6, 7, 8, 9, 10], None, {6: 6001}, 2001, 20),
            "first": _battle_entry(
                100, [1, 2, 3, 4, 5], 6002, {1: 6001, 2: 6002}, 1001, 10
            ),
        }
    }
    teams = parse_logged_teams(log, "111")
    assert [team.slot for team in teams] == [1, 2]
    assert teams[0].heroes == (1, 2, 3, 4, 5)
    assert teams[0].pet == 6002
    assert teams[0].favor == {1: 6001, 2: 6002}
    assert teams[0].damage == 10
    assert teams[1].pet is None
    assert teams[1].favor == {6: 6001}


def test_parse_logged_teams_skips_incomplete_and_errors_when_none_remain():
    log = {"111": {"bad": _battle_entry(100, [1, 2, 3], None, {}, 1, 0)}}
    with pytest.raises(AsgardRaidError, match="No complete"):
        parse_logged_teams(log, "111")


def test_parse_logged_teams_rejects_more_than_five_battles():
    log = {
        "111": {
            str(index): _battle_entry(index, [1, 2, 3, 4, 5], None, {}, index, 0)
            for index in range(1, 7)
        }
    }
    with pytest.raises(AsgardRaidError, match="cannot map more than 5"):
        parse_logged_teams(log, "111")
    with pytest.raises(AsgardRaidError, match="--latest"):
        parse_logged_teams(log, "111")


def test_parse_logged_teams_latest_takes_most_recent_five_in_order():
    log = {
        "111": {
            str(index): _battle_entry(
                index,
                [index, index + 10, index + 20, index + 30, index + 40],
                None,
                {},
                index,
                0,
            )
            for index in range(1, 7)
        }
    }
    teams = parse_logged_teams(log, "111", latest=True)
    assert [team.slot for team in teams] == [1, 2, 3, 4, 5]
    # battles 2..6 (chronological), oldest dropped
    assert teams[0].heroes == (2, 12, 22, 32, 42)
    assert teams[-1].heroes == (6, 16, 26, 36, 46)


def test_parse_logged_teams_skips_wrong_size_and_duplicate_heroes():
    # duplicate hero IDs under distinct attacker keys (dict keys must differ)
    dup = {
        "id": "200",
        "startTime": 200,
        "attackers": {
            key: {"id": hero, "type": "hero"}
            for key, hero in zip("abcde", [1, 2, 3, 4, 4])
        },
        "result": {"damage": {}},
    }
    log = {
        "111": {
            "six": _battle_entry(100, [1, 2, 3, 4, 5, 6], None, {}, 100, 0),
            "dup": dup,
            "ok": _battle_entry(300, [7, 8, 9, 10, 11], None, {}, 300, 0),
        }
    }
    teams = parse_logged_teams(log, "111")
    assert [team.heroes for team in teams] == [(7, 8, 9, 10, 11)]


def test_parse_logged_teams_uses_pet_id_when_favor_pet_id_missing():
    entry = _battle_entry(100, [1, 2, 3, 4, 5], None, {1: 6001}, 100, 0)
    entry["attackers"]["2"]["petId"] = 6002
    log = {"111": {"b1": entry}}
    teams = parse_logged_teams(log, "111")
    assert teams[0].favor == {1: 6001, 2: 6002}


def test_parse_logged_teams_missing_user_raises():
    with pytest.raises(AsgardRaidError, match="No boss battle logs"):
        parse_logged_teams({}, "111")


def test_resolve_player_id_rejects_invalid_override(mock_client):
    client, _ = mock_client
    with pytest.raises(AsgardRaidError):
        resolve_player_id(client, "abc")
    with pytest.raises(AsgardRaidError):
        resolve_player_id(client, "0")


def test_import_teams_from_log_writes_missing_slots(mock_client):
    client, mock_call = mock_client
    _register_alice()
    log = {
        "11111111": {
            "b1": _battle_entry(100, [1, 2, 3, 4, 5], 6002, {1: 6001}, 1001, 10),
            "b2": _battle_entry(200, [6, 7, 8, 9, 10], None, {6: 6002}, 2001, 20),
        }
    }
    mock_call.side_effect = [
        _ok({"response": {"id": "11111111"}}),
        _ok({"response": log}),
    ]

    result = import_teams_from_log(client, account_alias="Alice", boss="maestro")

    assert result.imported_slots == [1, 2]
    teams = list_asgard_raid_teams("Alice", "maestro")
    assert [team.slot for team in teams] == [1, 2]
    assert teams[0].heroes == (1, 2, 3, 4, 5)
    assert teams[0].pet == 6002
    assert teams[0].favor == {1: 6001}
    assert teams[0].enabled is True
    assert teams[0].memo is None
    assert teams[1].pet is None


def test_import_teams_from_log_skips_existing_by_default(mock_client):
    client, mock_call = mock_client
    _register_alice()
    existing = _team(slot=1, heroes=(99, 98, 97, 96, 95), memo="keep")
    set_asgard_raid_team("Alice", existing)
    log = {
        "11111111": {
            "b1": _battle_entry(100, [1, 2, 3, 4, 5], 6002, {}, 1001, 10),
            "b2": _battle_entry(200, [6, 7, 8, 9, 10], None, {}, 2001, 20),
        }
    }
    mock_call.side_effect = [
        _ok({"response": {"id": "11111111"}}),
        _ok({"response": log}),
    ]

    result = import_teams_from_log(client, account_alias="Alice", boss="maestro")

    assert result.skipped_slots == [1]
    assert result.imported_slots == [2]
    teams = {team.slot: team for team in list_asgard_raid_teams("Alice", "maestro")}
    assert teams[1] == existing
    assert teams[2].heroes == (6, 7, 8, 9, 10)


def test_import_teams_from_log_overwrite_preserves_enabled_and_memo(mock_client):
    client, mock_call = mock_client
    _register_alice()
    set_asgard_raid_team(
        "Alice",
        _team(slot=1, heroes=(99, 98, 97, 96, 95), enabled=False, memo="keep"),
    )
    log = {
        "11111111": {
            "b1": _battle_entry(100, [1, 2, 3, 4, 5], 6002, {1: 6001}, 1001, 10)
        }
    }
    mock_call.side_effect = [
        _ok({"response": {"id": "11111111"}}),
        _ok({"response": log}),
    ]

    result = import_teams_from_log(
        client, account_alias="Alice", boss="maestro", overwrite=True
    )

    assert result.imported_slots == [1]
    team = list_asgard_raid_teams("Alice", "maestro")[0]
    assert team.heroes == (1, 2, 3, 4, 5)
    assert team.enabled is False
    assert team.memo == "keep"


def test_import_teams_from_log_latest_imports_last_five(mock_client):
    client, mock_call = mock_client
    _register_alice()
    log = {
        "11111111": {
            str(index): _battle_entry(
                index,
                [index, index + 10, index + 20, index + 30, index + 40],
                None,
                {},
                index,
                0,
            )
            for index in range(1, 7)
        }
    }
    mock_call.side_effect = [
        _ok({"response": {"id": "11111111"}}),
        _ok({"response": log}),
    ]

    result = import_teams_from_log(
        client, account_alias="Alice", boss="maestro", latest=True
    )

    assert result.imported_slots == [1, 2, 3, 4, 5]
    teams = list_asgard_raid_teams("Alice", "maestro")
    assert [team.slot for team in teams] == [1, 2, 3, 4, 5]
    assert teams[0].heroes == (2, 12, 22, 32, 42)
    assert teams[4].heroes == (6, 16, 26, 36, 46)


def test_import_teams_from_log_dry_run_writes_nothing(mock_client):
    client, mock_call = mock_client
    _register_alice()
    log = {
        "11111111": {
            "b1": _battle_entry(100, [1, 2, 3, 4, 5], 6002, {}, 1001, 10)
        }
    }
    mock_call.side_effect = [
        _ok({"response": {"id": "11111111"}}),
        _ok({"response": log}),
    ]

    result = import_teams_from_log(
        client, account_alias="Alice", boss="maestro", dry_run=True
    )

    assert result.teams[0].slot == 1
    assert result.imported_slots == []
    assert list_asgard_raid_teams("Alice", "maestro") == []


def test_import_teams_from_log_user_id_override(mock_client):
    client, mock_call = mock_client
    _register_alice()
    log = {
        "99999999": {
            "b1": _battle_entry(100, [1, 2, 3, 4, 5], 6002, {}, 1001, 10)
        }
    }
    mock_call.side_effect = [_ok({"response": log})]

    result = import_teams_from_log(
        client, account_alias="Alice", boss="maestro", user_id="99999999"
    )

    assert result.imported_slots == [1]


def test_import_teams_from_log_uses_user_get_info(mock_client):
    client, mock_call = mock_client
    _register_alice()
    log = {
        "11111111": {
            "b1": _battle_entry(100, [1, 2, 3, 4, 5], 6002, {}, 1001, 10)
        }
    }
    mock_call.side_effect = [
        _ok({"response": {"id": "11111111"}}),
        _ok({"response": log}),
    ]

    result = import_teams_from_log(client, account_alias="Alice", boss="maestro")

    assert result.imported_slots == [1]
    assert mock_call.call_count == 2


def test_import_teams_from_log_no_logs_raises(mock_client):
    client, mock_call = mock_client
    _register_alice()
    mock_call.side_effect = [
        _ok({"response": {"id": "11111111"}}),
        _ok({"response": {}}),
    ]

    with pytest.raises(AsgardRaidError, match="No boss battle logs"):
        import_teams_from_log(client, account_alias="Alice", boss="maestro")


def test_parse_end_detail_tolerates_empty_detail():
    assert parse_end_detail(None) == (0, False, 0, None, False)


# --- boss victory / damage rewards ---------------------------------------


def test_detect_pending_rewards_filters_claimed_and_unreached():
    response = {
        "stats": {"bossKilled": {"65": 1, "75": "2", "85": 0, "95": None}},
        "userStats": {
            "damage": "200000",
            "bossReward": {"65": [{"consumable": {"159": 1}}]},
            "damageReward": {"15000": {"consumable": {"159": 1}}, "75000": {}},
        },
    }

    assert detect_pending_rewards(response) == AsgardPendingRewards(
        boss_levels=(75,),
        damage_thresholds=(40000, 120000, 180000),
    )


def test_detect_pending_rewards_empty_without_bosses_or_damage():
    assert detect_pending_rewards({}) == AsgardPendingRewards()
    assert detect_pending_rewards(
        {"stats": {"bossKilled": {}}, "userStats": {"damage": "0"}}
    ) == AsgardPendingRewards()


def test_detect_pending_rewards_uses_inclusive_damage_threshold():
    response = {
        "userStats": {
            "damage": str(DAMAGE_REWARD_THRESHOLDS[2]),
            "damageReward": {},
        }
    }

    assert detect_pending_rewards(response).damage_thresholds == (
        DAMAGE_REWARD_THRESHOLDS[0],
        DAMAGE_REWARD_THRESHOLDS[1],
        DAMAGE_REWARD_THRESHOLDS[2],
    )


def test_claim_pending_rewards_claims_each_tier_without_retry(mock_client):
    client, mock_call = mock_client
    mock_call.side_effect = [_reward_ok(), _reward_ok(), _reward_ok()]

    results = claim_pending_rewards(
        client, AsgardPendingRewards(boss_levels=(65, 75), damage_thresholds=(15000,))
    )

    assert [result.label for result in results] == [
        "bossReward:65",
        "bossReward:75",
        "damageReward:15000",
    ]
    assert all(result.status == ResponseStatus.SUCCESS for result in results)
    calls = [call.args[0]["calls"][0] for call in mock_call.call_args_list]
    assert [call["name"] for call in calls] == [
        "clanRaid_farmBossReward",
        "clanRaid_farmBossReward",
        "clanRaid_farmBossDamageReward",
    ]
    assert calls[0]["args"] == {"level": 65}
    assert calls[1]["args"] == {"level": 75}
    assert calls[2]["args"] == {"damage": 15000}
    assert all(call.kwargs == {"max_retries": 0} for call in mock_call.call_args_list)


def test_claim_pending_rewards_skips_non_auth_errors(mock_client):
    client, mock_call = mock_client
    mock_call.side_effect = [
        _err("AlreadyReceived"),
        RuntimeError("bridge down"),
        _reward_ok(),
    ]

    results = claim_pending_rewards(
        client,
        AsgardPendingRewards(boss_levels=(65,), damage_thresholds=(15000, 40000)),
    )

    assert [result.status for result in results] == [
        ResponseStatus.SKIPPED,
        ResponseStatus.SKIPPED,
        ResponseStatus.SUCCESS,
    ]
    assert results[0].error == "AlreadyReceived"
    assert "bridge down" in (results[1].error or "")


def test_claim_pending_rewards_auth_error_propagates(mock_client):
    client, mock_call = mock_client
    mock_call.side_effect = [HWAuthError("session expired")]

    with pytest.raises(HWAuthError):
        claim_pending_rewards(client, AsgardPendingRewards(boss_levels=(65,)))


def test_detect_pending_rewards_accepts_empty_lists_as_unclaimed():
    response = {
        "stats": {"bossKilled": {"65": 1}},
        "userStats": {
            "damage": "15000",
            "bossReward": [],
            "damageReward": [],
        },
    }

    assert detect_pending_rewards(response) == AsgardPendingRewards(
        boss_levels=(65,), damage_thresholds=(15_000,)
    )


def test_detect_pending_rewards_warns_on_malformed_shapes(caplog):
    response = {
        "stats": {"bossKilled": ["65"]},
        "userStats": {
            "damage": "not-a-number",
            "bossReward": ["unexpected"],
            "damageReward": ["unexpected"],
        },
    }

    with caplog.at_level(logging.WARNING):
        pending = detect_pending_rewards(response)

    assert pending == AsgardPendingRewards()
    assert "stats.bossKilled is not a map" in caplog.text
    assert "userStats.bossReward is not a map" in caplog.text
    assert "userStats.damageReward is not a map" in caplog.text
    assert "userStats.damage is not numeric" in caplog.text


def test_detect_pending_rewards_warns_on_nested_boss_count(caplog):
    response = {
        "stats": {"bossKilled": {"65": {"count": 1}}},
        "userStats": {"damage": "0", "bossReward": {}, "damageReward": {}},
    }

    with caplog.at_level(logging.WARNING):
        pending = detect_pending_rewards(response)

    assert pending.boss_levels == ()
    assert "stats.bossKilled['65'] is not numeric" in caplog.text


def test_detect_pending_rewards_rejects_bool_values(caplog):
    response = {
        "stats": {"bossKilled": {"65": True}},
        "userStats": {"damage": True, "bossReward": {}, "damageReward": {}},
    }

    with caplog.at_level(logging.WARNING):
        pending = detect_pending_rewards(response)

    assert pending == AsgardPendingRewards()
    assert "stats.bossKilled['65'] is not numeric" in caplog.text
    assert "userStats.damage is not numeric" in caplog.text


def test_detect_pending_rewards_warns_on_non_map_sections(caplog):
    with caplog.at_level(logging.WARNING):
        pending = detect_pending_rewards({"stats": ["65"], "userStats": []})

    assert pending == AsgardPendingRewards()
    assert "clanRaid_getInfo stats is not a map" in caplog.text
    assert "clanRaid_getInfo userStats is not a map" in caplog.text


def test_detect_pending_rewards_warns_when_claimed_maps_are_missing(caplog):
    with caplog.at_level(logging.WARNING):
        boss_pending = detect_pending_rewards(
            {"stats": {"bossKilled": {"65": 1}}, "userStats": {"damage": "0"}}
        )
        damage_pending = detect_pending_rewards(
            {"userStats": {"damageReward": {}}}
        )
        reward_only = detect_pending_rewards(
            {"userStats": {"damage": "0", "bossReward": {}, "damageReward": {}}}
        )

    assert boss_pending == AsgardPendingRewards()
    assert damage_pending == AsgardPendingRewards()
    assert reward_only == AsgardPendingRewards()
    assert "userStats.bossReward is missing" in caplog.text
    assert "userStats.damageReward is missing" in caplog.text
    assert "stats.bossKilled is missing" in caplog.text


def test_detect_pending_rewards_warns_on_non_numeric_keys(caplog):
    response = {
        "stats": {"bossKilled": {"boss": 1}},
        "userStats": {
            "damage": "0",
            "bossReward": {"boss": {}},
            "damageReward": {"boss": {}},
        },
    }

    with caplog.at_level(logging.WARNING):
        pending = detect_pending_rewards(response)

    assert pending == AsgardPendingRewards()
    assert "stats.bossKilled has non-numeric level 'boss'" in caplog.text
    assert "userStats.bossReward has non-numeric key 'boss'" in caplog.text
    assert "userStats.damageReward has non-numeric key 'boss'" in caplog.text


def test_run_claims_pre_run_rewards_when_refresh_fails(mock_client, capsys):
    client, mock_call = mock_client
    _register_alice()
    set_asgard_raid_team("Alice", _team(slot=1))
    initial = _info(
        attempts=5,
        damage=15_000,
        boss_killed={"65": 1},
        boss_reward={},
        damage_reward={},
    )
    mock_call.side_effect = [
        _ok(initial),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _reward_ok(),
        _reward_ok(),
        RuntimeError("refresh down"),
        _reward_ok(),
        _reward_ok(),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.claim_targets == AsgardPendingRewards(
        boss_levels=(65,), damage_thresholds=(15_000,)
    )
    assert [reward.kind for reward in result.rewards] == [
        REWARD_KIND_STANDING,
        REWARD_KIND_STANDING,
        REWARD_KIND_BOSS,
        REWARD_KIND_DAMAGE,
    ]
    assert all(
        reward.status == ResponseStatus.SUCCESS for reward in result.rewards
    )
    out = capsys.readouterr().out
    assert "Could not refresh raid info" in out


def test_run_keeps_pre_run_targets_when_refresh_is_partial(mock_client):
    client, mock_call = mock_client
    _register_alice()
    set_asgard_raid_team("Alice", _team(slot=1))
    initial = _info(
        attempts=5,
        damage=15_000,
        boss_killed={"65": 1},
        boss_reward={},
        damage_reward={},
    )
    # bossKilled is present but the claimed maps are missing: the refresh is
    # not authoritative and must not erase the pre-run targets.
    partial = _info(attempts=4, damage=15_000, boss_killed={"75": 1})
    mock_call.side_effect = [
        _ok(initial),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _reward_ok(),
        _reward_ok(),
        _ok(partial),
        _reward_ok(),
        _reward_ok(),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.claim_targets == AsgardPendingRewards(
        boss_levels=(65,), damage_thresholds=(15_000,)
    )
    assert [reward.label for reward in result.rewards[2:]] == [
        "bossReward:65",
        "damageReward:15000",
    ]


def test_run_claims_pending_boss_rewards_after_refresh(mock_client, capsys):
    client, mock_call = mock_client
    _register_alice()
    set_asgard_raid_team("Alice", _team(slot=1))
    refresh = _info(
        attempts=4,
        damage=200_000,
        boss_killed={"65": 1, "75": 1},
        boss_reward={},
        damage_reward={"15000": {"consumable": {"159": 1}}},
    )
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _reward_ok(),
        _reward_ok(),
        _ok(refresh),
        _reward_ok(),
        _reward_ok(),
        _reward_ok(),
        _reward_ok(),
        _reward_ok(),
        _reward_ok(),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.claim_targets == AsgardPendingRewards(
        boss_levels=(65, 75),
        damage_thresholds=(40_000, 75_000, 120_000, 180_000),
    )
    assert [reward.label for reward in result.rewards] == [
        REWARD_STANDING_CLAN,
        REWARD_STANDING_USER,
        "bossReward:65",
        "bossReward:75",
        "damageReward:40000",
        "damageReward:75000",
        "damageReward:120000",
        "damageReward:180000",
    ]
    assert all(
        reward.status == ResponseStatus.SUCCESS for reward in result.rewards
    )
    calls = [call.args[0]["calls"][0] for call in mock_call.call_args_list]
    assert [call["name"] for call in calls[5:]] == [
        "clanRaid_getInfo",
        "clanRaid_farmBossReward",
        "clanRaid_farmBossReward",
        "clanRaid_farmBossDamageReward",
        "clanRaid_farmBossDamageReward",
        "clanRaid_farmBossDamageReward",
        "clanRaid_farmBossDamageReward",
    ]
    out = capsys.readouterr().out
    assert "boss victory rewards: 2 claimed" in out
    assert "boss damage rewards: 4 claimed" in out


def test_run_dry_run_shows_unclaimed_boss_rewards_without_claiming(
    mock_client, capsys
):
    client, mock_call = mock_client
    _register_alice()
    set_asgard_raid_team("Alice", _team(slot=1))
    mock_call.side_effect = [
        _ok(
            _info(
                attempts=5,
                damage=200_000,
                boss_killed={"65": 1},
                boss_reward={},
                damage_reward={"15000": {}},
            )
        )
    ]

    result = run_asgard_raid(client, account_alias="Alice", dry_run=True)

    assert mock_call.call_count == 1
    assert result.rewards == []
    assert result.claim_targets == AsgardPendingRewards(
        boss_levels=(65,),
        damage_thresholds=(40_000, 75_000, 120_000, 180_000),
    )
    out = capsys.readouterr().out
    assert "unclaimed boss rewards (level): 65" in out
    assert "unclaimed damage rewards (damage): 40000, 75000, 120000, 180000" in out
    assert "Dry-run: these rewards are not claimed." in out


def test_run_unknown_week_still_claims_pending_boss_rewards(mock_client):
    client, mock_call = mock_client
    _register_alice()
    unknown = {
        "response": {
            "shop": {},
            "buffs": {},
            "userStats": {},
        }
    }
    refresher = {
        "response": {
            "shop": {},
            "buffs": {},
            "stats": {"bossKilled": {"65": 1}},
            "userStats": {"damage": "0", "bossReward": {}},
        }
    }
    mock_call.side_effect = [
        _ok(unknown),
        _reward_ok(),
        _reward_ok(),
        _ok(refresher),
        _reward_ok(),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    assert [reward.label for reward in result.rewards] == [
        REWARD_STANDING_CLAN,
        REWARD_STANDING_USER,
        "bossReward:65",
    ]
    assert result.claim_targets.boss_levels == (65,)
    assert mock_call.call_count == 5


# --- run flow -------------------------------------------------------------


def test_run_starts_and_auto_ends_each_enabled_team(mock_client):
    client, mock_call = mock_client
    _register_alice()
    set_asgard_raid_team("Alice", _team(slot=1))
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    mock_call.side_effect = [
        _ok(_info(attempts=5, damage=0)),
        _ok(_start_detail()),
        _ok(_end_detail(10, "r1")),
        _ok(_start_detail()),
        _ok(_end_detail(20, "r2")),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=3, damage=30)),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.failed_count == 0
    assert [t.status for t in result.teams] == [ResponseStatus.SUCCESS] * 2
    assert [r.status for r in result.rewards] == [ResponseStatus.SUCCESS] * 2
    assert result.total_damage == 30
    assert result.attempts_before == 5
    assert result.attempts_after == 3
    assert result.damage_after == 30

    calls = [call.args[0]["calls"][0] for call in mock_call.call_args_list]
    assert [c["name"] for c in calls] == [
        "clanRaid_getInfo",
        "clanRaid_startBossBattle",
        "clanRaid_endBossBattle",
        "clanRaid_startBossBattle",
        "clanRaid_endBossBattle",
        "clanRaid_farmRatingReward",
        "clanRaid_farmRatingReward",
        "clanRaid_getInfo",
    ]
    assert calls[2]["args"] == {"result": {"win": False, "stars": 0}, "progress": []}
    start_one = calls[1]["args"]
    assert start_one["heroes"] == [50, 60, 58, 51, 72]
    assert start_one["pet"] == 6005
    assert start_one["favor"] == {"50": 6005}
    assert calls[5]["args"] == {"type": "standingClan"}
    assert calls[6]["args"] == {"type": "standingUser"}
    # start/end/reward are non-idempotent: never retried.
    assert mock_call.call_args_list[1].kwargs == {"max_retries": 0}
    assert mock_call.call_args_list[2].kwargs == {"max_retries": 0}
    assert mock_call.call_args_list[5].kwargs == {"max_retries": 0}


def test_run_warns_when_end_was_not_auto_simulated(mock_client, capsys):
    client, mock_call = mock_client
    _register_alice()
    set_asgard_raid_team("Alice", _team(slot=1))
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(10, "r1", after_invalid=False)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=4, damage=10)),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    out = capsys.readouterr().out
    assert "not auto-simulated" in out
    assert "auto=False" in out
    assert result.teams[0].status == ResponseStatus.SUCCESS
    assert result.teams[0].after_invalid is False
    # warning only: the attempt was spent, the team is still recorded
    assert result.failed_count == 0
    assert result.error is None


def test_run_skips_disabled_team(mock_client):
    client, mock_call = mock_client
    _register_alice()
    set_asgard_raid_team("Alice", _team(slot=1, enabled=False))
    set_asgard_raid_team("Alice", _team(slot=2))
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=4, damage=10)),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.teams[0].status == ResponseStatus.SKIPPED
    assert result.teams[0].enabled is False
    assert result.teams[1].status == ResponseStatus.SUCCESS
    starts = [
        call
        for call in mock_call.call_args_list
        if call.args[0]["calls"][0]["name"] == "clanRaid_startBossBattle"
    ]
    assert len(starts) == 1


def test_run_stops_without_attempts(mock_client):
    client, mock_call = mock_client
    _register_alice()
    set_asgard_raid_team("Alice", _team(slot=1))
    mock_call.side_effect = [
        _ok(_info(attempts=0)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=0)),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.failed_count == 0
    assert result.teams[0].status == ResponseStatus.SKIPPED
    assert [r.status for r in result.rewards] == [ResponseStatus.SUCCESS] * 2
    assert mock_call.call_count == 4


def test_run_skips_remaining_when_attempts_run_out_mid_list(mock_client):
    client, mock_call = mock_client
    _register_alice()
    set_asgard_raid_team("Alice", _team(slot=1))
    set_asgard_raid_team("Alice", _team(slot=2))
    mock_call.side_effect = [
        _ok(_info(attempts=1)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=0, damage=10)),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    assert [t.status for t in result.teams] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SKIPPED,
    ]
    assert result.total_damage == 10
    starts = [
        call
        for call in mock_call.call_args_list
        if call.args[0]["calls"][0]["name"] == "clanRaid_startBossBattle"
    ]
    assert len(starts) == 1


def test_run_stops_on_start_failure(mock_client):
    client, mock_call = mock_client
    _register_alice()
    set_asgard_raid_team("Alice", _team(slot=1))
    set_asgard_raid_team("Alice", _team(slot=2))
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _err("NotAvailable"),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=5)),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.failed_count == 1
    assert "start failed" in (result.error or "")
    assert len(result.teams) == 1
    assert result.teams[0].status == ResponseStatus.ERROR


def test_run_stops_on_end_failure(mock_client):
    client, mock_call = mock_client
    _register_alice()
    set_asgard_raid_team("Alice", _team(slot=1))
    set_asgard_raid_team("Alice", _team(slot=2))
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _err("Invalid battle"),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=4)),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.failed_count == 1
    assert "end failed" in (result.error or "")
    assert len(result.teams) == 1
    assert result.teams[0].status == ResponseStatus.ERROR


def test_run_skips_already_claimed_reward(mock_client):
    client, mock_call = mock_client
    _register_alice()
    set_asgard_raid_team("Alice", _team(slot=1))
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _err("NotAvailable"),
        _reward_ok(),
        _ok(_info(attempts=4, damage=10)),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    assert [r.status for r in result.rewards] == [
        ResponseStatus.SKIPPED,
        ResponseStatus.SUCCESS,
    ]
    assert result.rewards[0].error == "NotAvailable"
    assert result.failed_count == 0
    assert result.error is None


def test_run_skips_reward_transport_error(mock_client):
    client, mock_call = mock_client
    _register_alice()
    set_asgard_raid_team("Alice", _team(slot=1))
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        RuntimeError("bridge down"),
        _reward_ok(),
        _ok(_info(attempts=4, damage=10)),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.rewards[0].status == ResponseStatus.SKIPPED
    assert "bridge down" in (result.rewards[0].error or "")
    assert result.error is None


def test_reward_auth_error_propagates(mock_client):
    client, mock_call = mock_client
    _register_alice()
    set_asgard_raid_team("Alice", _team(slot=1))
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        HWAuthError("session expired"),
    ]

    with pytest.raises(HWAuthError):
        run_asgard_raid(client, account_alias="Alice")


def test_run_dry_run_does_not_start(mock_client):
    client, mock_call = mock_client
    _register_alice()
    set_asgard_raid_team("Alice", _team(slot=1))
    mock_call.side_effect = [_ok(_info(attempts=5))]

    result = run_asgard_raid(client, account_alias="Alice", dry_run=True)

    assert result.dry_run is True
    assert result.teams[0].status == ResponseStatus.SKIPPED
    assert result.rewards == []
    assert mock_call.call_count == 1
    assert mock_call.call_args_list[0].args[0]["calls"][0]["name"] == "clanRaid_getInfo"


def test_run_unknown_week_still_claims_rewards(mock_client):
    client, mock_call = mock_client
    _register_alice()
    unknown = {"response": {"shop": {}, "buffs": {}, "userStats": {}}}
    mock_call.side_effect = [
        _ok(unknown),
        _reward_ok(),
        _reward_ok(),
        _ok(unknown),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.boss is None
    assert result.teams == []
    assert [r.status for r in result.rewards] == [ResponseStatus.SUCCESS] * 2
    assert mock_call.call_count == 4


def test_run_unknown_week_dry_run_skips_rewards(mock_client):
    client, mock_call = mock_client
    _register_alice()
    mock_call.side_effect = [_ok({"response": {"shop": {}, "buffs": {}}})]

    result = run_asgard_raid(client, account_alias="Alice", dry_run=True)

    assert result.boss is None
    assert result.rewards == []
    assert mock_call.call_count == 1


def test_run_no_registered_teams(mock_client):
    client, mock_call = mock_client
    _register_alice()
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=5)),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.boss == "maestro"
    assert result.teams == []
    assert [r.status for r in result.rewards] == [ResponseStatus.SUCCESS] * 2
    assert mock_call.call_count == 4


def test_run_explicit_boss_overrides_detected_week(mock_client):
    client, mock_call = mock_client
    _register_alice()
    set_asgard_raid_team("Alice", _team(slot=1, boss="osh"))
    mock_call.side_effect = [
        _ok(_info(maestro=True, attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(maestro=True, attempts=4, damage=10)),
    ]

    result = run_asgard_raid(client, account_alias="Alice", boss="osh")

    assert result.boss == "osh"
    assert result.failed_count == 0
    start = mock_call.call_args_list[1].args[0]["calls"][0]
    assert start["args"]["heroes"] == [50, 60, 58, 51, 72]


def test_run_explicit_boss_when_week_is_unknown(mock_client):
    client, mock_call = mock_client
    _register_alice()
    set_asgard_raid_team("Alice", _team(slot=1, boss="osh"))
    unknown = {"response": {"shop": {}, "buffs": {}, "bossAttempts": 5, "userStats": {}}}
    mock_call.side_effect = [
        _ok(unknown),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _reward_ok(),
        _reward_ok(),
        _ok(unknown),
    ]

    result = run_asgard_raid(client, account_alias="Alice", boss="osh")

    assert result.boss == "osh"
    assert result.teams[0].status == ResponseStatus.SUCCESS


def test_run_refresh_without_attempts_and_stats_falls_back(mock_client):
    client, mock_call = mock_client
    _register_alice()
    set_asgard_raid_team("Alice", _team(slot=1))
    refresh = _info()
    del refresh["response"]["bossAttempts"]
    del refresh["response"]["userStats"]
    mock_call.side_effect = [
        _ok(_info(attempts=5, damage=100, points=920)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _reward_ok(),
        _reward_ok(),
        _ok(refresh),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.attempts_after == 4  # before(5) - executed(1)
    assert result.damage_after == 110  # damage_before(100) + total_damage(10)
    assert result.points_after == 920  # unchanged points_before


# --- multi summary --------------------------------------------------------


def test_summarize_asgard_raid_counts_errors(capsys):
    result = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        teams=[
            AsgardRaidTeamResult(
                slot=1,
                memo=None,
                enabled=True,
                status=ResponseStatus.ERROR,
                error="start failed",
            )
        ],
        error="start failed for slot 1",
    )
    failed = summarize_asgard_raid([("Alice", (result, None))])
    assert failed == 1
    assert "asgard-raid" in capsys.readouterr().out


def test_summarize_asgard_raid_dry_run_is_ok(capsys):
    result = AsgardRaidRunResult(boss="maestro", dry_run=True, teams=[])
    assert summarize_asgard_raid([("Alice", (result, None))], dry_run=True) == 0
    out = capsys.readouterr().out
    assert "dry-run; no teams registered" in out
    assert "planned" in out


def test_summarize_asgard_raid_attempts_without_after_is_not_none(capsys):
    result = AsgardRaidRunResult(
        boss="maestro", dry_run=True, attempts_before=5, teams=[]
    )
    assert summarize_asgard_raid([("Alice", (result, None))], dry_run=True) == 0
    out = capsys.readouterr().out
    assert "5->None" not in out
    assert "5" in out


def test_summarize_asgard_raid_attempts_arrow_when_after_present(capsys):
    result = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        attempts_before=5,
        attempts_after=3,
        teams=[],
    )
    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "5->3" in out


def test_summarize_asgard_raid_shows_score_and_rewards(capsys):
    result = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        teams=[
            AsgardRaidTeamResult(
                slot=1,
                memo=None,
                enabled=True,
                status=ResponseStatus.SUCCESS,
                damage=10,
            )
        ],
        rewards=[
            AsgardRewardResult(REWARD_KIND_STANDING, REWARD_STANDING_CLAN, ResponseStatus.SUCCESS),
            AsgardRewardResult(
                REWARD_KIND_STANDING,
                REWARD_STANDING_USER,
                ResponseStatus.SKIPPED,
                "NotAvailable",
            ),
        ],
        damage_after=1234,
    )
    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "clan✓" in out
    assert "user⏭" in out
    assert "1.2K" in out


def test_summarize_asgard_raid_dry_run_shows_pending_reward_counts(capsys):
    result = AsgardRaidRunResult(
        boss="maestro",
        dry_run=True,
        teams=[],
        claim_targets=AsgardPendingRewards(
            boss_levels=(65, 75), damage_thresholds=(15_000, 40_000)
        ),
    )

    assert summarize_asgard_raid([("Alice", (result, None))], dry_run=True) == 0
    out = capsys.readouterr().out
    assert "boss2?" in out
    assert "dmg2?" in out
    assert "boss2✓" not in out
    assert "dmg2✓" not in out


def test_summarize_asgard_raid_omits_zero_claimed_marker(capsys):
    result = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        teams=[],
        rewards=[
            AsgardRewardResult(
                REWARD_KIND_BOSS, 65, ResponseStatus.SKIPPED, "NotAvailable"
            ),
            AsgardRewardResult(
                REWARD_KIND_BOSS, 75, ResponseStatus.SKIPPED, "NotAvailable"
            ),
            AsgardRewardResult(
                REWARD_KIND_DAMAGE, 15000, ResponseStatus.SKIPPED, "NotAvailable"
            ),
        ],
    )

    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "boss2⏭" in out
    assert "dmg1⏭" in out
    assert "boss0✓" not in out
    assert "dmg0✓" not in out


def test_summarize_asgard_raid_aggregates_boss_and_damage_rewards(capsys):
    result = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        teams=[],
        rewards=[
            AsgardRewardResult(
                REWARD_KIND_STANDING, REWARD_STANDING_CLAN, ResponseStatus.SUCCESS
            ),
            AsgardRewardResult(
                REWARD_KIND_STANDING, REWARD_STANDING_USER, ResponseStatus.SUCCESS
            ),
            AsgardRewardResult(REWARD_KIND_BOSS, 65, ResponseStatus.SUCCESS),
            AsgardRewardResult(REWARD_KIND_BOSS, 75, ResponseStatus.SUCCESS),
            AsgardRewardResult(REWARD_KIND_DAMAGE, 15000, ResponseStatus.SUCCESS),
            AsgardRewardResult(
                REWARD_KIND_DAMAGE, 40000, ResponseStatus.SKIPPED, "NotAvailable"
            ),
        ],
    )

    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "clan✓" in out
    assert "user✓" in out
    assert "boss2✓" in out
    assert "dmg1✓1⏭" in out
    assert out.count("user✓") == 1
    assert "user⏭" not in out


def test_summarize_asgard_raid_notes_non_auto_end(capsys):
    result = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        attempts_before=5,
        attempts_after=4,
        teams=[
            AsgardRaidTeamResult(
                slot=1,
                memo=None,
                enabled=True,
                status=ResponseStatus.SUCCESS,
                damage=10,
                after_invalid=False,
            )
        ],
    )
    # warning only, not a failure
    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "end not auto-simulated" in out


def test_summarize_asgard_raid_reports_no_attempts_left(capsys):
    result = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        attempts_before=0,
        attempts_after=0,
        teams=[
            AsgardRaidTeamResult(
                slot=1,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
            )
        ],
    )
    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "no attempts left" in out


# --- CLI wiring -----------------------------------------------------------


def _invoke_main(argv: list[str], monkeypatch, *, expect_exit: bool = False):
    from hw_genie.main import main

    previous = logging.getLogger().level
    monkeypatch.setattr(sys, "argv", argv)
    try:
        if not expect_exit:
            main()
            return None
        with pytest.raises(SystemExit) as exc:
            main()
        return exc
    finally:
        logging.getLogger().setLevel(previous)


def test_cli_asgard_team_list_error_exits_1(monkeypatch, capsys):
    """AsgardRaidError は main() の共通ハンドラで終了コード1・stderr になる。"""
    _register_alice()

    def _boom(*args, **kwargs):
        raise AsgardRaidError("boom-asgard")

    monkeypatch.setattr("hw_genie.commands.asgard_raid.list_asgard_raid_teams", _boom)
    result = _invoke_main(
        ["hw-genie", "asgard-raid", "team", "list", "-a", "Alice"],
        monkeypatch,
        expect_exit=True,
    )
    assert result.value.code == 1
    err = capsys.readouterr().err
    assert "❌ boom-asgard" in err
    assert "Unexpected Error" not in err


def test_cmd_asgard_raid_team_import_log_propagates_read_error(monkeypatch):
    """AsgardRaidReadError（サブクラス）もハンドラで握り潰されず伝播する。"""
    import hw_genie.main as cli
    from hw_genie.commands.asgard_raid import AsgardRaidReadError

    _register_alice()

    def _boom(*args, **kwargs):
        raise AsgardRaidReadError("boom-read")

    monkeypatch.setattr("hw_genie.commands.asgard_raid.import_teams_from_log", _boom)
    monkeypatch.setattr(cli, "resolve_account", lambda account: "Alice")
    args = SimpleNamespace(
        account="Alice", boss="osh", user_id="123",
        overwrite=False, dry_run=True, latest=False,
    )
    with pytest.raises(AsgardRaidReadError, match="boom-read"):
        cli.cmd_asgard_raid_team_import_log(args)


def test_cli_asgard_raid_read_error_exits_1(monkeypatch, capsys):
    """AsgardRaidReadError（サブクラス）も main() で終了コード1・stderr になる。"""
    from hw_genie.commands.asgard_raid import AsgardRaidReadError

    _register_alice()

    def _boom(*args, **kwargs):
        raise AsgardRaidReadError("boom-read")

    monkeypatch.setattr("hw_genie.commands.asgard_raid.import_teams_from_log", _boom)
    result = _invoke_main(
        ["hw-genie", "asgard-raid", "team", "import-log", "--boss", "osh", "-a", "Alice"],
        monkeypatch,
        expect_exit=True,
    )
    assert result.value.code == 1
    err = capsys.readouterr().err
    assert "❌ boom-read" in err
    assert "Unexpected Error" not in err


def test_cmd_asgard_raid_run_failed_count_raises_cli_error(monkeypatch):
    """failed_count > 0 の結果は HWCliError を送出する。"""
    import hw_genie.main as cli
    from hw_genie.core.client import HWCliError

    _register_alice()
    fake = SimpleNamespace(error=None, failed_count=1)
    monkeypatch.setattr(
        "hw_genie.commands.asgard_raid.run_asgard_raid", lambda *a, **k: fake
    )
    args = SimpleNamespace(account="Alice", boss="osh", dry_run=False)
    with pytest.raises(HWCliError, match=r"1 raid team\(s\) failed"):
        cli.cmd_asgard_raid_run(args)


def test_cli_team_set_list_and_remove(monkeypatch, capsys):
    _register_alice()
    _invoke_main(
        [
            "hw-genie",
            "asgard-raid",
            "team",
            "set",
            "1",
            "--boss",
            "maestro",
            "-a",
            "Alice",
            "--heroes",
            "50",
            "60",
            "58",
            "51",
            "72",
            "--pet",
            "6005",
            "--favor",
            "50=6005",
            "--memo",
            "template",
        ],
        monkeypatch,
    )
    teams = list_asgard_raid_teams("Alice", "maestro")
    assert teams == [_team(slot=1, memo="template")]

    _invoke_main(
        ["hw-genie", "asgard-raid", "team", "list", "-a", "Alice"],
        monkeypatch,
    )
    out = capsys.readouterr().out
    assert "maestro slot 1 [enabled]" in out
    assert "memo=template" in out

    _invoke_main(
        [
            "hw-genie",
            "asgard-raid",
            "team",
            "remove",
            "1",
            "--boss",
            "maestro",
            "-a",
            "Alice",
        ],
        monkeypatch,
    )
    assert list_asgard_raid_teams("Alice", "maestro") == []


def test_cli_team_set_rejects_wrong_hero_count(monkeypatch, capsys):
    _register_alice()
    result = _invoke_main(
        [
            "hw-genie",
            "asgard-raid",
            "team",
            "set",
            "1",
            "--boss",
            "maestro",
            "-a",
            "Alice",
            "--heroes",
            "1",
            "2",
            "3",
            "4",
        ],
        monkeypatch,
        expect_exit=True,
    )
    assert result.value.code == 2
    assert "--heroes" in capsys.readouterr().err


def _patch_run_cli(monkeypatch, fake_run, session_calls=None):
    class FakeClient:
        def __init__(self, headers):
            self.headers = headers

        def sleep(self):
            pass

    def _session(args, account=None):
        if session_calls is not None:
            session_calls.append(account)
        return {"x-auth-token": "test"}

    monkeypatch.setattr("hw_genie.main.HWClient", FakeClient)
    monkeypatch.setattr("hw_genie.main._ensure_session", _session)
    monkeypatch.setattr("hw_genie.commands.asgard_raid.run_asgard_raid", fake_run)


def test_cli_run_passes_boss_and_dry_run(monkeypatch):
    _register_alice()
    captured = {}
    session_calls = []

    def fake_run(client, **kwargs):
        captured.update(kwargs)
        return AsgardRaidRunResult(
            boss=kwargs.get("boss"), dry_run=kwargs.get("dry_run", False)
        )

    _patch_run_cli(monkeypatch, fake_run, session_calls=session_calls)
    _invoke_main(
        [
            "hw-genie",
            "asgard-raid",
            "run",
            "-a",
            "Alice",
            "--boss",
            "maestro",
            "--dry-run",
        ],
        monkeypatch,
    )

    assert session_calls == ["Alice"]
    assert captured["account_alias"] == "Alice"
    assert captured["boss"] == "maestro"
    assert captured["dry_run"] is True


def test_cli_run_exits_1_on_run_error(monkeypatch):
    _register_alice()

    def fake_run(client, **kwargs):
        return AsgardRaidRunResult(
            boss="maestro", dry_run=False, error="start failed for slot 1"
        )

    _patch_run_cli(monkeypatch, fake_run)
    result = _invoke_main(
        ["hw-genie", "asgard-raid", "run", "-a", "Alice"],
        monkeypatch,
        expect_exit=True,
    )

    assert result.value.code == 1


def test_cli_multi_asgard_raid_requires_yes(monkeypatch, capsys):
    result = _invoke_main(
        ["hw-genie", "multi", "asgard-raid", "Alice"],
        monkeypatch,
        expect_exit=True,
    )
    assert result.value.code == 2
    assert "Add --yes" in capsys.readouterr().err

def test_run_shows_library_names_in_start_line(mock_client, capsys):
    from hw_genie.core.library import save_library

    save_library(
        {
            "hero": {
                "50": "Hero Fifty",
                "60": "Hero Sixty",
                "58": "Hero FiftyEight",
                "51": "Hero FiftyOne",
                "72": "Hero SeventyTwo",
                "6005": "Pet Five",
            }
        },
        locale="en",
        source={},
    )
    client, mock_call = mock_client
    _register_alice()
    set_asgard_raid_team("Alice", _team(slot=1))
    mock_call.side_effect = [
        _ok(_info(attempts=5, damage=0)),
        _ok(_start_detail()),
        _ok(_end_detail(10, "r1")),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=4, damage=10)),
    ]

    run_asgard_raid(client, account_alias="Alice")

    out = capsys.readouterr().out
    assert (
        "slot 1: starting boss battle "
        "(heroes=[50 (Hero Fifty), 60 (Hero Sixty), 58 (Hero FiftyEight), "
        "51 (Hero FiftyOne), 72 (Hero SeventyTwo)] pet=6005 (Pet Five) "
        "favor=50 (Hero Fifty)=6005 (Pet Five))"
    ) in out
