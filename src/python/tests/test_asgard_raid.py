import logging
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from hw_genie.commands.asgard_raid import (
    ALL_ENABLED_TEAMS_SKIPPED_ERROR,
    DAMAGE_REWARD_THRESHOLDS,
    REWARD_KIND_BOSS,
    REWARD_KIND_DAMAGE,
    REWARD_KIND_STANDING,
    REWARD_STANDING_CLAN,
    REWARD_STANDING_USER,
    SKIP_REASON_ALREADY_USED,
    SKIP_REASON_CANCELLED,
    SKIP_REASON_DISABLED,
    SKIP_REASON_NO_ATTEMPTS,
    SKIP_REASON_UNKNOWN,
    UNRESOLVED_END_RETRIES,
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
    validate_team_library_ids,
)
from hw_genie.core.client import Emojis, HWAuthError, ResponseStatus
from hw_genie.core.library import LibraryInfo
from hw_genie.core.session_manager import SessionManager
from hw_genie.runner import _PendingInterruptError, summarize_asgard_raid

# start / end / reward calls are spaced with client.sleep(); keep tests fast.
pytestmark = pytest.mark.usefixtures("mock_sleep")


@pytest.fixture(autouse=True)
def _reset_runner_cancel_state():
    from hw_genie import runner

    runner.reset_cancel()
    yield
    runner.reset_cancel()


def _register_alice(player_id: str = "11111111") -> None:
    SessionManager.save(
        "Alice",
        {"headers": {"x-auth-token": "test"}, "player": {"id": player_id, "name": "Alice"}},
    )


def _setup_single_slot(mock_client):
    """Register Alice with one slot-1 team and return the mocked client."""
    client, mock_call = mock_client
    _register_alice()
    set_asgard_raid_team("Alice", _team(slot=1))
    return client, mock_call


@pytest.fixture
def single_slot(mock_client):
    return _setup_single_slot(mock_client)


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


def _info_missing_attempts(**kwargs) -> dict:
    info = _info(**kwargs)
    del info["response"]["bossAttempts"]
    return info


def _info_invalid_attempts(**kwargs) -> dict:
    info = _info(**kwargs)
    info["response"]["bossAttempts"] = "bad"
    return info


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
    damage: int = 35_790_884,
    replay: str = "r1",
    after_invalid: bool | None = True,
) -> dict:
    result = {"win": False, "stars": 0, "damage": {"1": damage, "2": 0}}
    if after_invalid is not None:
        result["afterInvalid"] = after_invalid
    return {"response": {"result": result, "replay": replay}}


def _reward_ok() -> MagicMock:
    return _ok({"response": {}})


def _stub_claim_reward(client, action, args, *, kind, target):
    return AsgardRewardResult(kind, target, ResponseStatus.SUCCESS)


def _patch_claim_reward(monkeypatch) -> MagicMock:
    stub = MagicMock(wraps=_stub_claim_reward)
    monkeypatch.setattr("hw_genie.commands.asgard_raid._claim_reward", stub)
    return stub


def _assert_battle_calls_no_retry(mock_call) -> None:
    for call in mock_call.call_args_list:
        if not call.args or not call.args[0].get("calls"):
            continue
        if call.args[0]["calls"][0]["name"] not in (
            "clanRaid_startBossBattle",
            "clanRaid_endBossBattle",
        ):
            continue
        assert call.kwargs == {"max_retries": 0}


def _patch_cancel_on_terminal_check(monkeypatch) -> dict[str, object]:
    import hw_genie.commands.asgard_raid as asgard_raid

    state: dict[str, object] = {"cancelled": False}
    real_cancel = asgard_raid._cancelled_unresolved_result

    def cancel(team, result, *, started_with_battle, detail=None):
        if detail is not None:
            state["cancelled"] = True
        return real_cancel(
            team,
            result,
            started_with_battle=started_with_battle,
            detail=detail,
        )

    monkeypatch.setattr(asgard_raid, "_cancelled_unresolved_result", cancel)
    monkeypatch.setattr(
        "hw_genie.runner.is_cancelled", lambda: bool(state["cancelled"])
    )
    return state


def _patch_cancel_after_retry_decision(
    monkeypatch, *, nth: int = 1
) -> dict[str, object]:
    import hw_genie.commands.asgard_raid as asgard_raid

    state: dict[str, object] = {"cancelled": False, "retries": 0}
    real_verify = asgard_raid._verify_unresolved_end

    def verify(*args, **kwargs):
        team_result = real_verify(*args, **kwargs)
        if team_result is None:
            state["retries"] = int(state["retries"]) + 1
            if state["retries"] == nth:
                state["cancelled"] = True
        return team_result

    monkeypatch.setattr(asgard_raid, "_verify_unresolved_end", verify)
    monkeypatch.setattr(
        "hw_genie.runner.is_cancelled", lambda: bool(state["cancelled"])
    )
    return state


def _patch_cancel_when_skip_result(
    monkeypatch, reason: str
) -> dict[str, object]:
    import hw_genie.commands.asgard_raid as asgard_raid

    state: dict[str, object] = {"cancelled": False}
    real_team_result = asgard_raid._team_result

    def team_result(*args, **kwargs):
        res = real_team_result(*args, **kwargs)
        if (
            not state["cancelled"]
            and res.status == ResponseStatus.SKIPPED
            and res.skip_reason == reason
        ):
            state["cancelled"] = True
        return res

    monkeypatch.setattr(asgard_raid, "_team_result", team_result)
    monkeypatch.setattr(
        "hw_genie.runner.is_cancelled", lambda: bool(state["cancelled"])
    )
    return state


def _patch_cancel_on_verification_sleep(monkeypatch, client) -> dict[str, object]:
    import hw_genie.commands.asgard_raid as asgard_raid

    state: dict[str, object] = {"cancelled": False, "in_verify": False}
    real_verify = asgard_raid._verify_unresolved_end

    def verify(*args, **kwargs):
        state["in_verify"] = True
        try:
            return real_verify(*args, **kwargs)
        finally:
            state["in_verify"] = False

    monkeypatch.setattr(asgard_raid, "_verify_unresolved_end", verify)

    def cancel_during_verification_sleep() -> None:
        if state["in_verify"]:
            state["cancelled"] = True

    _install_sleep_probe(
        monkeypatch, client, on_sleep=cancel_during_verification_sleep
    )
    monkeypatch.setattr(
        "hw_genie.runner.is_cancelled", lambda: bool(state["cancelled"])
    )
    return state


def _patch_cancel_after_next_start_sleep(
    monkeypatch, client
) -> dict[str, object]:
    import hw_genie.commands.asgard_raid as asgard_raid

    state: dict[str, object] = {"cancelled": False}
    real_sleep = asgard_raid._sleep_before_next_start

    def sleep_before_next_start(target_client):
        real_sleep(target_client)
        state["cancelled"] = True

    client.sleep = MagicMock()
    monkeypatch.setattr(
        asgard_raid, "_sleep_before_next_start", sleep_before_next_start
    )
    monkeypatch.setattr(
        "hw_genie.runner.is_cancelled", lambda: bool(state["cancelled"])
    )
    return state


def _patch_cancel_on_retry_start(monkeypatch) -> dict[str, object]:
    import hw_genie.commands.asgard_raid as asgard_raid

    state: dict[str, object] = {
        "cancelled": False,
        "next_start_is_retry": False,
    }
    real_verify = asgard_raid._verify_unresolved_end

    def verify(*args, **kwargs):
        team_result = real_verify(*args, **kwargs)
        if team_result is None:
            state["next_start_is_retry"] = True
        return team_result

    monkeypatch.setattr(asgard_raid, "_verify_unresolved_end", verify)
    monkeypatch.setattr(
        "hw_genie.runner.is_cancelled", lambda: bool(state["cancelled"])
    )
    return state


def _patch_cancel_on_final_verification_fetch(
    monkeypatch,
) -> dict[str, object]:
    import hw_genie.commands.asgard_raid as asgard_raid

    state: dict[str, object] = {"cancelled": False, "attempt_index": None}
    real_verify = asgard_raid._verify_unresolved_end

    def verify(*args, **kwargs):
        state["attempt_index"] = kwargs.get("attempt_index")
        return real_verify(*args, **kwargs)

    monkeypatch.setattr(asgard_raid, "_verify_unresolved_end", verify)
    real_fetch = asgard_raid._fetch_boss_attempts

    def fetch(client, *, slot):
        info = real_fetch(client, slot=slot)
        if state["attempt_index"] == UNRESOLVED_END_RETRIES:
            state["cancelled"] = True
        return info

    monkeypatch.setattr(asgard_raid, "_fetch_boss_attempts", fetch)
    monkeypatch.setattr(
        "hw_genie.runner.is_cancelled", lambda: bool(state["cancelled"])
    )
    return state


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


def _install_sleep_probe(
    monkeypatch, client, mock_call=None, *, on_sleep=None
) -> tuple[list[tuple[int, str]], list[None]]:
    import hw_genie.commands.asgard_raid as asgard_raid

    events: list[tuple[int, str]] = []
    inter_slot_calls: list[None] = []
    real_sleep_before_next = asgard_raid._sleep_before_next_start

    def fake_sleep() -> None:
        if on_sleep is not None:
            on_sleep()
        if mock_call is None:
            return
        calls = mock_call.call_args_list
        events.append(
            (
                mock_call.call_count,
                calls[-1].args[0]["calls"][0]["name"] if calls else "",
            )
        )

    def spy_sleep_before_next(target_client) -> None:
        before = client.sleep.call_count
        real_sleep_before_next(target_client)
        if client.sleep.call_count > before:
            inter_slot_calls.append(None)

    client.sleep = MagicMock(side_effect=fake_sleep)
    monkeypatch.setattr(
        asgard_raid, "_sleep_before_next_start", spy_sleep_before_next
    )
    return events, inter_slot_calls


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


@pytest.mark.parametrize("after_invalid_value", ["missing", False])
def test_parse_end_detail_tolerates_string_damage_and_missing_or_false_after_invalid(
    after_invalid_value,
):
    result = {"win": True, "stars": 3, "damage": {"1": "123", "2": 0}}
    if after_invalid_value != "missing":
        result["afterInvalid"] = after_invalid_value
    detail = {"response": {"result": result, "replay": 456}}
    # Missing or explicit False afterInvalid -> unconfirmed; retried or errored.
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
    client, mock_call = _setup_single_slot(mock_client)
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
    _assert_battle_calls_no_retry(mock_call)


def test_run_keeps_pre_run_targets_when_refresh_is_partial(mock_client):
    client, mock_call = _setup_single_slot(mock_client)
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
    _assert_battle_calls_no_retry(mock_call)


def test_run_claims_pending_boss_rewards_after_refresh(mock_client, capsys):
    client, mock_call = _setup_single_slot(mock_client)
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
    _assert_battle_calls_no_retry(mock_call)


def test_run_dry_run_shows_unclaimed_boss_rewards_without_claiming(
    mock_client, capsys
):
    client, mock_call = _setup_single_slot(mock_client)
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
    _assert_battle_calls_no_retry(mock_call)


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
    _assert_battle_calls_no_retry(mock_call)


# --- run flow -------------------------------------------------------------


def test_run_starts_and_auto_ends_each_enabled_team(mock_client):
    client, mock_call = _setup_single_slot(mock_client)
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
    _assert_battle_calls_no_retry(mock_call)


@pytest.mark.parametrize("after_invalid_value", [False, None])
def test_run_retries_unresolved_end_when_attempt_not_consumed(
    mock_client, capsys, monkeypatch, after_invalid_value
):
    client, mock_call = _setup_single_slot(mock_client)
    _patch_claim_reward(monkeypatch)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=after_invalid_value)),
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(10, "r1")),
        _ok(_info(attempts=4, damage=10)),
    ]
    sleep_events, inter_slot_calls = _install_sleep_probe(
        monkeypatch, client, mock_call
    )

    result = run_asgard_raid(client, account_alias="Alice")

    out = capsys.readouterr().out
    assert "attempt not consumed" in out
    assert f"retrying (1/{UNRESOLVED_END_RETRIES})" in out
    # Sleep after the unresolved end (before verification getInfo) and the
    # post-loop pre-reward sleep only; no sleep between getInfo and retry start.
    assert sleep_events == [
        (3, "clanRaid_endBossBattle"),
        (6, "clanRaid_endBossBattle"),
    ]
    assert inter_slot_calls == []
    assert result.teams[0].status == ResponseStatus.SUCCESS
    assert result.teams[0].damage == 10
    assert result.failed_count == 0
    assert result.error is None
    assert result.attempts_after == 4
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 2
    assert calls.count("clanRaid_endBossBattle") == 2
    assert calls.count("clanRaid_getInfo") == 3
    _assert_battle_calls_no_retry(mock_call)


def test_run_retries_unresolved_end_twice_until_success(
    mock_client, capsys, monkeypatch
):
    client, mock_call = _setup_single_slot(mock_client)
    _patch_claim_reward(monkeypatch)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(10, "r1")),
        _ok(_info(attempts=4, damage=10)),
    ]
    sleep_events, _ = _install_sleep_probe(
        monkeypatch, client, mock_call
    )

    result = run_asgard_raid(client, account_alias="Alice")

    out = capsys.readouterr().out
    assert sleep_events == [
        (3, "clanRaid_endBossBattle"),
        (6, "clanRaid_endBossBattle"),
        (9, "clanRaid_endBossBattle"),
    ]
    assert f"retrying (1/{UNRESOLVED_END_RETRIES})" in out
    assert f"retrying (2/{UNRESOLVED_END_RETRIES})" in out
    assert result.teams[0].status == ResponseStatus.SUCCESS
    assert result.teams[0].damage == 10
    assert result.failed_count == 0
    assert result.error is None
    assert result.attempts_after == 4
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == UNRESOLVED_END_RETRIES + 1
    assert calls.count("clanRaid_endBossBattle") == UNRESOLVED_END_RETRIES + 1
    assert calls.count("clanRaid_getInfo") == UNRESOLVED_END_RETRIES + 2
    _assert_battle_calls_no_retry(mock_call)


@pytest.mark.parametrize(
    (
        "responses_factory",
        "detail",
        "attempts_after",
        "start_count",
        "end_count",
        "get_info_count",
        "damage_after",
        "expected_log",
    ),
    [
        (
            lambda: [
                _ok(_info(attempts=5)),
                _ok(_start_detail()),
                _ok(_end_detail(0, "", after_invalid=False)),
                _ok(_info(attempts=5)),
                _ok(_start_detail()),
                _ok(_end_detail(0, "", after_invalid=False)),
                _ok(_info(attempts=5)),
                _ok(_start_detail()),
                _ok(_end_detail(0, "", after_invalid=False)),
                _ok(_info(attempts=5)),
                _reward_ok(),
                _reward_ok(),
                _ok(_info(attempts=5, damage=12)),
            ],
            "end not auto-simulated (retries exhausted)",
            5,
            3,
            3,
            5,
            12,
            None,
        ),
        (
            lambda: [
                _ok(_info(attempts=5)),
                _ok(_start_detail()),
                _ok(_end_detail(0, "", after_invalid=False)),
                _ok(_info(attempts=4)),
                _reward_ok(),
                _reward_ok(),
                _ok(_info(attempts=4, damage=12)),
            ],
            "end not auto-simulated (attempt consumed)",
            4,
            1,
            1,
            3,
            12,
            None,
        ),
        (
            lambda: [
                _ok(_info(attempts=5)),
                _ok(_start_detail()),
                _ok(_end_detail(0, "", after_invalid=False)),
                _err("NotAvailable"),
                _reward_ok(),
                _reward_ok(),
                _ok(_info(attempts=5, damage=12)),
            ],
            "end not auto-simulated (bossAttempts could not be verified)",
            5,
            1,
            1,
            3,
            12,
            "asgard-raid slot 1: could not verify bossAttempts",
        ),
        (
            lambda: [
                _ok(_info(attempts=5)),
                _ok(_start_detail()),
                _ok(_end_detail(0, "", after_invalid=False)),
                _ok(_info_missing_attempts(attempts=5)),
                _reward_ok(),
                _reward_ok(),
                _ok(_info(attempts=5, damage=12)),
            ],
            "end not auto-simulated (bossAttempts could not be verified)",
            5,
            1,
            1,
            3,
            12,
            None,
        ),
        (
            lambda: [
                _ok(_info(attempts=5)),
                _ok(_start_detail()),
                _ok(_end_detail(0, "", after_invalid=False)),
                _ok(_info_invalid_attempts(attempts=5)),
                _reward_ok(),
                _reward_ok(),
                _ok(_info(attempts=5, damage=12)),
            ],
            "end not auto-simulated (bossAttempts could not be verified)",
            5,
            1,
            1,
            3,
            12,
            None,
        ),
        (
            lambda: [
                _ok(_info(attempts=5)),
                _ok(_start_detail()),
                _ok(_end_detail(0, "", after_invalid=False)),
                _ok(_info(attempts=6)),
                _reward_ok(),
                _reward_ok(),
                _ok(_info(attempts=6)),
            ],
            "end not auto-simulated (bossAttempts=6, expected=5)",
            6,
            1,
            1,
            3,
            None,
            None,
        ),
        (
            lambda: [
                _ok(_info(attempts=5)),
                _ok({"response": {}}),
                _ok(_end_detail(0, "", after_invalid=False)),
                _ok(_info_invalid_attempts(attempts=5)),
                _reward_ok(),
                _reward_ok(),
                _ok(_info(attempts=5)),
            ],
            "end not auto-simulated "
            "(bossAttempts could not be verified; start response missing battle)",
            5,
            1,
            1,
            3,
            None,
            None,
        ),
        (
            lambda: [
                _ok(_info(attempts=5)),
                _ok({"response": {}}),
                _ok(_end_detail(0, "", after_invalid=False)),
                _ok(_info(attempts=5)),
                _err("NotAvailable"),
                _reward_ok(),
                _reward_ok(),
                _ok(_info(attempts=5)),
            ],
            "end not auto-simulated "
            "(retry start NotAvailable; start response missing battle)",
            5,
            2,
            1,
            3,
            None,
            None,
        ),
        (
            lambda: [
                _ok(_info(attempts=5)),
                _ok({"response": {}}),
                _ok(_end_detail(0, "", after_invalid=False)),
                _ok(_info(attempts=5)),
                _err("InvalidTeam"),
                _reward_ok(),
                _reward_ok(),
                _ok(_info(attempts=5)),
            ],
            "end not auto-simulated "
            "(retry start failed: InvalidTeam; start response missing battle)",
            5,
            2,
            1,
            3,
            None,
            None,
        ),
        (
            lambda: [
                _ok(_info(attempts=5)),
                _ok({"response": {}}),
                _ok(_end_detail(0, "", after_invalid=False)),
                _ok(_info(attempts=5)),
                _ok({"response": {}}),
                _ok(_end_detail(0, "", after_invalid=False)),
                _ok(_info(attempts=5)),
                _ok({"response": {}}),
                _ok(_end_detail(0, "", after_invalid=False)),
                _ok(_info(attempts=5)),
                _reward_ok(),
                _reward_ok(),
                _ok(_info(attempts=5)),
            ],
            "end not auto-simulated "
            "(retries exhausted; start response missing battle)",
            5,
            3,
            3,
            5,
            None,
            None,
        ),
        (
            lambda: [
                _ok(_info(attempts=5)),
                _ok({"response": {}}),
                _ok(_end_detail(0, "", after_invalid=False)),
                _err("NotAvailable"),
                _reward_ok(),
                _reward_ok(),
                _ok(_info(attempts=5)),
            ],
            "end not auto-simulated "
            "(bossAttempts could not be verified; start response missing battle)",
            5,
            1,
            1,
            3,
            None,
            None,
        ),
        (
            lambda: [
                _ok(_info(attempts=5)),
                _ok({"response": {}}),
                _ok(_end_detail(0, "", after_invalid=False)),
                _ok(_info(attempts=6)),
                _reward_ok(),
                _reward_ok(),
                _ok(_info(attempts=6)),
            ],
            "end not auto-simulated "
            "(bossAttempts=6, expected=5; start response missing battle)",
            6,
            1,
            1,
            3,
            None,
            None,
        ),
    ],
)
def test_run_unresolved_end_terminal_errors(
    single_slot,
    capsys,
    caplog,
    responses_factory,
    detail,
    attempts_after,
    start_count,
    end_count,
    get_info_count,
    damage_after,
    expected_log,
):
    caplog.set_level(logging.WARNING, logger="hw_genie.commands.asgard_raid")
    client, mock_call = single_slot
    mock_call.side_effect = responses_factory()

    result = run_asgard_raid(client, account_alias="Alice")

    out = capsys.readouterr().out
    assert detail in out
    if expected_log is not None:
        assert expected_log in caplog.text
    assert result.teams[0].status == ResponseStatus.ERROR
    assert result.teams[0].error == detail
    assert result.teams[0].cancelled is False
    assert result.error == f"slot 1: {detail}"
    assert result.interrupted is False
    assert result.failed_count == 1
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    assert result.attempts_after == attempts_after
    if damage_after is not None:
        assert result.damage_after == damage_after
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == start_count
    assert calls.count("clanRaid_endBossBattle") == end_count
    assert calls.count("clanRaid_getInfo") == get_info_count
    _assert_battle_calls_no_retry(mock_call)


def test_run_skips_not_available_start_and_continues(
    mock_client, monkeypatch, capsys
):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    mock_call.side_effect = [
        _ok(_info(attempts=1)),
        _err("NotAvailable"),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=0, damage=10)),
    ]
    sleep_events, _ = _install_sleep_probe(monkeypatch, client, mock_call)

    result = run_asgard_raid(client, account_alias="Alice")

    out = capsys.readouterr().out
    assert "start unavailable (NotAvailable); skipping" in out
    assert "skipped (already used)" in out
    assert [team.status for team in result.teams] == [
        ResponseStatus.SKIPPED,
        ResponseStatus.SUCCESS,
    ]
    assert result.teams[0].skip_reason == SKIP_REASON_ALREADY_USED
    assert result.total_damage == 10
    assert result.failed_count == 0
    assert result.error is None
    assert result.attempts_after == 0
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 2
    assert sleep_events == [
        (2, "clanRaid_startBossBattle"),
        (4, "clanRaid_endBossBattle"),
        (4, "clanRaid_endBossBattle"),
        (5, "clanRaid_farmRatingReward"),
    ]
    _assert_battle_calls_no_retry(mock_call)


def test_run_errors_when_all_enabled_starts_are_not_available(mock_client, capsys):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _err("NotAvailable"),
        _err("NotAvailable"),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=5)),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    out = capsys.readouterr().out
    assert "all enabled teams were skipped (start NotAvailable)" in out
    assert [team.status for team in result.teams] == [
        ResponseStatus.SKIPPED,
        ResponseStatus.SKIPPED,
    ]
    assert all(
        team.skip_reason == SKIP_REASON_ALREADY_USED for team in result.teams
    )
    assert result.error == ALL_ENABLED_TEAMS_SKIPPED_ERROR
    assert result.all_enabled_not_available is True
    assert result.failed_count == 0
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    assert result.attempts_after == 5
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_getInfo") == 2
    assert summarize_asgard_raid([("Alice", (result, None))]) == 1
    summary_out = capsys.readouterr().out
    assert ALL_ENABLED_TEAMS_SKIPPED_ERROR in summary_out
    assert "skipped already used" not in summary_out
    _assert_battle_calls_no_retry(mock_call)


def test_run_success_then_not_available_is_ok_with_skip_note(
    mock_client, monkeypatch, capsys
):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    stub = _patch_claim_reward(monkeypatch)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _err("NotAvailable"),
        _ok(_info(attempts=4, damage=10)),
    ]
    sleep_events, _ = _install_sleep_probe(
        monkeypatch, client, mock_call
    )

    result = run_asgard_raid(client, account_alias="Alice")
    capsys.readouterr()

    assert [team.status for team in result.teams] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SKIPPED,
    ]
    assert result.teams[1].skip_reason == SKIP_REASON_ALREADY_USED
    assert result.error is None
    assert result.all_enabled_not_available is False
    assert result.failed_count == 0
    assert result.attempts_after == 4
    assert stub.call_count == 2
    assert client.sleep.call_count == 2
    assert sleep_events == [
        (3, "clanRaid_endBossBattle"),
        (4, "clanRaid_startBossBattle"),
    ]
    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "skipped already used: slot 2" in out
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 2
    assert calls.count("clanRaid_endBossBattle") == 1
    _assert_battle_calls_no_retry(mock_call)


def test_run_all_enabled_not_available_with_disabled_mixed(
    mock_client, capsys
):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, enabled=False))
    set_asgard_raid_team(
        "Alice", _team(slot=3, heroes=(13, 46, 40, 64, 29))
    )
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _err("NotAvailable"),
        _err("NotAvailable"),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=5)),
    ]

    result = run_asgard_raid(client, account_alias="Alice")
    capsys.readouterr()

    assert [team.status for team in result.teams] == [
        ResponseStatus.SKIPPED,
        ResponseStatus.SKIPPED,
        ResponseStatus.SKIPPED,
    ]
    assert [team.skip_reason for team in result.teams] == [
        SKIP_REASON_ALREADY_USED,
        SKIP_REASON_DISABLED,
        SKIP_REASON_ALREADY_USED,
    ]
    assert result.error == ALL_ENABLED_TEAMS_SKIPPED_ERROR
    assert result.all_enabled_not_available is True
    assert result.failed_count == 0
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    assert result.attempts_after == 5
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_getInfo") == 2
    assert calls.count("clanRaid_farmRatingReward") == 2
    assert summarize_asgard_raid([("Alice", (result, None))]) == 1
    out = capsys.readouterr().out
    assert ALL_ENABLED_TEAMS_SKIPPED_ERROR in out
    assert "disabled: slot 2" in out
    assert "skipped already used" not in out
    _assert_battle_calls_no_retry(mock_call)


def test_run_missing_battle_with_unresolved_cancel_appends_suffix(
    mock_client, monkeypatch
):
    client, mock_call = _setup_single_slot(mock_client)
    responses = iter([
        _ok(_info(attempts=5)),
        _ok({"response": {}}),
        _ok(_end_detail(0, "", after_invalid=False)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=5)),
    ])
    state = {"cancelled": False}

    def fake_call(payload, **kwargs):
        name = payload["calls"][0]["name"]
        response = next(responses)
        if name == "clanRaid_endBossBattle":
            state["cancelled"] = True
        return response

    mock_call.side_effect = fake_call
    monkeypatch.setattr(
        "hw_genie.runner.is_cancelled", lambda: bool(state["cancelled"])
    )

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.error == (
        "slot 1: cancelled after unresolved end; start response missing battle"
    )
    assert [team.status for team in result.teams] == [ResponseStatus.ERROR]
    assert result.teams[0].error == (
        "cancelled after unresolved end; start response missing battle"
    )
    assert result.teams[0].cancelled is True
    assert result.interrupted is True
    assert result.failed_count == 1
    assert result.attempts_after == 5
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 1
    assert calls.count("clanRaid_endBossBattle") == 1
    assert calls.count("clanRaid_getInfo") == 2  # no verification getInfo on pre-sleep cancel
    _assert_battle_calls_no_retry(mock_call)


def test_run_retry_start_other_failure_mentions_unresolved_end(
    mock_client,
):
    client, mock_call = _setup_single_slot(mock_client)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=5)),
        _err("InvalidTeam"),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=5)),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.error == (
        "slot 1: end not auto-simulated (retry start failed: InvalidTeam)"
    )
    _assert_battle_calls_no_retry(mock_call)


def test_run_retry_end_failure_with_missing_battle_appends_suffix(
    mock_client,
):
    client, mock_call = _setup_single_slot(mock_client)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=5)),
        _ok({"response": {}}),
        _err("Invalid battle"),
        _reward_ok(),
        _reward_ok(),
        _err("NotAvailable"),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.error == (
        "end failed for slot 1: Invalid battle; start response missing battle"
    )
    assert result.teams[0].status == ResponseStatus.ERROR
    assert result.teams[0].error == (
        "end failed: Invalid battle; start response missing battle"
    )
    assert result.failed_count == 1
    assert result.attempts_after == 5  # end failure is not confirmed as spent
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 2
    assert calls.count("clanRaid_endBossBattle") == 2
    assert calls.count("clanRaid_getInfo") == 3
    _assert_battle_calls_no_retry(mock_call)


def test_run_end_failure_with_missing_battle_appends_suffix(mock_client):
    client, mock_call = _setup_single_slot(mock_client)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok({"response": {}}),
        _err("Invalid battle"),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=5)),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    detail = "Invalid battle; start response missing battle"
    assert result.error == f"end failed for slot 1: {detail}"
    assert result.teams[0].status == ResponseStatus.ERROR
    assert result.teams[0].error == f"end failed: {detail}"
    assert result.failed_count == 1
    assert result.attempts_after == 5
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 1
    assert calls.count("clanRaid_endBossBattle") == 1
    assert calls.count("clanRaid_getInfo") == 2
    _assert_battle_calls_no_retry(mock_call)


def test_run_retry_uses_expected_remaining_after_previous_success(
    mock_client,
):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=4)),
        _ok(_start_detail()),
        _ok(_end_detail(20)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=3, damage=30)),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    assert [team.status for team in result.teams] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    assert result.total_damage == 30
    assert result.failed_count == 0
    assert result.attempts_after == 3
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 3
    assert calls.count("clanRaid_endBossBattle") == 3
    _assert_battle_calls_no_retry(mock_call)


def test_run_retry_expected_remaining_reflects_previous_retry_success(
    mock_client,
):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=4)),
        _ok(_start_detail()),
        _ok(_end_detail(20)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=3, damage=30)),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    assert [team.status for team in result.teams] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    assert result.total_damage == 30
    assert result.failed_count == 0
    assert result.attempts_after == 3
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 4
    assert calls.count("clanRaid_endBossBattle") == 4
    assert calls.count("clanRaid_getInfo") == 4
    _assert_battle_calls_no_retry(mock_call)


def test_run_retry_reports_mismatch_against_expected_remaining_after_success(
    mock_client,
):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=5)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=5)),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.error == (
        "slot 2: end not auto-simulated (bossAttempts=5, expected=4)"
    )
    assert result.teams[-1].slot == 2
    assert result.teams[-1].status == ResponseStatus.ERROR
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 2
    assert calls.count("clanRaid_endBossBattle") == 2
    _assert_battle_calls_no_retry(mock_call)


def test_run_retry_success_falls_back_to_spent_count_when_refresh_fails(
    mock_client,
):
    client, mock_call = _setup_single_slot(mock_client)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _reward_ok(),
        _reward_ok(),
        _err("NotAvailable"),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.teams[0].status == ResponseStatus.SUCCESS
    assert result.failed_count == 0
    assert result.attempts_after == 4
    _assert_battle_calls_no_retry(mock_call)


@pytest.mark.parametrize(
    "detail, expected",
    [
        (None, False),
        ({}, False),
        ({"response": {}}, False),
        ({"response": "x"}, False),
        ({"response": {"battle": {}}}, False),
        ({"response": {"battle": []}}, False),
        ({"response": {"battle": "not-a-dict"}}, False),
        ({"response": {"battle": {"seed": 1}}}, True),
    ],
)
def test_start_battle_present_requires_non_empty_battle_dict(detail, expected):
    from hw_genie.commands.asgard_raid import _start_battle_present

    assert _start_battle_present(detail) is expected


def test_run_reports_unknown_attempts_before_run(mock_client, monkeypatch):
    client, mock_call = _setup_single_slot(mock_client)
    initial = _info(attempts=5)
    del initial["response"]["bossAttempts"]
    stub = _patch_claim_reward(monkeypatch)
    mock_call.side_effect = [
        _ok(initial),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=5)),
    ]
    sleep_events, inter_slot_calls = _install_sleep_probe(
        monkeypatch, client, mock_call
    )

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.teams[0].status == ResponseStatus.ERROR
    assert result.error == (
        "slot 1: end not auto-simulated (bossAttempts before run unknown)"
    )
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 1
    assert calls.count("clanRaid_endBossBattle") == 1
    assert calls.count("clanRaid_getInfo") == 2  # initial + final refresh only
    assert stub.call_count == 2
    assert client.sleep.call_count == 1
    assert sleep_events == [(3, "clanRaid_endBossBattle")]
    assert inter_slot_calls == []
    _assert_battle_calls_no_retry(mock_call)


def test_run_increased_attempts_refresh_failure_uses_observed_attempts(
    mock_client,
):
    client, mock_call = _setup_single_slot(mock_client)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=6)),
        _reward_ok(),
        _reward_ok(),
        _err("NotAvailable"),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.error == (
        "slot 1: end not auto-simulated (bossAttempts=6, expected=5)"
    )
    assert result.attempts_after == 6
    _assert_battle_calls_no_retry(mock_call)


def test_run_warns_on_missing_start_battle_and_still_accepts_confirmed_end(
    mock_client, capsys, caplog
):
    caplog.set_level(logging.WARNING, logger="hw_genie.commands.asgard_raid")
    client, mock_call = _setup_single_slot(mock_client)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok({"response": {}}),
        _ok(_end_detail(10)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=4, damage=10)),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    out = capsys.readouterr().out
    assert "start response missing battle; continuing with the end call." in out
    assert "start response missing battle" in caplog.text
    assert result.teams[0].status == ResponseStatus.SUCCESS
    _assert_battle_calls_no_retry(mock_call)


def test_run_includes_missing_start_battle_in_unresolved_error(mock_client):
    client, mock_call = _setup_single_slot(mock_client)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok({"response": {}}),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=4)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=4)),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.error == (
        "slot 1: end not auto-simulated "
        "(attempt consumed; start response missing battle)"
    )
    _assert_battle_calls_no_retry(mock_call)


def test_run_end_failure_falls_back_to_unspent_attempt_when_refresh_fails(
    mock_client,
):
    client, mock_call = _setup_single_slot(mock_client)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _err("Invalid battle"),
        _reward_ok(),
        _reward_ok(),
        _err("NotAvailable"),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.error == "end failed for slot 1: Invalid battle"
    assert result.attempts_after == 5
    _assert_battle_calls_no_retry(mock_call)


def test_run_fetch_attempts_auth_error_propagates(mock_client):
    client, mock_call = _setup_single_slot(mock_client)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        HWAuthError("session expired"),
    ]
    client.sleep = MagicMock()

    with pytest.raises(HWAuthError):
        run_asgard_raid(client, account_alias="Alice")
    assert client.sleep.call_count == 1  # verification sleep only
    _assert_battle_calls_no_retry(mock_call)


@pytest.mark.parametrize("fail_on", ["start", "end"])
def test_run_start_or_end_exception_skips_pre_reward_sleep(mock_client, fail_on):
    client, mock_call = _setup_single_slot(mock_client)
    responses = [_ok(_info(attempts=5))]
    if fail_on == "start":
        responses.append(HWAuthError("session expired"))
    else:
        responses.extend(
            [_ok(_start_detail()), HWAuthError("session expired")]
        )
    mock_call.side_effect = responses
    client.sleep = MagicMock()

    with pytest.raises(HWAuthError):
        run_asgard_raid(client, account_alias="Alice")
    assert client.sleep.call_count == 0
    _assert_battle_calls_no_retry(mock_call)


@pytest.mark.parametrize("sleep_phase", ["verification", "inter-slot", "pre-reward"])
def test_run_sleep_exception_propagates_without_rewards(
    mock_client, sleep_phase, capsys
):
    client, mock_call = _setup_single_slot(mock_client)
    if sleep_phase == "inter-slot":
        # A second enabled slot triggers the post-slot-1 inter-slot sleep.
        set_asgard_raid_team(
            "Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29))
        )
        end_response = _end_detail(10)
    elif sleep_phase == "pre-reward":
        # Single slot: the first post-battle sleep is the pre-reward sleep.
        end_response = _end_detail(10)
    elif sleep_phase == "verification":
        # An unresolved end triggers the verification sleep before getInfo.
        end_response = _end_detail(0, "", after_invalid=False)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(end_response),
    ]
    client.sleep = MagicMock(side_effect=RuntimeError("sleep failed"))

    with pytest.raises(RuntimeError, match="sleep failed"):
        run_asgard_raid(client, account_alias="Alice")

    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls == [
        "clanRaid_getInfo",
        "clanRaid_startBossBattle",
        "clanRaid_endBossBattle",
    ]
    assert calls.count("clanRaid_farmRatingReward") == 0
    assert client.sleep.call_count == 1
    assert "Asgard raid (" not in capsys.readouterr().out
    _assert_battle_calls_no_retry(mock_call)


def test_run_two_slot_success_falls_back_to_spent_count_when_refresh_fails(
    mock_client,
):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _ok(_start_detail()),
        _ok(_end_detail(20)),
        _reward_ok(),
        _reward_ok(),
        _err("NotAvailable"),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    assert [team.status for team in result.teams] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    assert result.total_damage == 30
    assert result.failed_count == 0
    assert result.attempts_after == 3
    _assert_battle_calls_no_retry(mock_call)


def test_refresh_after_spent_fallback_when_verified_attempts_none(mock_client):
    import hw_genie.commands.asgard_raid as asgard_raid

    client, mock_call = mock_client
    mock_call.side_effect = [_err("NotAvailable")]
    result = AsgardRaidRunResult(
        boss="maestro", dry_run=False, attempts_before=5, verified_attempts=None
    )

    asgard_raid._refresh_after(client, result, attempts_spent=2)

    assert result.attempts_after == 3


@pytest.mark.parametrize("refresh_kind", ["missing", "invalid"])
def test_refresh_after_success_without_valid_attempts_prefers_verified(
    mock_client, refresh_kind
):
    import hw_genie.commands.asgard_raid as asgard_raid

    client, mock_call = mock_client
    refresh = _info(attempts=5)
    if refresh_kind == "missing":
        del refresh["response"]["bossAttempts"]
    else:
        refresh["response"]["bossAttempts"] = "bad"
    mock_call.side_effect = [_ok(refresh)]
    result = AsgardRaidRunResult(
        boss="maestro", dry_run=False, attempts_before=5, verified_attempts=2
    )

    asgard_raid._refresh_after(client, result, attempts_spent=1)

    assert result.attempts_after == 2


@pytest.mark.parametrize("refresh_kind", ["missing", "invalid"])
def test_refresh_after_unknown_before_with_valid_attempts_uses_verified(
    mock_client, refresh_kind
):
    import hw_genie.commands.asgard_raid as asgard_raid

    client, mock_call = mock_client
    refresh = _info(attempts=5)
    if refresh_kind == "missing":
        del refresh["response"]["bossAttempts"]
    else:
        refresh["response"]["bossAttempts"] = "bad"
    mock_call.side_effect = [_ok(refresh)]
    result = AsgardRaidRunResult(
        boss="maestro", dry_run=False, attempts_before=None, verified_attempts=2
    )

    asgard_raid._refresh_after(client, result, attempts_spent=1)

    assert result.attempts_after == 2


def test_refresh_after_verified_fresh_and_none_precedence(mock_client):
    import hw_genie.commands.asgard_raid as asgard_raid

    client, mock_call = mock_client
    mock_call.side_effect = [_err("NotAvailable")]
    verified = AsgardRaidRunResult(
        boss="maestro", dry_run=False, attempts_before=9, verified_attempts=4
    )
    asgard_raid._refresh_after(client, verified, attempts_spent=1)
    assert verified.attempts_after == 4

    mock_call.side_effect = [_ok(_info(attempts=3))]
    fresh = AsgardRaidRunResult(
        boss="maestro", dry_run=False, attempts_before=5, verified_attempts=4
    )
    asgard_raid._refresh_after(client, fresh, attempts_spent=1)
    assert fresh.attempts_after == 3

    mock_call.side_effect = [_err("NotAvailable")]
    verified_zero = AsgardRaidRunResult(
        boss="maestro", dry_run=False, attempts_before=5, verified_attempts=0
    )
    asgard_raid._refresh_after(client, verified_zero, attempts_spent=1)
    assert verified_zero.attempts_after == 0

    mock_call.side_effect = [_ok(_info(attempts=0))]
    fresh_zero = AsgardRaidRunResult(
        boss="maestro", dry_run=False, attempts_before=5, verified_attempts=4
    )
    asgard_raid._refresh_after(client, fresh_zero, attempts_spent=1)
    assert fresh_zero.attempts_after == 0

    mock_call.side_effect = [_err("NotAvailable")]
    unknown = AsgardRaidRunResult(
        boss="maestro", dry_run=False, attempts_before=None, verified_attempts=None
    )
    asgard_raid._refresh_after(client, unknown, attempts_spent=1)
    assert unknown.attempts_after is None


def test_run_retry_consumed_with_previous_success_uses_observed_attempts(
    mock_client,
):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=2)),
        _reward_ok(),
        _reward_ok(),
        _err("NotAvailable"),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.error == "slot 2: end not auto-simulated (attempt consumed)"
    assert result.teams[-1].slot == 2
    assert result.teams[-1].status == ResponseStatus.ERROR
    assert result.attempts_after == 2  # observed verification bossAttempts=2
    _assert_battle_calls_no_retry(mock_call)


@pytest.mark.parametrize(
    ("attempts_now", "expected_attempts_after", "expected_error"),
    [
        (
            4,
            4,
            "slot 1: cancelled after unresolved end (attempt consumed)",
        ),
        (5, 5, "slot 1: cancelled after unresolved end"),
        (
            6,
            6,
            "slot 1: cancelled after unresolved end "
            "(bossAttempts=6, expected=5)",
        ),
    ],
)
def test_run_cancel_during_verification_rpc_with_refresh_failure_uses_observed(
    mock_client,
    monkeypatch,
    attempts_now,
    expected_attempts_after,
    expected_error,
):
    import hw_genie.commands.asgard_raid as asgard_raid

    client, mock_call = _setup_single_slot(mock_client)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=attempts_now)),
        _reward_ok(),
        _reward_ok(),
        _err("NotAvailable"),
    ]
    state = {"cancelled": False}
    real_fetch = asgard_raid._fetch_boss_attempts

    def fetch_then_cancel(target_client, *, slot):
        info = real_fetch(target_client, slot=slot)
        state["cancelled"] = True
        return info

    monkeypatch.setattr(asgard_raid, "_fetch_boss_attempts", fetch_then_cancel)
    monkeypatch.setattr(
        "hw_genie.runner.is_cancelled", lambda: bool(state["cancelled"])
    )

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.error == expected_error
    assert result.teams[0].error == expected_error.removeprefix("slot 1: ")
    assert result.failed_count == 1
    assert result.attempts_after == expected_attempts_after
    _assert_battle_calls_no_retry(mock_call)


def test_run_records_cancel_before_retry_start_after_verification(
    mock_client, monkeypatch, capsys
):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=5)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=5)),
    ]
    _patch_cancel_after_retry_decision(monkeypatch, nth=1)

    result = run_asgard_raid(client, account_alias="Alice")

    out = capsys.readouterr().out
    assert "cancelled; stopping before slot 1 retry." in out
    assert [team.status for team in result.teams] == [ResponseStatus.SKIPPED]
    assert len(result.teams) == 1
    assert result.teams[0].slot == 1
    assert result.teams[0].skip_reason == SKIP_REASON_CANCELLED
    assert result.teams[0].cancelled is True
    assert result.interrupted is True
    assert result.error is None
    assert result.failed_count == 0
    assert result.attempts_after == 5
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 1
    assert calls.count("clanRaid_endBossBattle") == 1
    assert calls.count("clanRaid_getInfo") == 3
    assert calls.count("clanRaid_farmRatingReward") == 2
    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "cancelled: slot 1" in out
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    _assert_battle_calls_no_retry(mock_call)


def test_run_cancel_during_retry_warning_is_unresolved_error(
    single_slot, monkeypatch, capsys
):
    client, mock_call = single_slot
    _patch_claim_reward(monkeypatch)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=5)),
        _ok(_info(attempts=5)),
    ]
    state = {"cancelled": False}
    real_print = print

    def print_then_cancel(*args, **kwargs):
        if args and "retrying (" in str(args[0]):
            state["cancelled"] = True
        real_print(*args, **kwargs)

    monkeypatch.setattr("builtins.print", print_then_cancel)
    monkeypatch.setattr(
        "hw_genie.runner.is_cancelled", lambda: bool(state["cancelled"])
    )

    result = run_asgard_raid(client, account_alias="Alice")

    out = capsys.readouterr().out
    assert "retrying (" in out
    assert result.error == "slot 1: cancelled after unresolved end"
    assert result.teams[0].error == "cancelled after unresolved end"
    assert result.teams[0].cancelled is True
    assert result.interrupted is True
    assert result.failed_count == 1
    assert result.attempts_after == 5
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 1
    assert calls.count("clanRaid_endBossBattle") == 1
    assert calls.count("clanRaid_getInfo") == 3
    _assert_battle_calls_no_retry(mock_call)


def test_run_records_cancel_when_cancelled_during_verification_sleep(
    mock_client, monkeypatch, capsys, caplog
):
    client, mock_call = _setup_single_slot(mock_client)
    stub = _patch_claim_reward(monkeypatch)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=5)),
    ]
    _patch_cancel_on_verification_sleep(monkeypatch, client)

    result = run_asgard_raid(client, account_alias="Alice")

    out = capsys.readouterr().out
    assert "cancelled; stopping after unresolved slot 1." in out
    assert "asgard-raid slot 1: cancelled after unresolved end" in caplog.text
    assert "retrying (" not in out
    assert "attempt not consumed" not in out
    assert client.sleep.call_count == 2  # verification sleep + pre-reward sleep
    assert [team.status for team in result.teams] == [ResponseStatus.ERROR]
    assert result.teams[0].cancelled is True
    assert result.interrupted is True
    assert result.error == "slot 1: cancelled after unresolved end"
    assert result.failed_count == 1
    assert result.attempts_after == 5
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 1
    assert calls.count("clanRaid_endBossBattle") == 1
    assert calls.count("clanRaid_getInfo") == 2  # verification skipped
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    assert stub.call_count == 2
    _assert_battle_calls_no_retry(mock_call)


def test_run_records_cancel_after_unresolved_before_sleep(
    mock_client, monkeypatch, capsys, caplog
):
    client, mock_call = _setup_single_slot(mock_client)
    stub = _patch_claim_reward(monkeypatch)
    responses = iter([
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=5)),
    ])
    state = {"cancelled": False}

    def fake_call(payload, **kwargs):
        name = payload["calls"][0]["name"]
        response = next(responses)
        if name == "clanRaid_endBossBattle":
            state["cancelled"] = True
        return response

    mock_call.side_effect = fake_call
    monkeypatch.setattr(
        "hw_genie.runner.is_cancelled", lambda: bool(state["cancelled"])
    )
    sleep_events, inter_slot_calls = _install_sleep_probe(
        monkeypatch, client, mock_call
    )

    result = run_asgard_raid(client, account_alias="Alice")

    assert client.sleep.call_count == 1
    assert sleep_events == [(3, "clanRaid_endBossBattle")]
    assert inter_slot_calls == []
    out = capsys.readouterr().out
    assert "cancelled; stopping after unresolved slot 1." in out
    assert "asgard-raid slot 1: cancelled after unresolved end" in caplog.text
    assert [team.status for team in result.teams] == [ResponseStatus.ERROR]
    assert result.teams[0].error == "cancelled after unresolved end"
    assert result.teams[0].cancelled is True
    assert result.interrupted is True
    assert result.error == "slot 1: cancelled after unresolved end"
    assert result.failed_count == 1
    assert result.attempts_after == 5
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 1
    assert calls.count("clanRaid_endBossBattle") == 1
    assert calls.count("clanRaid_getInfo") == 2  # initial + final refresh only
    assert summarize_asgard_raid([("Alice", (result, None))]) == 1
    out = capsys.readouterr().out
    assert "cancelled after unresolved end" in out
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    assert stub.call_count == 2
    _assert_battle_calls_no_retry(mock_call)


def test_run_unknown_attempts_cancel_before_verification_skips_get_info(
    mock_client, monkeypatch, capsys
):
    client, mock_call = _setup_single_slot(mock_client)
    initial = _info(attempts=5)
    del initial["response"]["bossAttempts"]
    responses = iter([
        _ok(initial),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=3, damage=7)),
    ])
    state = {"cancelled": False}

    def fake_call(payload, **kwargs):
        name = payload["calls"][0]["name"]
        response = next(responses)
        if name == "clanRaid_endBossBattle":
            state["cancelled"] = True
        return response

    mock_call.side_effect = fake_call
    stub = _patch_claim_reward(monkeypatch)
    monkeypatch.setattr(
        "hw_genie.runner.is_cancelled", lambda: bool(state["cancelled"])
    )
    sleep_events, inter_slot_calls = _install_sleep_probe(
        monkeypatch, client, mock_call
    )

    result = run_asgard_raid(client, account_alias="Alice")

    out = capsys.readouterr().out
    assert "cancelled; stopping after unresolved slot 1." in out
    assert result.error == "slot 1: cancelled after unresolved end"
    assert result.teams[0].error == "cancelled after unresolved end"
    assert result.teams[0].cancelled is True
    assert result.interrupted is True
    assert result.failed_count == 1
    assert result.attempts_before is None
    assert result.attempts_after == 3
    assert result.damage_after == 7
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 1
    assert calls.count("clanRaid_endBossBattle") == 1
    assert calls.count("clanRaid_getInfo") == 2
    assert stub.call_count == 2
    assert client.sleep.call_count == 1
    assert sleep_events == [(3, "clanRaid_endBossBattle")]
    assert inter_slot_calls == []
    _assert_battle_calls_no_retry(mock_call)


def test_run_records_cancel_when_cancelled_before_second_retry(
    mock_client, monkeypatch, capsys
):
    client, mock_call = _setup_single_slot(mock_client)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=5)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=5)),
    ]
    _patch_cancel_after_retry_decision(monkeypatch, nth=2)

    result = run_asgard_raid(client, account_alias="Alice")

    out = capsys.readouterr().out
    assert "cancelled; stopping before slot 1 retry." in out
    assert [team.status for team in result.teams] == [ResponseStatus.SKIPPED]
    assert result.teams[0].skip_reason == SKIP_REASON_CANCELLED
    assert result.teams[0].cancelled is True
    assert result.interrupted is True
    assert result.error is None
    assert result.failed_count == 0
    assert result.attempts_after == 5
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 2
    assert calls.count("clanRaid_endBossBattle") == 2
    assert calls.count("clanRaid_getInfo") == 4
    assert calls.count("clanRaid_farmRatingReward") == 2
    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "cancelled: slot 1" in out
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    _assert_battle_calls_no_retry(mock_call)


@pytest.mark.parametrize("attempts", [0, -1])
def test_run_cancelled_before_slot_when_attempts_zero_records_cancelled(
    mock_client, monkeypatch, capsys, attempts
):
    client, mock_call = _setup_single_slot(mock_client)
    mock_call.side_effect = [
        _ok(_info(attempts=attempts)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=attempts)),
    ]
    monkeypatch.setattr("hw_genie.runner.is_cancelled", lambda: True)

    result = run_asgard_raid(client, account_alias="Alice")

    out = capsys.readouterr().out
    assert "slot 1: skipped (cancelled)" in out
    assert [team.status for team in result.teams] == [ResponseStatus.SKIPPED]
    assert result.teams[0].skip_reason == SKIP_REASON_CANCELLED
    assert result.teams[0].cancelled is True
    assert result.interrupted is True
    assert result.failed_count == 0
    assert result.error is None
    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    summary_out = capsys.readouterr().out
    assert "cancelled: slot 1" in summary_out
    assert "no attempts left" not in summary_out
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    _call_names = [
        call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list
    ]
    assert _call_names.count("clanRaid_farmRatingReward") == 2
    assert _call_names.count("clanRaid_getInfo") == 2
    assert result.attempts_after == attempts
    _assert_battle_calls_no_retry(mock_call)


@pytest.mark.parametrize("attempts", [0, -1])
def test_run_attempts_zero_disabled_then_cancel_records_both(
    mock_client, monkeypatch, capsys, attempts
):
    client, mock_call = mock_client
    _register_alice()
    set_asgard_raid_team("Alice", _team(slot=1, enabled=False))
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    mock_call.side_effect = [
        _ok(_info(attempts=attempts)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=attempts)),
    ]
    monkeypatch.setattr("hw_genie.runner.is_cancelled", lambda: True)

    result = run_asgard_raid(client, account_alias="Alice")
    capsys.readouterr()

    assert [team.skip_reason for team in result.teams] == [
        SKIP_REASON_DISABLED,
        SKIP_REASON_CANCELLED,
    ]
    assert result.interrupted is True
    assert result.error is None
    assert result.failed_count == 0
    assert result.attempts_after == attempts
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "disabled: slot 1; cancelled: slot 2" in out
    assert "no attempts left" not in out
    _assert_battle_calls_no_retry(mock_call)


def test_run_cancelled_between_outer_check_and_slot_start_skips_start(
    mock_client, monkeypatch, capsys
):
    """The inner _run_slot check closes the gap after the outer cancel check."""
    client, mock_call = _setup_single_slot(mock_client)
    stub = _patch_claim_reward(monkeypatch)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_info(attempts=5)),
    ]
    import hw_genie.commands.asgard_raid as asgard_raid

    state = {"cancelled": False}
    real_run_slot = asgard_raid._run_slot

    def run_slot_after_cancel(*args, **kwargs):
        state["cancelled"] = True
        return real_run_slot(*args, **kwargs)

    monkeypatch.setattr(asgard_raid, "_run_slot", run_slot_after_cancel)
    monkeypatch.setattr(
        "hw_genie.runner.is_cancelled", lambda: bool(state["cancelled"])
    )
    sleep_events, inter_slot_calls = _install_sleep_probe(
        monkeypatch, client, mock_call
    )

    result = run_asgard_raid(client, account_alias="Alice")

    assert [team.status for team in result.teams] == [ResponseStatus.SKIPPED]
    assert result.teams[0].skip_reason == SKIP_REASON_CANCELLED
    assert result.teams[0].cancelled is True
    assert result.interrupted is True
    assert result.error is None
    assert result.failed_count == 0
    assert result.attempts_after == 5
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 0
    assert calls.count("clanRaid_endBossBattle") == 0
    assert calls.count("clanRaid_getInfo") == 2
    assert stub.call_count == 2
    assert client.sleep.call_count == 1
    assert sleep_events == [(1, "clanRaid_getInfo")]
    assert inter_slot_calls == []
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    _assert_battle_calls_no_retry(mock_call)


def test_summarize_asgard_raid_attempts_zero_then_cancel_prefers_cancel_note(
    mock_client, monkeypatch, capsys
):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    mock_call.side_effect = [
        _ok(_info(attempts=0)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=0)),
    ]
    _patch_cancel_when_skip_result(monkeypatch, SKIP_REASON_NO_ATTEMPTS)

    result = run_asgard_raid(client, account_alias="Alice")
    capsys.readouterr()

    assert [team.skip_reason for team in result.teams] == [
        SKIP_REASON_NO_ATTEMPTS,
        SKIP_REASON_CANCELLED,
    ]
    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "cancelled: slot 2" in out
    assert "no attempts left" not in out
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    _call_names = [
        call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list
    ]
    assert _call_names.count("clanRaid_farmRatingReward") == 2
    assert _call_names.count("clanRaid_getInfo") == 2
    assert result.attempts_after == 0
    _assert_battle_calls_no_retry(mock_call)


def test_run_disabled_slot_kept_before_enabled_slot_cancelled(
    mock_client, monkeypatch, capsys
):
    client, mock_call = mock_client
    _register_alice()
    set_asgard_raid_team("Alice", _team(slot=1, enabled=False))
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=5)),
    ]
    monkeypatch.setattr("hw_genie.runner.is_cancelled", lambda: True)

    result = run_asgard_raid(client, account_alias="Alice")
    capsys.readouterr()

    assert [team.status for team in result.teams] == [
        ResponseStatus.SKIPPED,
        ResponseStatus.SKIPPED,
    ]
    assert [team.skip_reason for team in result.teams] == [
        SKIP_REASON_DISABLED,
        SKIP_REASON_CANCELLED,
    ]
    assert result.interrupted is True
    assert result.failed_count == 0
    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "disabled: slot 1" in out
    assert "cancelled: slot 2" in out
    _assert_battle_calls_no_retry(mock_call)


def test_run_cancelled_slot_does_not_record_later_disabled_team(
    mock_client, monkeypatch, capsys
):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, enabled=False))
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=5)),
    ]
    monkeypatch.setattr("hw_genie.runner.is_cancelled", lambda: True)

    result = run_asgard_raid(client, account_alias="Alice")
    capsys.readouterr()

    assert [team.slot for team in result.teams] == [1]
    assert result.teams[0].status == ResponseStatus.SKIPPED
    assert result.teams[0].skip_reason == SKIP_REASON_CANCELLED
    assert result.teams[0].cancelled is True
    assert result.interrupted is True
    assert result.failed_count == 0
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_farmRatingReward") == 2
    assert calls.count("clanRaid_getInfo") == 2
    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "cancelled: slot 1" in out
    assert "disabled" not in out
    _assert_battle_calls_no_retry(mock_call)


def test_run_error_slot_does_not_record_later_disabled_team(
    mock_client, capsys
):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, enabled=False))
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=4)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=4, damage=12)),
    ]

    result = run_asgard_raid(client, account_alias="Alice")
    capsys.readouterr()

    assert [team.slot for team in result.teams] == [1]
    assert result.teams[0].status == ResponseStatus.ERROR
    assert result.error == "slot 1: end not auto-simulated (attempt consumed)"
    assert result.failed_count == 1
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    assert result.attempts_after == 4
    assert result.damage_after == 12
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_farmRatingReward") == 2
    assert calls.count("clanRaid_getInfo") == 3
    assert summarize_asgard_raid([("Alice", (result, None))]) == 1
    out = capsys.readouterr().out
    assert "disabled" not in out
    _assert_battle_calls_no_retry(mock_call)


def test_run_success_with_disabled_team_summary_notes_disabled(
    mock_client, capsys
):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, enabled=False))
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=4, damage=10)),
    ]

    result = run_asgard_raid(client, account_alias="Alice")
    capsys.readouterr()

    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "disabled: slot 2" in out
    _assert_battle_calls_no_retry(mock_call)


def test_run_not_available_skip_then_unresolved_retry_keeps_expected_attempts(
    mock_client,
):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _err("NotAvailable"),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=4, damage=10)),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    assert [team.status for team in result.teams] == [
        ResponseStatus.SKIPPED,
        ResponseStatus.SUCCESS,
    ]
    assert result.teams[0].skip_reason == SKIP_REASON_ALREADY_USED
    assert result.teams[1].damage == 10
    assert result.failed_count == 0
    assert result.attempts_after == 4
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 3
    assert calls.count("clanRaid_endBossBattle") == 2
    assert calls.count("clanRaid_getInfo") == 3
    _assert_battle_calls_no_retry(mock_call)


def test_run_cancelled_before_slot_when_attempts_exhausted_mid_run(
    mock_client, monkeypatch, capsys
):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    responses = iter([
        _ok(_info(attempts=1)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=0, damage=10)),
    ])
    state = {"cancelled": False}

    def fake_call(payload, **kwargs):
        name = payload["calls"][0]["name"]
        response = next(responses)
        if name == "clanRaid_endBossBattle":
            state["cancelled"] = True
        return response

    mock_call.side_effect = fake_call
    monkeypatch.setattr(
        "hw_genie.runner.is_cancelled", lambda: bool(state["cancelled"])
    )

    result = run_asgard_raid(client, account_alias="Alice")

    out = capsys.readouterr().out
    assert "slot 2: skipped (cancelled)" in out
    assert [team.status for team in result.teams] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SKIPPED,
    ]
    assert result.teams[1].skip_reason == SKIP_REASON_CANCELLED
    assert result.teams[1].cancelled is True
    assert result.interrupted is True
    assert result.failed_count == 0
    assert result.attempts_after == 0
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    _call_names = [
        call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list
    ]
    assert _call_names.count("clanRaid_farmRatingReward") == 2
    assert _call_names.count("clanRaid_getInfo") == 2
    _assert_battle_calls_no_retry(mock_call)


def test_run_no_attempts_skip_and_cancel_coexist_in_summary(
    mock_client, monkeypatch, capsys
):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    set_asgard_raid_team("Alice", _team(slot=3, heroes=(37, 42, 4, 56, 16)))
    mock_call.side_effect = [
        _ok(_info(attempts=1)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=0, damage=10)),
    ]
    _patch_cancel_when_skip_result(monkeypatch, SKIP_REASON_NO_ATTEMPTS)

    result = run_asgard_raid(client, account_alias="Alice")
    capsys.readouterr()

    assert [team.status for team in result.teams] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SKIPPED,
        ResponseStatus.SKIPPED,
    ]
    assert [team.skip_reason for team in result.teams] == [
        None,
        SKIP_REASON_NO_ATTEMPTS,
        SKIP_REASON_CANCELLED,
    ]
    assert result.teams[2].cancelled is True
    assert result.interrupted is True
    assert result.failed_count == 0
    assert result.attempts_after == 0
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "no attempts left: slot 2; cancelled: slot 3" in out
    _assert_battle_calls_no_retry(mock_call)


def test_run_retry_start_not_available_is_error(mock_client, capsys):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=5)),
        _err("NotAvailable"),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=5, damage=12)),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    out = capsys.readouterr().out
    assert "retry start NotAvailable" in out
    assert [team.status for team in result.teams] == [ResponseStatus.ERROR]
    assert result.error == (
        "slot 1: end not auto-simulated (retry start NotAvailable)"
    )
    assert result.failed_count == 1
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    assert result.attempts_after == 5
    assert result.damage_after == 12
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 2
    assert calls.count("clanRaid_endBossBattle") == 1
    assert calls.count("clanRaid_farmRatingReward") == 2
    assert calls.count("clanRaid_getInfo") == 3
    _assert_battle_calls_no_retry(mock_call)


def test_run_missing_battle_suffix_uses_latest_successful_start(
    mock_client,
):
    client, mock_call = _setup_single_slot(mock_client)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok({"response": {}}),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=4)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=4)),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    detail = "end not auto-simulated (attempt consumed)"
    assert result.error == f"slot 1: {detail}"
    assert result.teams[0].status == ResponseStatus.ERROR
    assert result.teams[0].error == detail
    assert result.failed_count == 1
    assert result.attempts_after == 4
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 2
    assert calls.count("clanRaid_endBossBattle") == 2
    assert calls.count("clanRaid_getInfo") == 4
    _assert_battle_calls_no_retry(mock_call)


def test_run_retry_consumed_end_uses_observed_attempt_when_refresh_fails(
    mock_client,
):
    client, mock_call = _setup_single_slot(mock_client)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=4)),
        _reward_ok(),
        _reward_ok(),
        _err("NotAvailable"),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.teams[0].status == ResponseStatus.ERROR
    assert result.error == "slot 1: end not auto-simulated (attempt consumed)"
    assert result.failed_count == 1
    assert result.attempts_after == 4
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 2
    assert calls.count("clanRaid_endBossBattle") == 2
    _assert_battle_calls_no_retry(mock_call)


def test_run_records_skipped_when_cancelled_before_first_slot(
    mock_client, monkeypatch, capsys
):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=5)),
    ]
    monkeypatch.setattr("hw_genie.runner.is_cancelled", lambda: True)

    result = run_asgard_raid(client, account_alias="Alice")

    out = capsys.readouterr().out
    assert "cancelled; stopping before slot 1." in out
    assert "slot 1: skipped (cancelled)" in out
    assert [team.status for team in result.teams] == [ResponseStatus.SKIPPED]
    assert len(result.teams) == 1
    assert result.teams[0].slot == 1
    assert result.teams[0].skip_reason == SKIP_REASON_CANCELLED
    assert result.teams[0].cancelled is True
    assert result.interrupted is True
    assert result.failed_count == 0
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert "clanRaid_startBossBattle" not in calls
    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "cancelled: slot 1" in out
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    _call_names = [
        call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list
    ]
    assert _call_names.count("clanRaid_farmRatingReward") == 2
    assert _call_names.count("clanRaid_getInfo") == 2
    assert result.attempts_after == 5
    _assert_battle_calls_no_retry(mock_call)


def test_run_cancelled_before_slot2_keeps_slot1_and_skips_slot2(
    mock_client, monkeypatch, capsys
):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    set_asgard_raid_team("Alice", _team(slot=3, heroes=(37, 42, 4, 56, 16)))
    stub = _patch_claim_reward(monkeypatch)
    responses = iter([
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _ok(_info(attempts=4, damage=10)),
    ])
    state = {"cancelled": False}

    def fake_call(payload, **kwargs):
        name = payload["calls"][0]["name"]
        response = next(responses)
        if name == "clanRaid_endBossBattle":
            state["cancelled"] = True
        return response

    mock_call.side_effect = fake_call
    monkeypatch.setattr(
        "hw_genie.runner.is_cancelled", lambda: bool(state["cancelled"])
    )
    sleep_events, inter_slot_calls = _install_sleep_probe(
        monkeypatch, client, mock_call
    )

    result = run_asgard_raid(client, account_alias="Alice")

    assert [team.status for team in result.teams] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SKIPPED,
    ]
    assert result.teams[0].slot == 1
    assert result.teams[0].damage == 10
    assert result.teams[1].slot == 2
    assert result.teams[1].skip_reason == SKIP_REASON_CANCELLED
    assert result.failed_count == 0
    assert result.attempts_after == 4
    # No inter-slot sleep when cancelled; only the post-loop pre-reward sleep.
    assert client.sleep.call_count == 1
    assert sleep_events == [(3, "clanRaid_endBossBattle")]
    assert inter_slot_calls == []
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 1
    assert calls.count("clanRaid_endBossBattle") == 1
    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "cancelled: slot 2" in out
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    _call_names = [
        call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list
    ]
    assert _call_names.count("clanRaid_getInfo") == 2
    assert stub.call_count == 2
    _assert_battle_calls_no_retry(mock_call)


def test_run_not_available_with_cancel_requested_during_start_is_already_used(
    mock_client, monkeypatch, capsys
):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    stub = _patch_claim_reward(monkeypatch)
    responses = iter([
        _ok(_info(attempts=5)),
        _err("NotAvailable"),
        _ok(_info(attempts=5)),
    ])
    state = {"cancelled": False}

    def fake_call(payload, **kwargs):
        name = payload["calls"][0]["name"]
        response = next(responses)
        if name == "clanRaid_startBossBattle":
            state["cancelled"] = True
        return response

    mock_call.side_effect = fake_call
    monkeypatch.setattr(
        "hw_genie.runner.is_cancelled", lambda: bool(state["cancelled"])
    )
    sleep_events, inter_slot_calls = _install_sleep_probe(
        monkeypatch, client, mock_call
    )

    result = run_asgard_raid(client, account_alias="Alice")

    assert [team.status for team in result.teams] == [
        ResponseStatus.SKIPPED,
        ResponseStatus.SKIPPED,
    ]
    assert [team.skip_reason for team in result.teams] == [
        SKIP_REASON_ALREADY_USED,
        SKIP_REASON_CANCELLED,
    ]
    assert result.error is None
    assert result.all_enabled_not_available is False
    assert result.interrupted is True
    assert client.sleep.call_count == 1
    assert sleep_events == [(2, "clanRaid_startBossBattle")]
    assert inter_slot_calls == []
    out = capsys.readouterr().out
    assert "cancelled; stopping before slot 2" in out
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    _call_names = [
        call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list
    ]
    assert _call_names.count("clanRaid_getInfo") == 2
    assert result.attempts_after == 5
    assert stub.call_count == 2
    _assert_battle_calls_no_retry(mock_call)


def test_run_single_slot_not_available_with_cancel_during_start_is_error(
    mock_client, monkeypatch, capsys
):
    client, mock_call = _setup_single_slot(mock_client)
    stub = _patch_claim_reward(monkeypatch)
    responses = iter([
        _ok(_info(attempts=5)),
        _err("NotAvailable"),
        _ok(_info(attempts=5)),
    ])
    state = {"cancelled": False}

    def fake_call(payload, **kwargs):
        name = payload["calls"][0]["name"]
        response = next(responses)
        if name == "clanRaid_startBossBattle":
            state["cancelled"] = True
        return response

    mock_call.side_effect = fake_call
    monkeypatch.setattr(
        "hw_genie.runner.is_cancelled", lambda: bool(state["cancelled"])
    )

    result = run_asgard_raid(client, account_alias="Alice")

    assert len(result.teams) == 1
    assert result.teams[0].status == ResponseStatus.SKIPPED
    assert result.teams[0].skip_reason == SKIP_REASON_ALREADY_USED
    assert result.teams[0].cancelled is False
    assert result.error == ALL_ENABLED_TEAMS_SKIPPED_ERROR
    assert result.all_enabled_not_available is True
    assert result.interrupted is False
    assert result.failed_count == 0
    assert result.attempts_after == 5
    assert stub.call_count == 2
    assert summarize_asgard_raid([("Alice", (result, None))]) == 1
    summary_out = capsys.readouterr().out
    assert ALL_ENABLED_TEAMS_SKIPPED_ERROR in summary_out
    assert "interrupted" not in summary_out
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_getInfo") == 2
    _assert_battle_calls_no_retry(mock_call)


def test_run_cancel_after_not_available_before_inter_slot_sleep_cancels_next(
    mock_client, monkeypatch, capsys
):
    import hw_genie.commands.asgard_raid as asgard_raid

    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    stub = _patch_claim_reward(monkeypatch)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _err("NotAvailable"),
        _ok(_info(attempts=5)),
    ]
    state = {"cancelled": False}
    real_has_next = asgard_raid._has_next_enabled_start

    def has_next_then_cancel(*args, **kwargs):
        has_next = real_has_next(*args, **kwargs)
        state["cancelled"] = True
        return has_next

    monkeypatch.setattr(
        asgard_raid, "_has_next_enabled_start", has_next_then_cancel
    )
    monkeypatch.setattr(
        "hw_genie.runner.is_cancelled", lambda: bool(state["cancelled"])
    )
    sleep_events, inter_slot_calls = _install_sleep_probe(
        monkeypatch, client, mock_call
    )

    result = run_asgard_raid(client, account_alias="Alice")

    assert [team.status for team in result.teams] == [
        ResponseStatus.SKIPPED,
        ResponseStatus.SKIPPED,
    ]
    assert [team.skip_reason for team in result.teams] == [
        SKIP_REASON_ALREADY_USED,
        SKIP_REASON_CANCELLED,
    ]
    assert result.error is None
    assert result.all_enabled_not_available is False
    assert result.interrupted is True
    assert result.failed_count == 0
    assert result.attempts_after == 5
    assert stub.call_count == 2
    assert client.sleep.call_count == 1
    assert sleep_events == [(2, "clanRaid_startBossBattle")]
    assert inter_slot_calls == []
    out = capsys.readouterr().out
    assert "cancelled; stopping before slot 2" in out
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_getInfo") == 2
    _assert_battle_calls_no_retry(mock_call)


def test_run_single_slot_success_has_single_pre_reward_sleep(
    mock_client, monkeypatch
):
    client, mock_call = _setup_single_slot(mock_client)
    stub = _patch_claim_reward(monkeypatch)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _ok(_info(attempts=4, damage=10)),
    ]
    sleep_events, inter_slot_calls = _install_sleep_probe(
        monkeypatch, client, mock_call
    )

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.teams[0].status == ResponseStatus.SUCCESS
    assert stub.call_count == 2
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    assert result.attempts_after == 4
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_getInfo") == 2
    assert client.sleep.call_count == 1
    assert sleep_events == [(3, "clanRaid_endBossBattle")]
    assert inter_slot_calls == []
    _assert_battle_calls_no_retry(mock_call)


def test_run_single_slot_not_available_skip_has_single_pre_reward_sleep(
    mock_client, monkeypatch
):
    client, mock_call = _setup_single_slot(mock_client)
    stub = _patch_claim_reward(monkeypatch)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _err("NotAvailable"),
        _ok(_info(attempts=5)),
    ]
    sleep_events, inter_slot_calls = _install_sleep_probe(
        monkeypatch, client, mock_call
    )

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.teams[0].status == ResponseStatus.SKIPPED
    assert result.error == ALL_ENABLED_TEAMS_SKIPPED_ERROR
    assert stub.call_count == 2
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    assert result.attempts_after == 5
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_getInfo") == 2
    assert client.sleep.call_count == 1
    assert sleep_events == [(2, "clanRaid_startBossBattle")]
    assert inter_slot_calls == []
    _assert_battle_calls_no_retry(mock_call)


def test_run_not_available_skip_skips_inter_slot_sleep_with_trailing_disabled(
    mock_client, monkeypatch
):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, enabled=False))
    stub = _patch_claim_reward(monkeypatch)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _err("NotAvailable"),
        _ok(_info(attempts=5)),
    ]
    sleep_events, inter_slot_calls = _install_sleep_probe(
        monkeypatch, client, mock_call
    )

    result = run_asgard_raid(client, account_alias="Alice")

    assert [team.status for team in result.teams] == [
        ResponseStatus.SKIPPED,
        ResponseStatus.SKIPPED,
    ]
    assert [team.skip_reason for team in result.teams] == [
        SKIP_REASON_ALREADY_USED,
        SKIP_REASON_DISABLED,
    ]
    assert result.error == ALL_ENABLED_TEAMS_SKIPPED_ERROR
    assert result.attempts_after == 5
    assert stub.call_count == 2
    assert client.sleep.call_count == 1
    assert sleep_events == [(2, "clanRaid_startBossBattle")]
    assert inter_slot_calls == []
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_getInfo") == 2
    _assert_battle_calls_no_retry(mock_call)


def test_run_success_sleep_skipped_when_next_team_disabled(mock_client, monkeypatch):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, enabled=False))
    stub = _patch_claim_reward(monkeypatch)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _ok(_info(attempts=4, damage=10)),
    ]
    sleep_events, inter_slot_calls = _install_sleep_probe(
        monkeypatch, client, mock_call
    )

    result = run_asgard_raid(client, account_alias="Alice")

    assert [team.status for team in result.teams] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SKIPPED,
    ]
    assert sleep_events == [(3, "clanRaid_endBossBattle")]
    assert client.sleep.call_count == 1
    assert inter_slot_calls == []
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    _call_names = [
        call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list
    ]
    assert _call_names.count("clanRaid_getInfo") == 2
    assert result.attempts_after == 4
    assert stub.call_count == 2
    _assert_battle_calls_no_retry(mock_call)


def test_run_success_sleep_skipped_when_next_team_has_no_attempts(
    mock_client, monkeypatch
):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    stub = _patch_claim_reward(monkeypatch)
    mock_call.side_effect = [
        _ok(_info(attempts=1)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _ok(_info(attempts=0, damage=10)),
    ]
    sleep_events, inter_slot_calls = _install_sleep_probe(
        monkeypatch, client, mock_call
    )

    result = run_asgard_raid(client, account_alias="Alice")

    assert [team.status for team in result.teams] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SKIPPED,
    ]
    assert result.teams[1].skip_reason == SKIP_REASON_NO_ATTEMPTS
    assert sleep_events == [(3, "clanRaid_endBossBattle")]
    assert client.sleep.call_count == 1
    assert inter_slot_calls == []
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    _call_names = [
        call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list
    ]
    assert _call_names.count("clanRaid_getInfo") == 2
    assert result.attempts_after == 0
    assert stub.call_count == 2
    _assert_battle_calls_no_retry(mock_call)


def test_run_success_sleep_added_when_next_team_enabled(mock_client, monkeypatch):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    stub = _patch_claim_reward(monkeypatch)
    mock_call.side_effect = [
        _ok(_info(attempts=2)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _ok(_start_detail()),
        _ok(_end_detail(20)),
        _ok(_info(attempts=0, damage=30)),
    ]
    sleep_events, _ = _install_sleep_probe(
        monkeypatch, client, mock_call
    )

    result = run_asgard_raid(client, account_alias="Alice")

    assert [team.status for team in result.teams] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    assert sleep_events == [
        (3, "clanRaid_endBossBattle"),
        (5, "clanRaid_endBossBattle"),
    ]
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    _call_names = [
        call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list
    ]
    assert _call_names.count("clanRaid_getInfo") == 2
    assert result.attempts_after == 0
    assert stub.call_count == 2
    _assert_battle_calls_no_retry(mock_call)


def test_run_success_sleep_added_when_disabled_then_enabled(mock_client, monkeypatch):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, enabled=False))
    set_asgard_raid_team(
        "Alice", _team(slot=3, heroes=(13, 46, 40, 64, 29))
    )
    stub = _patch_claim_reward(monkeypatch)
    mock_call.side_effect = [
        _ok(_info(attempts=2)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _ok(_start_detail()),
        _ok(_end_detail(20)),
        _ok(_info(attempts=0, damage=30)),
    ]
    sleep_events, _ = _install_sleep_probe(
        monkeypatch, client, mock_call
    )

    result = run_asgard_raid(client, account_alias="Alice")

    assert [team.status for team in result.teams] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SKIPPED,
        ResponseStatus.SUCCESS,
    ]
    assert sleep_events == [
        (3, "clanRaid_endBossBattle"),
        (5, "clanRaid_endBossBattle"),
    ]
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    _call_names = [
        call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list
    ]
    assert _call_names.count("clanRaid_getInfo") == 2
    assert result.attempts_after == 0
    assert stub.call_count == 2
    _assert_battle_calls_no_retry(mock_call)


def test_run_not_available_sleep_added_when_disabled_then_enabled(
    mock_client, monkeypatch
):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, enabled=False))
    set_asgard_raid_team(
        "Alice", _team(slot=3, heroes=(13, 46, 40, 64, 29))
    )
    stub = _patch_claim_reward(monkeypatch)
    mock_call.side_effect = [
        _ok(_info(attempts=2)),
        _err("NotAvailable"),
        _ok(_start_detail()),
        _ok(_end_detail(20)),
        _ok(_info(attempts=1, damage=20)),
    ]
    sleep_events, _ = _install_sleep_probe(
        monkeypatch, client, mock_call
    )

    result = run_asgard_raid(client, account_alias="Alice")

    assert [team.status for team in result.teams] == [
        ResponseStatus.SKIPPED,
        ResponseStatus.SKIPPED,
        ResponseStatus.SUCCESS,
    ]
    assert result.teams[0].skip_reason == SKIP_REASON_ALREADY_USED
    assert result.teams[1].skip_reason == SKIP_REASON_DISABLED
    assert sleep_events == [
        (2, "clanRaid_startBossBattle"),
        (4, "clanRaid_endBossBattle"),
    ]
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    _call_names = [
        call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list
    ]
    assert _call_names.count("clanRaid_getInfo") == 2
    assert result.attempts_after == 1
    assert stub.call_count == 2
    _assert_battle_calls_no_retry(mock_call)


def test_run_not_available_sleep_added_when_attempts_unknown(
    mock_client, monkeypatch
):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    initial = _info(attempts=5)
    del initial["response"]["bossAttempts"]
    stub = _patch_claim_reward(monkeypatch)
    mock_call.side_effect = [
        _ok(initial),
        _err("NotAvailable"),
        _ok(_start_detail()),
        _ok(_end_detail(20)),
        _ok(_info(attempts=4, damage=20)),
    ]
    sleep_events, _ = _install_sleep_probe(
        monkeypatch, client, mock_call
    )

    result = run_asgard_raid(client, account_alias="Alice")

    assert [team.status for team in result.teams] == [
        ResponseStatus.SKIPPED,
        ResponseStatus.SUCCESS,
    ]
    assert result.teams[0].skip_reason == SKIP_REASON_ALREADY_USED
    assert result.attempts_before is None
    assert result.attempts_after == 4
    assert sleep_events == [
        (2, "clanRaid_startBossBattle"),
        (4, "clanRaid_endBossBattle"),
    ]
    assert stub.call_count == 2
    _assert_battle_calls_no_retry(mock_call)


def test_run_success_with_attempts_unknown_sleeps_between_slots(
    mock_client, monkeypatch
):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    initial = _info(attempts=5)
    del initial["response"]["bossAttempts"]
    stub = _patch_claim_reward(monkeypatch)
    mock_call.side_effect = [
        _ok(initial),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _ok(_start_detail()),
        _ok(_end_detail(20)),
        _ok(_info(attempts=4, damage=30)),
    ]
    sleep_events, _ = _install_sleep_probe(
        monkeypatch, client, mock_call
    )

    result = run_asgard_raid(client, account_alias="Alice")

    assert [team.status for team in result.teams] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    assert result.total_damage == 30
    assert result.attempts_before is None
    assert result.attempts_after == 4
    assert client.sleep.call_count == 2
    assert sleep_events == [
        (3, "clanRaid_endBossBattle"),
        (5, "clanRaid_endBossBattle"),
    ]
    assert stub.call_count == 2
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 2
    assert calls.count("clanRaid_endBossBattle") == 2
    _assert_battle_calls_no_retry(mock_call)


def test_run_retry_success_then_next_slot_has_three_sleeps(
    mock_client, monkeypatch
):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    stub = _patch_claim_reward(monkeypatch)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _ok(_start_detail()),
        _ok(_end_detail(20)),
        _ok(_info(attempts=3, damage=30)),
    ]
    sleep_events, _ = _install_sleep_probe(
        monkeypatch, client, mock_call
    )

    result = run_asgard_raid(client, account_alias="Alice")

    assert [team.status for team in result.teams] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    assert result.total_damage == 30
    assert result.attempts_after == 3
    assert client.sleep.call_count == 3
    assert sleep_events == [
        (3, "clanRaid_endBossBattle"),
        (6, "clanRaid_endBossBattle"),
        (8, "clanRaid_endBossBattle"),
    ]
    assert stub.call_count == 2
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 3
    assert calls.count("clanRaid_endBossBattle") == 3
    _assert_battle_calls_no_retry(mock_call)


def test_run_slot_private_not_available_skips_sleep_when_attempts_exhausted(
    mock_client,
):
    """Private helper contract; public path is covered by run-level tests."""
    import hw_genie.commands.asgard_raid as asgard_raid

    client, mock_call = mock_client
    _register_alice()
    team = _team(slot=1)
    next_team = _team(slot=2, heroes=(13, 46, 40, 64, 29))
    result = AsgardRaidRunResult(
        boss="maestro", dry_run=False, attempts_before=0
    )
    mock_call.side_effect = [_err("NotAvailable")]
    client.sleep = MagicMock()

    team_result, spent, stop = asgard_raid._run_slot(
        client,
        team,
        result,
        teams=[team, next_team],
        team_index=0,
        expected_attempts=0,
        spent_attempts=0,
    )

    assert team_result.status == ResponseStatus.SKIPPED
    assert team_result.skip_reason == SKIP_REASON_ALREADY_USED
    assert spent == 0
    assert stop is False
    assert client.sleep.call_count == 0
    _assert_battle_calls_no_retry(mock_call)


def test_run_cancelled_during_inter_slot_sleep_marks_next_slot_cancelled(
    mock_client, monkeypatch
):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    stub = _patch_claim_reward(monkeypatch)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _ok(_info(attempts=4, damage=10)),
    ]
    _patch_cancel_after_next_start_sleep(monkeypatch, client)

    result = run_asgard_raid(client, account_alias="Alice")

    assert [team.status for team in result.teams] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SKIPPED,
    ]
    assert result.teams[1].skip_reason == SKIP_REASON_CANCELLED
    assert result.teams[1].cancelled is True
    assert result.interrupted is True
    assert result.failed_count == 0
    assert result.error is None
    assert result.attempts_after == 4
    assert client.sleep.call_count == 2  # inter-slot wait completes + post-loop
    assert stub.call_count == 2
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 1
    assert calls.count("clanRaid_endBossBattle") == 1
    _assert_battle_calls_no_retry(mock_call)


def test_run_inter_slot_cancel_after_success_with_disabled_then_enabled(
    mock_client, monkeypatch, capsys
):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, enabled=False))
    set_asgard_raid_team("Alice", _team(slot=3, heroes=(13, 46, 40, 64, 29)))
    stub = _patch_claim_reward(monkeypatch)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _ok(_info(attempts=4, damage=10)),
    ]
    _patch_cancel_after_next_start_sleep(monkeypatch, client)

    result = run_asgard_raid(client, account_alias="Alice")
    capsys.readouterr()

    assert [team.status for team in result.teams] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SKIPPED,
        ResponseStatus.SKIPPED,
    ]
    assert [team.skip_reason for team in result.teams] == [
        None,
        SKIP_REASON_DISABLED,
        SKIP_REASON_CANCELLED,
    ]
    assert result.teams[1].cancelled is False
    assert result.teams[2].cancelled is True
    assert result.interrupted is True
    assert result.failed_count == 0
    assert result.error is None
    assert result.attempts_after == 4
    assert client.sleep.call_count == 2
    assert stub.call_count == 2
    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "disabled: slot 2; cancelled: slot 3" in out
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 1
    assert calls.count("clanRaid_endBossBattle") == 1
    _assert_battle_calls_no_retry(mock_call)


def test_run_cancelled_during_not_available_inter_slot_sleep_cancels_next(
    mock_client, monkeypatch
):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    stub = _patch_claim_reward(monkeypatch)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _err("NotAvailable"),
        _ok(_info(attempts=5)),
    ]
    _patch_cancel_after_next_start_sleep(monkeypatch, client)

    result = run_asgard_raid(client, account_alias="Alice")

    assert [team.status for team in result.teams] == [
        ResponseStatus.SKIPPED,
        ResponseStatus.SKIPPED,
    ]
    assert [team.skip_reason for team in result.teams] == [
        SKIP_REASON_ALREADY_USED,
        SKIP_REASON_CANCELLED,
    ]
    assert result.teams[1].cancelled is True
    assert result.interrupted is True
    assert result.failed_count == 0
    assert result.error is None
    assert result.attempts_after == 5
    assert client.sleep.call_count == 2  # inter-slot wait completes + post-loop
    assert stub.call_count == 2
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 1
    assert calls.count("clanRaid_endBossBattle") == 0
    assert calls.count("clanRaid_getInfo") == 2
    _assert_battle_calls_no_retry(mock_call)


def test_run_missing_battle_with_verification_sleep_cancel_appends_suffix(
    mock_client, monkeypatch
):
    client, mock_call = _setup_single_slot(mock_client)
    stub = _patch_claim_reward(monkeypatch)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok({"response": {}}),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=5)),
    ]
    _patch_cancel_on_verification_sleep(monkeypatch, client)

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.error == (
        "slot 1: cancelled after unresolved end; start response missing battle"
    )
    assert result.teams[0].error == (
        "cancelled after unresolved end; start response missing battle"
    )
    assert result.teams[0].cancelled is True
    assert result.interrupted is True
    assert result.failed_count == 1
    assert result.attempts_after == 5
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 1
    assert calls.count("clanRaid_endBossBattle") == 1
    assert calls.count("clanRaid_getInfo") == 2
    assert stub.call_count == 2
    assert client.sleep.call_count == 2
    _assert_battle_calls_no_retry(mock_call)


def test_run_missing_battle_cancel_after_verification_rpc_result_appends_suffix(
    mock_client, monkeypatch
):
    import hw_genie.commands.asgard_raid as asgard_raid

    client, mock_call = _setup_single_slot(mock_client)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok({"response": {}}),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=5)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=5)),
    ]
    state = {"cancelled": False}
    real_fetch = asgard_raid._fetch_boss_attempts

    def fetch_then_cancel(target_client, *, slot):
        info = real_fetch(target_client, slot=slot)
        state["cancelled"] = True
        return info

    monkeypatch.setattr(asgard_raid, "_fetch_boss_attempts", fetch_then_cancel)
    monkeypatch.setattr(
        "hw_genie.runner.is_cancelled", lambda: bool(state["cancelled"])
    )

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.error == (
        "slot 1: cancelled after unresolved end; start response missing battle"
    )
    assert result.teams[0].error == (
        "cancelled after unresolved end; start response missing battle"
    )
    assert result.teams[0].cancelled is True
    assert result.interrupted is True
    assert result.failed_count == 1
    assert result.attempts_after == 5
    _assert_battle_calls_no_retry(mock_call)


@pytest.mark.parametrize(
    ("attempts_now", "expected_error"),
    [
        (
            4,
            "slot 1: cancelled after unresolved end (attempt consumed)",
        ),
        (5, "slot 1: cancelled after unresolved end"),
        (
            6,
            "slot 1: cancelled after unresolved end "
            "(bossAttempts=6, expected=5)",
        ),
    ],
)
def test_run_records_cancel_after_verification_rpc_result_before_retry_decision(
    mock_client, monkeypatch, capsys, attempts_now, expected_error
):
    import hw_genie.commands.asgard_raid as asgard_raid

    client, mock_call = _setup_single_slot(mock_client)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=attempts_now)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=attempts_now, damage=12)),
    ]
    state = {"cancelled": False}
    real_fetch = asgard_raid._fetch_boss_attempts

    def fetch_then_cancel(target_client, *, slot):
        info = real_fetch(target_client, slot=slot)
        state["cancelled"] = True
        return info

    monkeypatch.setattr(asgard_raid, "_fetch_boss_attempts", fetch_then_cancel)
    monkeypatch.setattr(
        "hw_genie.runner.is_cancelled", lambda: bool(state["cancelled"])
    )

    result = run_asgard_raid(client, account_alias="Alice")

    out = capsys.readouterr().out
    assert "cancelled; stopping after unresolved slot 1." in out
    assert "retrying (" not in out
    assert [team.status for team in result.teams] == [ResponseStatus.ERROR]
    assert result.teams[0].error == expected_error.removeprefix("slot 1: ")
    assert result.teams[0].cancelled is True
    assert result.interrupted is True
    assert result.error == expected_error
    assert result.failed_count == 1
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    assert result.attempts_after == attempts_now
    assert result.damage_after == 12
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 1
    assert calls.count("clanRaid_endBossBattle") == 1
    assert calls.count("clanRaid_farmRatingReward") == 2
    assert calls.count("clanRaid_getInfo") == 3
    _assert_battle_calls_no_retry(mock_call)


@pytest.mark.parametrize(
    (
        "responses_factory",
        "detail",
        "attempts_before",
        "attempts_after",
        "damage_after",
        "start_count",
        "end_count",
        "get_info_count",
    ),
    [
        (
            lambda: [
                _ok(_info(attempts=5)),
                _ok(_start_detail()),
                _ok(_end_detail(0, "", after_invalid=False)),
                _ok(_info(attempts=4)),
                _reward_ok(),
                _reward_ok(),
                _err("NotAvailable"),
            ],
            "cancelled after unresolved end (attempt consumed)",
            5,
            4,
            None,
            1,
            1,
            3,
        ),
        (
            lambda: [
                _ok(_info_missing_attempts(attempts=5)),
                _ok(_start_detail()),
                _ok(_end_detail(0, "", after_invalid=False)),
                _reward_ok(),
                _reward_ok(),
                _ok(_info(attempts=3, damage=7)),
            ],
            "cancelled after unresolved end (bossAttempts before run unknown)",
            None,
            3,
            7,
            1,
            1,
            2,
        ),
        (
            lambda: [
                _ok(_info(attempts=5)),
                _ok(_start_detail()),
                _ok(_end_detail(0, "", after_invalid=False)),
                _ok(_info(attempts=5)),
                _ok(_start_detail()),
                _ok(_end_detail(0, "", after_invalid=False)),
                _ok(_info(attempts=5)),
                _ok(_start_detail()),
                _ok(_end_detail(0, "", after_invalid=False)),
                _ok(_info(attempts=5)),
                _reward_ok(),
                _reward_ok(),
                _ok(_info(attempts=5)),
            ],
            "cancelled after unresolved end (retries exhausted)",
            5,
            5,
            None,
            3,
            3,
            5,
        ),
        (
            lambda: [
                _ok(_info(attempts=5)),
                _ok(_start_detail()),
                _ok(_end_detail(0, "", after_invalid=False)),
                _err("NotAvailable"),
                _reward_ok(),
                _reward_ok(),
                _ok(_info(attempts=5)),
            ],
            "cancelled after unresolved end (bossAttempts could not be verified)",
            5,
            5,
            None,
            1,
            1,
            3,
        ),
        (
            lambda: [
                _ok(_info(attempts=5)),
                _ok(_start_detail()),
                _ok(_end_detail(0, "", after_invalid=False)),
                _ok(_info(attempts=6)),
                _reward_ok(),
                _reward_ok(),
                _ok(_info(attempts=6)),
            ],
            "cancelled after unresolved end (bossAttempts=6, expected=5)",
            5,
            6,
            None,
            1,
            1,
            3,
        ),
        (
            lambda: [
                _ok(_info(attempts=5)),
                _ok({"response": {}}),
                _ok(_end_detail(0, "", after_invalid=False)),
                _ok(_info(attempts=4)),
                _reward_ok(),
                _reward_ok(),
                _ok(_info(attempts=4)),
            ],
            "cancelled after unresolved end (attempt consumed); "
            "start response missing battle",
            5,
            4,
            None,
            1,
            1,
            3,
        ),
    ],
)
def test_run_terminal_cancellations_include_detail(
    single_slot,
    monkeypatch,
    responses_factory,
    detail,
    attempts_before,
    attempts_after,
    damage_after,
    start_count,
    end_count,
    get_info_count,
):
    client, mock_call = single_slot
    mock_call.side_effect = responses_factory()
    _patch_cancel_on_terminal_check(monkeypatch)

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.error == f"slot 1: {detail}"
    assert result.teams[0].error == detail
    assert result.teams[0].cancelled is True
    assert result.interrupted is True
    assert result.failed_count == 1
    if attempts_before is None:
        assert result.attempts_before is None
    else:
        assert result.attempts_before == attempts_before
    assert result.attempts_after == attempts_after
    if damage_after is not None:
        assert result.damage_after == damage_after
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == start_count
    assert calls.count("clanRaid_endBossBattle") == end_count
    assert calls.count("clanRaid_farmRatingReward") == 2
    assert calls.count("clanRaid_getInfo") == get_info_count
    _assert_battle_calls_no_retry(mock_call)


@pytest.mark.parametrize("retry", [False, True])
def test_run_end_failure_with_cancel_requested_is_not_interrupted(
    single_slot, monkeypatch, retry
):
    from hw_genie.main import _build_run_log_summary

    client, mock_call = single_slot
    stub = _patch_claim_reward(monkeypatch)
    if retry:
        responses = iter([
            _ok(_info(attempts=5)),
            _ok(_start_detail()),
            _ok(_end_detail(0, "", after_invalid=False)),
            _ok(_info(attempts=5)),
            _ok(_start_detail()),
            _err("Invalid battle"),
            _ok(_info(attempts=5)),
        ])
    else:
        responses = iter([
            _ok(_info(attempts=5)),
            _ok(_start_detail()),
            _err("Invalid battle"),
            _ok(_info(attempts=5)),
        ])
    state = {"cancelled": False, "start_calls": 0}

    def fake_call(payload, **kwargs):
        name = payload["calls"][0]["name"]
        response = next(responses)
        if name == "clanRaid_startBossBattle":
            state["start_calls"] += 1
            if not retry or state["start_calls"] == 2:
                state["cancelled"] = True
        return response

    mock_call.side_effect = fake_call
    monkeypatch.setattr(
        "hw_genie.runner.is_cancelled", lambda: bool(state["cancelled"])
    )

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.error == "end failed for slot 1: Invalid battle"
    assert result.teams[0].status == ResponseStatus.ERROR
    assert result.teams[0].error == "end failed: Invalid battle"
    assert result.teams[0].cancelled is False
    assert result.interrupted is False
    assert result.failed_count == 1
    assert result.attempts_after == 5
    assert stub.call_count == 2
    entries, summary = _build_run_log_summary("asgard-raid", {"a": (result, None)})
    assert entries == [
        {
            "account": "a",
            "ok": False,
            "error": "end failed for slot 1: Invalid battle",
            "interrupted": False,
        }
    ]
    assert summary == (
        "1 account(s) failed: a (end failed for slot 1: Invalid battle)"
    )
    _assert_battle_calls_no_retry(mock_call)


@pytest.mark.parametrize(
    ("error_name", "expected_error", "expected_status"),
    [
        (
            "InvalidTeam",
            "start failed for slot 1: InvalidTeam",
            ResponseStatus.ERROR,
        ),
        (
            "NotAvailable",
            ALL_ENABLED_TEAMS_SKIPPED_ERROR,
            ResponseStatus.SKIPPED,
        ),
    ],
)
def test_run_initial_start_failure_ignores_cancel_request(
    mock_client, monkeypatch, error_name, expected_error, expected_status
):
    from hw_genie.main import _build_run_log_summary

    client, mock_call = _setup_single_slot(mock_client)
    stub = _patch_claim_reward(monkeypatch)
    responses = iter([
        _ok(_info(attempts=5)),
        _err(error_name),
        _ok(_info(attempts=5)),
    ])
    state = {"cancelled": False}

    def fake_call(payload, **kwargs):
        name = payload["calls"][0]["name"]
        response = next(responses)
        if name == "clanRaid_startBossBattle":
            state["cancelled"] = True
        return response

    mock_call.side_effect = fake_call
    monkeypatch.setattr(
        "hw_genie.runner.is_cancelled", lambda: bool(state["cancelled"])
    )

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.error == expected_error
    assert result.teams[0].status == expected_status
    assert result.teams[0].cancelled is False
    assert result.interrupted is False
    assert result.attempts_after == 5
    assert stub.call_count == 2
    if error_name == "InvalidTeam":
        assert result.teams[0].error == "start failed: InvalidTeam"
        assert result.failed_count == 1
    else:
        assert result.teams[0].skip_reason == SKIP_REASON_ALREADY_USED
        assert result.failed_count == 0
        assert result.all_enabled_not_available is True
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 1
    assert calls.count("clanRaid_endBossBattle") == 0
    assert calls.count("clanRaid_getInfo") == 2
    entries, summary = _build_run_log_summary("asgard-raid", {"a": (result, None)})
    assert entries == [
        {
            "account": "a",
            "ok": False,
            "error": expected_error,
            "interrupted": False,
        }
    ]
    assert summary == f"1 account(s) failed: a ({expected_error})"
    _assert_battle_calls_no_retry(mock_call)


@pytest.mark.parametrize(
    ("error_name", "expected_detail"),
    [
        ("NotAvailable", "retry start NotAvailable"),
        ("InvalidTeam", "retry start failed: InvalidTeam"),
    ],
)
def test_run_retry_start_error_with_cancel_requested_not_interrupted(
    mock_client, monkeypatch, error_name, expected_detail
):
    from hw_genie.main import _build_run_log_summary

    client, mock_call = _setup_single_slot(mock_client)
    stub = _patch_claim_reward(monkeypatch)
    responses = iter([
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=5)),
        _err(error_name),
        _ok(_info(attempts=5)),
    ])
    state = _patch_cancel_on_retry_start(monkeypatch)

    def fake_call(payload, **kwargs):
        name = payload["calls"][0]["name"]
        response = next(responses)
        if name == "clanRaid_startBossBattle" and state["next_start_is_retry"]:
            state["next_start_is_retry"] = False
            state["cancelled"] = True
        return response

    mock_call.side_effect = fake_call

    result = run_asgard_raid(client, account_alias="Alice")

    detail = f"end not auto-simulated ({expected_detail})"
    expected_error = f"slot 1: {detail}"
    assert result.error == expected_error
    assert result.teams[0].status == ResponseStatus.ERROR
    assert result.teams[0].error == detail
    assert result.teams[0].cancelled is False
    assert result.interrupted is False
    assert result.failed_count == 1
    assert result.attempts_after == 5
    assert stub.call_count == 2
    entries, summary = _build_run_log_summary("asgard-raid", {"a": (result, None)})
    assert entries == [
        {
            "account": "a",
            "ok": False,
            "error": expected_error,
            "interrupted": False,
        }
    ]
    assert summary == f"1 account(s) failed: a ({expected_error})"
    _assert_battle_calls_no_retry(mock_call)


def test_run_retries_exhausted_cancel_after_final_verification_rpc(
    mock_client, monkeypatch
):
    client, mock_call = _setup_single_slot(mock_client)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=5)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=5, damage=12)),
    ]
    _patch_cancel_on_final_verification_fetch(monkeypatch)

    result = run_asgard_raid(client, account_alias="Alice")

    detail = "cancelled after unresolved end (retries exhausted)"
    assert result.error == f"slot 1: {detail}"
    assert result.teams[0].error == detail
    assert result.teams[0].cancelled is True
    assert result.interrupted is True
    assert result.failed_count == 1
    assert result.attempts_after == 5
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 3
    assert calls.count("clanRaid_endBossBattle") == 3
    assert calls.count("clanRaid_farmRatingReward") == 2
    assert calls.count("clanRaid_getInfo") == 5
    _assert_battle_calls_no_retry(mock_call)


def test_run_verification_rpc_failure_with_cancel_returns_cancelled(
    mock_client, monkeypatch
):
    import hw_genie.commands.asgard_raid as asgard_raid

    client, mock_call = _setup_single_slot(mock_client)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _err("NotAvailable"),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=5)),
    ]
    state = {"cancelled": False}
    real_fetch = asgard_raid._fetch_boss_attempts

    def fetch_fail_then_cancel(target_client, *, slot):
        info = real_fetch(target_client, slot=slot)
        state["cancelled"] = True
        return info

    monkeypatch.setattr(
        asgard_raid, "_fetch_boss_attempts", fetch_fail_then_cancel
    )
    monkeypatch.setattr(
        "hw_genie.runner.is_cancelled", lambda: bool(state["cancelled"])
    )

    result = run_asgard_raid(client, account_alias="Alice")

    detail = (
        "cancelled after unresolved end "
        "(bossAttempts could not be verified)"
    )
    assert result.error == f"slot 1: {detail}"
    assert result.teams[0].error == detail
    assert result.teams[0].cancelled is True
    assert result.interrupted is True
    assert result.failed_count == 1
    assert result.attempts_after == 5
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 1
    assert calls.count("clanRaid_endBossBattle") == 1
    assert calls.count("clanRaid_farmRatingReward") == 2
    assert calls.count("clanRaid_getInfo") == 3
    _assert_battle_calls_no_retry(mock_call)


def test_run_missing_battle_suffix_when_attempts_before_run_unknown(
    mock_client, monkeypatch
):
    client, mock_call = _setup_single_slot(mock_client)
    initial = _info(attempts=5)
    del initial["response"]["bossAttempts"]
    stub = _patch_claim_reward(monkeypatch)
    mock_call.side_effect = [
        _ok(initial),
        _ok({"response": {}}),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=5)),
    ]
    sleep_events, inter_slot_calls = _install_sleep_probe(
        monkeypatch, client, mock_call
    )

    result = run_asgard_raid(client, account_alias="Alice")

    detail = (
        "end not auto-simulated "
        "(bossAttempts before run unknown; start response missing battle)"
    )
    assert result.error == f"slot 1: {detail}"
    assert result.teams[0].status == ResponseStatus.ERROR
    assert result.teams[0].error == detail
    assert result.failed_count == 1
    assert result.attempts_after == 5
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 1
    assert calls.count("clanRaid_endBossBattle") == 1
    assert calls.count("clanRaid_getInfo") == 2
    assert stub.call_count == 2
    assert client.sleep.call_count == 1
    assert sleep_events == [(3, "clanRaid_endBossBattle")]
    assert inter_slot_calls == []
    _assert_battle_calls_no_retry(mock_call)


def test_run_no_teams_with_cancel_does_not_mark_interrupted(mock_client, monkeypatch):
    client, mock_call = mock_client
    _register_alice()
    stub = _patch_claim_reward(monkeypatch)
    mock_call.side_effect = [_ok(_info(attempts=5)), _ok(_info(attempts=5))]
    sleep_events, inter_slot_calls = _install_sleep_probe(
        monkeypatch, client, mock_call
    )
    monkeypatch.setattr("hw_genie.runner.is_cancelled", lambda: True)

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.teams == []
    assert result.interrupted is False
    assert result.failed_count == 0
    assert result.error is None
    assert [r.status for r in result.rewards] == [ResponseStatus.SUCCESS] * 2
    assert stub.call_count == 2
    assert client.sleep.call_count == 1
    assert sleep_events == [(1, "clanRaid_getInfo")]
    assert inter_slot_calls == []
    _assert_battle_calls_no_retry(mock_call)


def test_run_all_disabled_with_cancel_does_not_mark_interrupted(
    mock_client, monkeypatch
):
    client, mock_call = mock_client
    _register_alice()
    set_asgard_raid_team("Alice", _team(slot=1, enabled=False))
    stub = _patch_claim_reward(monkeypatch)
    mock_call.side_effect = [_ok(_info(attempts=5)), _ok(_info(attempts=5))]
    sleep_events, inter_slot_calls = _install_sleep_probe(
        monkeypatch, client, mock_call
    )
    monkeypatch.setattr("hw_genie.runner.is_cancelled", lambda: True)

    result = run_asgard_raid(client, account_alias="Alice")

    assert [team.status for team in result.teams] == [ResponseStatus.SKIPPED]
    assert result.teams[0].skip_reason == SKIP_REASON_DISABLED
    assert result.teams[0].cancelled is False
    assert result.interrupted is False
    assert result.failed_count == 0
    assert [r.status for r in result.rewards] == [ResponseStatus.SUCCESS] * 2
    assert stub.call_count == 2
    assert client.sleep.call_count == 1
    assert sleep_events == [(1, "clanRaid_getInfo")]
    assert inter_slot_calls == []
    _assert_battle_calls_no_retry(mock_call)


def test_run_cancel_during_initial_get_info_cancels_first_enabled_slot(
    mock_client, monkeypatch
):
    import hw_genie.commands.asgard_raid as asgard_raid

    client, mock_call = mock_client
    _register_alice()
    set_asgard_raid_team("Alice", _team(slot=1, enabled=False))
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=5)),
    ]
    state = {"cancelled": False}
    real_fetch = asgard_raid.fetch_clan_raid_info

    def fetch_then_cancel(target_client):
        info = real_fetch(target_client)
        state["cancelled"] = True
        return info

    monkeypatch.setattr(asgard_raid, "fetch_clan_raid_info", fetch_then_cancel)
    monkeypatch.setattr(
        "hw_genie.runner.is_cancelled", lambda: bool(state["cancelled"])
    )

    result = run_asgard_raid(client, account_alias="Alice")

    assert [team.status for team in result.teams] == [
        ResponseStatus.SKIPPED,
        ResponseStatus.SKIPPED,
    ]
    assert result.teams[0].skip_reason == SKIP_REASON_DISABLED
    assert result.teams[1].slot == 2
    assert result.teams[1].skip_reason == SKIP_REASON_CANCELLED
    assert result.interrupted is True
    assert result.failed_count == 0
    assert result.error is None
    assert result.attempts_after == 5
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_getInfo") == 2
    _assert_battle_calls_no_retry(mock_call)


def test_run_sends_end_when_cancelled_during_start_and_skips_next_slot(
    mock_client, monkeypatch, capsys
):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    _patch_claim_reward(monkeypatch)
    responses = iter([
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _ok(_info(attempts=4, damage=10)),
    ])
    state = {"cancelled": False}

    def fake_call(payload, **kwargs):
        name = payload["calls"][0]["name"]
        response = next(responses)
        if name == "clanRaid_startBossBattle":
            state["cancelled"] = True
        return response

    mock_call.side_effect = fake_call
    monkeypatch.setattr(
        "hw_genie.runner.is_cancelled", lambda: bool(state["cancelled"])
    )

    result = run_asgard_raid(client, account_alias="Alice")

    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 1
    assert calls.count("clanRaid_endBossBattle") == 1
    assert [team.status for team in result.teams] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SKIPPED,
    ]
    assert result.teams[0].damage == 10
    assert result.teams[1].slot == 2
    assert result.teams[1].skip_reason == SKIP_REASON_CANCELLED
    assert result.interrupted is True
    out = capsys.readouterr().out
    assert "cancelled; stopping before slot 2." in out
    _assert_battle_calls_no_retry(mock_call)


def test_run_cancel_during_start_with_unresolved_end_stops_without_verify(
    mock_client, monkeypatch
):
    client, mock_call = _setup_single_slot(mock_client)
    stub = _patch_claim_reward(monkeypatch)
    responses = iter([
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=5)),
    ])
    state = {"cancelled": False}

    def fake_call(payload, **kwargs):
        name = payload["calls"][0]["name"]
        response = next(responses)
        if name == "clanRaid_startBossBattle":
            state["cancelled"] = True
        return response

    mock_call.side_effect = fake_call
    monkeypatch.setattr(
        "hw_genie.runner.is_cancelled", lambda: bool(state["cancelled"])
    )
    sleep_events, inter_slot_calls = _install_sleep_probe(
        monkeypatch, client, mock_call
    )

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.error == "slot 1: cancelled after unresolved end"
    assert result.teams[0].error == "cancelled after unresolved end"
    assert result.teams[0].cancelled is True
    assert result.interrupted is True
    assert result.failed_count == 1
    assert result.attempts_after == 5
    assert client.sleep.call_count == 1
    assert sleep_events == [(3, "clanRaid_endBossBattle")]
    assert inter_slot_calls == []
    assert stub.call_count == 2
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 1
    assert calls.count("clanRaid_endBossBattle") == 1
    assert calls.count("clanRaid_getInfo") == 2
    _assert_battle_calls_no_retry(mock_call)


def test_run_sends_end_when_cancelled_during_retry_start(
    mock_client, monkeypatch
):
    client, mock_call = _setup_single_slot(mock_client)
    stub = _patch_claim_reward(monkeypatch)
    responses = iter([
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _ok(_info(attempts=4, damage=10)),
    ])
    state = _patch_cancel_on_retry_start(monkeypatch)

    def fake_call(payload, **kwargs):
        name = payload["calls"][0]["name"]
        response = next(responses)
        if name == "clanRaid_startBossBattle" and state["next_start_is_retry"]:
            state["next_start_is_retry"] = False
            state["cancelled"] = True
        return response

    mock_call.side_effect = fake_call

    result = run_asgard_raid(client, account_alias="Alice")

    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 2
    assert calls.count("clanRaid_endBossBattle") == 2
    assert result.teams[0].status == ResponseStatus.SUCCESS
    assert result.teams[0].damage == 10
    assert result.teams[0].cancelled is False
    assert result.interrupted is False
    assert result.error is None
    assert result.failed_count == 0
    assert result.attempts_after == 4
    assert stub.call_count == 2
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    _assert_battle_calls_no_retry(mock_call)


def test_run_cancel_during_retry_start_with_unresolved_end_returns_error(
    mock_client, monkeypatch
):
    client, mock_call = _setup_single_slot(mock_client)
    stub = _patch_claim_reward(monkeypatch)
    responses = iter([
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=5)),
    ])
    state = _patch_cancel_on_retry_start(monkeypatch)

    def fake_call(payload, **kwargs):
        name = payload["calls"][0]["name"]
        response = next(responses)
        if name == "clanRaid_startBossBattle" and state["next_start_is_retry"]:
            state["next_start_is_retry"] = False
            state["cancelled"] = True
        return response

    mock_call.side_effect = fake_call

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.error == "slot 1: cancelled after unresolved end"
    assert result.teams[0].error == "cancelled after unresolved end"
    assert result.teams[0].cancelled is True
    assert result.interrupted is True
    assert result.failed_count == 1
    assert result.attempts_after == 5
    assert stub.call_count == 2
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 2
    assert calls.count("clanRaid_endBossBattle") == 2
    assert calls.count("clanRaid_getInfo") == 3
    _assert_battle_calls_no_retry(mock_call)


def test_run_single_slot_cancel_during_start_confirmed_end_not_interrupted(
    mock_client, monkeypatch
):
    client, mock_call = _setup_single_slot(mock_client)
    stub = _patch_claim_reward(monkeypatch)
    responses = iter([
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _ok(_info(attempts=4, damage=10)),
    ])
    state = {"cancelled": False}

    def fake_call(payload, **kwargs):
        name = payload["calls"][0]["name"]
        response = next(responses)
        if name == "clanRaid_startBossBattle":
            state["cancelled"] = True
        return response

    mock_call.side_effect = fake_call
    monkeypatch.setattr(
        "hw_genie.runner.is_cancelled", lambda: bool(state["cancelled"])
    )

    result = run_asgard_raid(client, account_alias="Alice")

    assert [team.status for team in result.teams] == [ResponseStatus.SUCCESS]
    assert result.teams[0].damage == 10
    assert result.interrupted is False
    assert result.error is None
    assert result.failed_count == 0
    assert result.attempts_after == 4
    assert stub.call_count == 2
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    _assert_battle_calls_no_retry(mock_call)


def test_run_single_slot_cancel_after_confirmed_end_not_interrupted(
    mock_client, monkeypatch
):
    client, mock_call = _setup_single_slot(mock_client)
    stub = _patch_claim_reward(monkeypatch)
    responses = iter([
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _ok(_info(attempts=4, damage=10)),
    ])
    state = {"cancelled": False}

    def fake_call(payload, **kwargs):
        name = payload["calls"][0]["name"]
        response = next(responses)
        if name == "clanRaid_endBossBattle":
            state["cancelled"] = True
        return response

    mock_call.side_effect = fake_call
    monkeypatch.setattr(
        "hw_genie.runner.is_cancelled", lambda: bool(state["cancelled"])
    )

    result = run_asgard_raid(client, account_alias="Alice")

    assert [team.status for team in result.teams] == [ResponseStatus.SUCCESS]
    assert result.teams[0].damage == 10
    assert result.interrupted is False
    assert result.error is None
    assert result.failed_count == 0
    assert result.attempts_after == 4
    assert stub.call_count == 2
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 1
    assert calls.count("clanRaid_endBossBattle") == 1
    _assert_battle_calls_no_retry(mock_call)


def test_run_unresolved_error_stops_before_next_enabled_slot(mock_client):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(0, "", after_invalid=False)),
        _ok(_info(attempts=4)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=4)),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.error == "slot 1: end not auto-simulated (attempt consumed)"
    assert [team.slot for team in result.teams] == [1]
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 1
    assert calls.count("clanRaid_endBossBattle") == 1
    _assert_battle_calls_no_retry(mock_call)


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
    assert result.teams[0].skip_reason == SKIP_REASON_DISABLED
    assert result.teams[1].status == ResponseStatus.SUCCESS
    starts = [
        call
        for call in mock_call.call_args_list
        if call.args[0]["calls"][0]["name"] == "clanRaid_startBossBattle"
    ]
    assert len(starts) == 1
    _assert_battle_calls_no_retry(mock_call)


@pytest.mark.parametrize("attempts", [0, -1])
def test_run_with_no_attempts_marks_disabled_team_disabled(
    mock_client, capsys, attempts
):
    client, mock_call = mock_client
    _register_alice()
    set_asgard_raid_team("Alice", _team(slot=1, enabled=False))
    set_asgard_raid_team("Alice", _team(slot=2))
    mock_call.side_effect = [
        _ok(_info(attempts=attempts)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=attempts)),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    assert [team.status for team in result.teams] == [
        ResponseStatus.SKIPPED,
        ResponseStatus.SKIPPED,
    ]
    assert [team.skip_reason for team in result.teams] == [
        SKIP_REASON_DISABLED,
        SKIP_REASON_NO_ATTEMPTS,
    ]
    out = capsys.readouterr().out
    assert "slot 1: skipped (disabled)" in out
    assert "slot 2: skipped (no attempts left)" in out
    starts = [
        call
        for call in mock_call.call_args_list
        if call.args[0]["calls"][0]["name"] == "clanRaid_startBossBattle"
    ]
    assert starts == []
    _assert_battle_calls_no_retry(mock_call)


@pytest.mark.parametrize("attempts", [0, -1])
def test_run_stops_without_attempts(mock_client, attempts, capsys):
    client, mock_call = _setup_single_slot(mock_client)
    mock_call.side_effect = [
        _ok(_info(attempts=attempts)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=attempts)),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.failed_count == 0
    assert result.error is None
    assert result.teams[0].status == ResponseStatus.SKIPPED
    assert result.teams[0].skip_reason == SKIP_REASON_NO_ATTEMPTS
    assert result.interrupted is False
    assert [r.status for r in result.rewards] == [ResponseStatus.SUCCESS] * 2
    assert mock_call.call_count == 4
    out = capsys.readouterr().out
    assert "slot 1: skipped (no attempts left)" in out
    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    summary_out = capsys.readouterr().out
    assert "no attempts left" in summary_out
    assert "no attempts left: slot 1" not in summary_out
    _assert_battle_calls_no_retry(mock_call)


def test_run_skips_remaining_when_attempts_run_out_mid_list(mock_client):
    client, mock_call = _setup_single_slot(mock_client)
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
    assert result.teams[1].skip_reason == SKIP_REASON_NO_ATTEMPTS
    assert result.total_damage == 10
    starts = [
        call
        for call in mock_call.call_args_list
        if call.args[0]["calls"][0]["name"] == "clanRaid_startBossBattle"
    ]
    assert len(starts) == 1
    _assert_battle_calls_no_retry(mock_call)


def test_run_stops_on_start_failure(mock_client):
    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2))
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _err("InvalidTeam"),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=5)),
    ]

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.failed_count == 1
    assert "start failed" in (result.error or "")
    assert result.error == "start failed for slot 1: InvalidTeam"
    assert len(result.teams) == 1
    assert result.teams[0].status == ResponseStatus.ERROR
    _assert_battle_calls_no_retry(mock_call)


def test_run_stops_on_end_failure(mock_client):
    client, mock_call = _setup_single_slot(mock_client)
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
    _assert_battle_calls_no_retry(mock_call)


def test_run_skips_already_claimed_reward(mock_client):
    client, mock_call = _setup_single_slot(mock_client)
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
    _assert_battle_calls_no_retry(mock_call)


def test_run_skips_reward_transport_error(mock_client):
    client, mock_call = _setup_single_slot(mock_client)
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
    _assert_battle_calls_no_retry(mock_call)


def test_reward_auth_error_propagates(mock_client):
    client, mock_call = _setup_single_slot(mock_client)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        HWAuthError("session expired"),
    ]

    with pytest.raises(HWAuthError):
        run_asgard_raid(client, account_alias="Alice")
    _assert_battle_calls_no_retry(mock_call)


def test_run_dry_run_does_not_start(mock_client):
    client, mock_call = _setup_single_slot(mock_client)
    mock_call.side_effect = [_ok(_info(attempts=5))]

    result = run_asgard_raid(client, account_alias="Alice", dry_run=True)

    assert result.dry_run is True
    assert result.teams[0].status == ResponseStatus.SKIPPED
    assert result.teams[0].skip_reason is None
    assert result.rewards == []
    assert mock_call.call_count == 1
    assert mock_call.call_args_list[0].args[0]["calls"][0]["name"] == "clanRaid_getInfo"
    _assert_battle_calls_no_retry(mock_call)


def test_run_dry_run_with_disabled_team_summary_has_no_skip_notes(
    mock_client, capsys
):
    client, mock_call = mock_client
    _register_alice()
    set_asgard_raid_team("Alice", _team(slot=1, enabled=False))
    mock_call.side_effect = [_ok(_info(attempts=5))]

    result = run_asgard_raid(client, account_alias="Alice", dry_run=True)

    assert result.teams[0].skip_reason is None
    assert summarize_asgard_raid([("Alice", (result, None))], dry_run=True) == 0
    out = capsys.readouterr().out
    assert "dry-run" in out
    assert "disabled:" not in out
    assert "cancelled:" not in out
    _assert_battle_calls_no_retry(mock_call)


def test_run_unknown_week_still_claims_rewards(mock_client, monkeypatch):
    client, mock_call = mock_client
    _register_alice()
    unknown = {"response": {"shop": {}, "buffs": {}, "userStats": {}}}
    stub = _patch_claim_reward(monkeypatch)
    mock_call.side_effect = [_ok(unknown), _ok(unknown)]
    client.sleep = MagicMock()

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.boss is None
    assert result.teams == []
    assert [r.status for r in result.rewards] == [ResponseStatus.SUCCESS] * 2
    assert mock_call.call_count == 2
    assert stub.call_count == 2
    assert client.sleep.call_count == 0
    _assert_battle_calls_no_retry(mock_call)


def test_run_unknown_week_dry_run_skips_rewards(mock_client):
    client, mock_call = mock_client
    _register_alice()
    mock_call.side_effect = [_ok({"response": {"shop": {}, "buffs": {}}})]

    result = run_asgard_raid(client, account_alias="Alice", dry_run=True)

    assert result.boss is None
    assert result.rewards == []
    assert mock_call.call_count == 1
    _assert_battle_calls_no_retry(mock_call)


def test_run_unknown_week_with_cancel_does_not_mark_interrupted(
    mock_client, monkeypatch
):
    client, mock_call = mock_client
    _register_alice()
    unknown = {"response": {"shop": {}, "buffs": {}, "userStats": {}}}
    unknown_after = {
        "response": {
            "shop": {},
            "buffs": {},
            "bossAttempts": 3,
            "userStats": {"damage": "42", "points": "777"},
        }
    }
    mock_call.side_effect = [
        _ok(unknown),
        _reward_ok(),
        _reward_ok(),
        _ok(unknown_after),
    ]
    monkeypatch.setattr("hw_genie.runner.is_cancelled", lambda: True)

    result = run_asgard_raid(client, account_alias="Alice")

    assert result.boss is None
    assert result.teams == []
    assert result.interrupted is False
    assert result.error is None
    assert result.attempts_before is None
    assert result.attempts_after == 3
    assert result.damage_after == 42
    assert result.points_after == 777
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_farmRatingReward") == 2
    assert calls.count("clanRaid_getInfo") == 2
    assert mock_call.call_count == 4
    _assert_battle_calls_no_retry(mock_call)


def test_run_dry_run_with_cancel_does_not_mark_interrupted(
    mock_client, monkeypatch
):
    client, mock_call = _setup_single_slot(mock_client)
    mock_call.side_effect = [_ok(_info(attempts=5))]
    monkeypatch.setattr("hw_genie.runner.is_cancelled", lambda: True)

    result = run_asgard_raid(client, account_alias="Alice", dry_run=True)

    assert result.dry_run is True
    assert result.rewards == []
    assert result.interrupted is False
    assert len(result.teams) == 1
    assert result.teams[0].status == ResponseStatus.SKIPPED
    assert result.teams[0].skip_reason is None
    assert result.teams[0].cancelled is False
    assert mock_call.call_count == 1
    _assert_battle_calls_no_retry(mock_call)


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
    _assert_battle_calls_no_retry(mock_call)


def test_run_explicit_boss_overrides_detected_week(mock_client, monkeypatch):
    client, mock_call = mock_client
    _register_alice()
    set_asgard_raid_team("Alice", _team(slot=1, boss="osh"))
    stub = _patch_claim_reward(monkeypatch)
    mock_call.side_effect = [
        _ok(_info(maestro=True, attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _ok(_info(maestro=True, attempts=4, damage=10)),
    ]
    sleep_events, inter_slot_calls = _install_sleep_probe(
        monkeypatch, client, mock_call
    )

    result = run_asgard_raid(client, account_alias="Alice", boss="osh")

    assert result.boss == "osh"
    assert result.failed_count == 0
    assert stub.call_count == 2
    assert client.sleep.call_count == 1
    assert sleep_events == [(3, "clanRaid_endBossBattle")]
    assert inter_slot_calls == []
    start = mock_call.call_args_list[1].args[0]["calls"][0]
    assert start["args"]["heroes"] == [50, 60, 58, 51, 72]
    _assert_battle_calls_no_retry(mock_call)


def test_run_explicit_boss_when_week_is_unknown(mock_client, monkeypatch):
    client, mock_call = mock_client
    _register_alice()
    set_asgard_raid_team("Alice", _team(slot=1, boss="osh"))
    unknown = {"response": {"shop": {}, "buffs": {}, "bossAttempts": 5, "userStats": {}}}
    stub = _patch_claim_reward(monkeypatch)
    mock_call.side_effect = [
        _ok(unknown),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _ok(unknown),
    ]
    sleep_events, inter_slot_calls = _install_sleep_probe(
        monkeypatch, client, mock_call
    )

    result = run_asgard_raid(client, account_alias="Alice", boss="osh")

    assert result.boss == "osh"
    assert result.teams[0].status == ResponseStatus.SUCCESS
    assert stub.call_count == 2
    assert client.sleep.call_count == 1
    assert sleep_events == [(3, "clanRaid_endBossBattle")]
    assert inter_slot_calls == []
    _assert_battle_calls_no_retry(mock_call)


def test_run_explicit_boss_unknown_week_cancel_after_initial_info(
    mock_client, monkeypatch
):
    import hw_genie.commands.asgard_raid as asgard_raid

    client, mock_call = mock_client
    _register_alice()
    set_asgard_raid_team("Alice", _team(slot=1, boss="osh"))
    unknown = {"response": {"shop": {}, "buffs": {}, "bossAttempts": 5, "userStats": {}}}
    stub = _patch_claim_reward(monkeypatch)
    mock_call.side_effect = [_ok(unknown), _ok(unknown)]
    sleep_events, inter_slot_calls = _install_sleep_probe(
        monkeypatch, client, mock_call
    )
    state = {"cancelled": False}
    real_fetch = asgard_raid.fetch_clan_raid_info

    def fetch_then_cancel(target_client):
        info = real_fetch(target_client)
        state["cancelled"] = True
        return info

    monkeypatch.setattr(asgard_raid, "fetch_clan_raid_info", fetch_then_cancel)
    monkeypatch.setattr(
        "hw_genie.runner.is_cancelled", lambda: bool(state["cancelled"])
    )

    result = run_asgard_raid(client, account_alias="Alice", boss="osh")

    assert result.boss == "osh"
    assert len(result.teams) == 1
    assert result.teams[0].status == ResponseStatus.SKIPPED
    assert result.teams[0].skip_reason == SKIP_REASON_CANCELLED
    assert result.teams[0].cancelled is True
    assert result.interrupted is True
    assert result.failed_count == 0
    assert result.error is None
    assert result.attempts_before == 5
    assert result.attempts_after == 5
    assert stub.call_count == 2
    assert client.sleep.call_count == 1
    assert sleep_events == [(1, "clanRaid_getInfo")]
    assert inter_slot_calls == []
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_startBossBattle") == 0
    assert calls.count("clanRaid_endBossBattle") == 0
    assert calls.count("clanRaid_getInfo") == 2
    _assert_battle_calls_no_retry(mock_call)


@pytest.mark.parametrize("team_mode", ["empty", "all_disabled"])
def test_run_explicit_boss_unknown_week_empty_or_disabled_sleeps(
    mock_client, monkeypatch, team_mode
):
    client, mock_call = mock_client
    _register_alice()
    if team_mode == "all_disabled":
        set_asgard_raid_team("Alice", _team(slot=1, boss="osh", enabled=False))
    unknown = {"response": {"shop": {}, "buffs": {}, "bossAttempts": 5, "userStats": {}}}
    stub = _patch_claim_reward(monkeypatch)
    mock_call.side_effect = [_ok(unknown), _ok(unknown)]
    sleep_events, inter_slot_calls = _install_sleep_probe(
        monkeypatch, client, mock_call
    )

    result = run_asgard_raid(client, account_alias="Alice", boss="osh")

    assert result.boss == "osh"
    if team_mode == "empty":
        assert result.teams == []
    else:
        assert [team.status for team in result.teams] == [ResponseStatus.SKIPPED]
        assert result.teams[0].skip_reason == SKIP_REASON_DISABLED
    assert [r.status for r in result.rewards] == [ResponseStatus.SUCCESS] * 2
    assert stub.call_count == 2
    assert client.sleep.call_count == 1
    assert sleep_events == [(1, "clanRaid_getInfo")]
    assert inter_slot_calls == []
    _assert_battle_calls_no_retry(mock_call)


def test_run_refresh_without_attempts_and_stats_falls_back(mock_client):
    client, mock_call = _setup_single_slot(mock_client)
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

    assert result.attempts_after == 4  # before(5) - spent_attempts(1)
    assert result.damage_after == 110  # damage_before(100) + total_damage(10)
    assert result.points_after == 920  # unchanged points_before
    _assert_battle_calls_no_retry(mock_call)


def test_run_asgard_raid_step_logs_not_suppressed_by_quiet(mock_client, capsys):
    from hw_genie import runner

    client, mock_call = _setup_single_slot(mock_client)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        _ok(_end_detail(10)),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=4, damage=10)),
    ]
    runner.set_quiet(True)
    try:
        result = run_asgard_raid(client, account_alias="Alice")
    finally:
        runner.set_quiet(False)

    out = capsys.readouterr().out
    assert result.teams[0].status == ResponseStatus.SUCCESS
    assert "starting boss battle" in out
    assert "Asgard raid (Maestro)" in out
    _assert_battle_calls_no_retry(mock_call)


# --- multi summary --------------------------------------------------------


@pytest.mark.parametrize("res", ["not-a-result", None])
def test_summarize_asgard_raid_invalid_result_is_unavailable(capsys, res):
    failed = summarize_asgard_raid([("Alice", (res, None))])

    assert failed == 1
    out = capsys.readouterr().out
    assert "result unavailable" in out
    assert "asgard-raid result unavailable" in out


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


def test_asgard_raid_empty_error_is_ok_in_summary_and_run_log(capsys):
    from hw_genie.main import _build_run_log_summary

    result = AsgardRaidRunResult(boss="maestro", dry_run=False, teams=[], error="")
    assert result.error == ""
    assert summarize_asgard_raid([("a", (result, None))]) == 0
    entries, summary = _build_run_log_summary("asgard-raid", {"a": (result, None)})
    assert entries == [
        {"account": "a", "ok": True, "error": None, "interrupted": False}
    ]
    assert summary is None


def test_summarize_asgard_raid_dry_run_is_ok(capsys):
    result = AsgardRaidRunResult(boss="maestro", dry_run=True, teams=[])
    assert summarize_asgard_raid([("Alice", (result, None))], dry_run=True) == 0
    out = capsys.readouterr().out
    assert "dry-run; no teams registered" in out
    assert "planned" in out


@pytest.mark.parametrize(
    ("res_dry_run", "arg_dry_run"),
    [(True, False), (False, True), (True, True)],
)
def test_summarize_asgard_raid_dry_run_omits_skip_reason_notes(
    capsys, res_dry_run, arg_dry_run
):
    result = AsgardRaidRunResult(
        boss="maestro",
        dry_run=res_dry_run,
        teams=[
            AsgardRaidTeamResult(
                slot=1,
                memo=None,
                enabled=False,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_DISABLED,
            ),
            AsgardRaidTeamResult(
                slot=2,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_CANCELLED,
                cancelled=True,
            ),
        ],
    )
    assert (
        summarize_asgard_raid(
            [("Alice", (result, None))], dry_run=arg_dry_run
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "dry-run" in out
    assert "disabled:" not in out
    assert "cancelled:" not in out


def test_summarize_asgard_raid_attempts_without_after_is_not_none(capsys):
    result = AsgardRaidRunResult(
        boss="maestro", dry_run=True, attempts_before=5, teams=[]
    )
    assert summarize_asgard_raid([("Alice", (result, None))], dry_run=True) == 0
    out = capsys.readouterr().out
    row = next(
        line for line in out.splitlines() if line.startswith("Alice")
    )
    cells = [cell.strip() for cell in row.split("|")]
    assert cells[5] == "5"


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
    row = next(
        line for line in out.splitlines() if line.startswith("Alice")
    )
    cells = [cell.strip() for cell in row.split("|")]
    assert cells[5] == "5->3"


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


def test_summarize_asgard_raid_notes_already_used_skips(capsys):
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
            ),
            AsgardRaidTeamResult(
                slot=2,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_ALREADY_USED,
            ),
            AsgardRaidTeamResult(
                slot=3,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_ALREADY_USED,
            ),
        ],
    )
    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "Maestro" in out
    assert "skipped already used: slot 2, slot 3" in out


def test_summarize_asgard_raid_keeps_already_used_note_with_error(capsys):
    result = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        teams=[
            AsgardRaidTeamResult(
                slot=1,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_ALREADY_USED,
            ),
            AsgardRaidTeamResult(
                slot=2,
                memo=None,
                enabled=True,
                status=ResponseStatus.ERROR,
                error="end not auto-simulated (attempt consumed)",
            ),
        ],
        error="slot 2: end not auto-simulated (attempt consumed)",
    )
    assert summarize_asgard_raid([("Alice", (result, None))]) == 1
    out = capsys.readouterr().out
    assert "slot 2: end not auto-simulated (attempt consumed)" in out
    assert "skipped already used: slot 1" in out


def test_summarize_asgard_raid_keeps_already_used_note_with_failed_count(capsys):
    result = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        teams=[
            AsgardRaidTeamResult(
                slot=1,
                memo=None,
                enabled=True,
                status=ResponseStatus.ERROR,
                error="start failed: Invalid",
            ),
            AsgardRaidTeamResult(
                slot=2,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_ALREADY_USED,
            ),
        ],
    )
    assert summarize_asgard_raid([("Alice", (result, None))]) == 1
    out = capsys.readouterr().out
    assert "1 team(s) failed; skipped already used: slot 2" in out


@pytest.mark.parametrize("attempts", [0, -1])
def test_summarize_asgard_raid_reports_no_attempts_left(capsys, attempts):
    result = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        attempts_before=attempts,
        attempts_after=attempts,
        teams=[
            AsgardRaidTeamResult(
                slot=1,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_NO_ATTEMPTS,
            )
        ],
    )
    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "no attempts left" in out
    assert "no attempts left: slot 1" not in out


def test_summarize_asgard_raid_multiple_no_attempts_and_disabled_slots(capsys):
    no_attempts = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        attempts_before=1,
        attempts_after=0,
        teams=[
            AsgardRaidTeamResult(
                slot=1,
                memo=None,
                enabled=True,
                status=ResponseStatus.SUCCESS,
                damage=10,
            ),
            AsgardRaidTeamResult(
                slot=2,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_NO_ATTEMPTS,
            ),
            AsgardRaidTeamResult(
                slot=3,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_NO_ATTEMPTS,
            ),
        ],
    )
    assert summarize_asgard_raid([("Alice", (no_attempts, None))]) == 0
    out = capsys.readouterr().out
    assert "no attempts left: slot 2, slot 3" in out

    disabled = AsgardRaidRunResult(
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
            ),
            AsgardRaidTeamResult(
                slot=2,
                memo=None,
                enabled=False,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_DISABLED,
            ),
            AsgardRaidTeamResult(
                slot=3,
                memo=None,
                enabled=False,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_DISABLED,
            ),
        ],
    )
    assert summarize_asgard_raid([("Alice", (disabled, None))]) == 0
    out = capsys.readouterr().out
    assert "disabled: slot 2, slot 3" in out


def test_run_not_available_then_cancel_notes_used_and_cancelled(
    mock_client, monkeypatch, capsys
):
    from hw_genie.main import _build_run_log_summary

    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    responses = iter([
        _ok(_info(attempts=5)),
        _err("NotAvailable"),
        _reward_ok(),
        _reward_ok(),
        _ok(_info(attempts=5)),
    ])
    state = {"cancelled": False}

    def fake_call(payload, **kwargs):
        name = payload["calls"][0]["name"]
        response = next(responses)
        if name == "clanRaid_startBossBattle":
            state["cancelled"] = True
        return response

    mock_call.side_effect = fake_call
    monkeypatch.setattr(
        "hw_genie.runner.is_cancelled", lambda: bool(state["cancelled"])
    )

    result = run_asgard_raid(client, account_alias="Alice")
    capsys.readouterr()

    assert [team.skip_reason for team in result.teams] == [
        SKIP_REASON_ALREADY_USED,
        SKIP_REASON_CANCELLED,
    ]
    assert result.error is None
    assert result.all_enabled_not_available is False
    assert result.failed_count == 0
    assert result.interrupted is True
    assert [reward.status for reward in result.rewards] == [
        ResponseStatus.SUCCESS,
        ResponseStatus.SUCCESS,
    ]
    assert result.attempts_after == 5
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert calls.count("clanRaid_getInfo") == 2
    assert calls.count("clanRaid_farmRatingReward") == 2
    entries, summary = _build_run_log_summary("asgard-raid", {"a": (result, None)})
    assert entries == [
        {"account": "a", "ok": True, "error": None, "interrupted": True}
    ]
    assert summary is None
    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "skipped already used: slot 1; cancelled: slot 2" in out
    _assert_battle_calls_no_retry(mock_call)


@pytest.mark.parametrize("skip_reason", [None, "", SKIP_REASON_UNKNOWN, "mystery"])
def test_print_summary_skipped_without_reason_uses_unknown_fallback(
    capsys, skip_reason
):
    import hw_genie.commands.asgard_raid as asgard_raid

    result = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        teams=[
            AsgardRaidTeamResult(
                slot=1,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                skip_reason=skip_reason,
            )
        ],
    )

    asgard_raid._print_summary("Alice", result)

    out = capsys.readouterr().out
    assert f"slot 1: skipped ({SKIP_REASON_UNKNOWN})" in out


@pytest.mark.parametrize(
    "reason", [None, "", SKIP_REASON_CANCELLED, "mystery"]
)
def test_summarize_asgard_raid_disabled_team_uses_disabled_bucket(
    capsys, reason
):
    result = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        attempts_before=5,
        attempts_after=5,
        teams=[
            AsgardRaidTeamResult(
                slot=1,
                memo=None,
                enabled=False,
                status=ResponseStatus.SKIPPED,
                skip_reason=reason,
            )
        ],
    )
    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "disabled: slot 1" in out
    assert "unknown reason" not in out
    assert "cancelled:" not in out


def test_summarize_asgard_raid_enabled_team_with_disabled_reason_is_disabled(
    capsys,
):
    result = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        attempts_before=5,
        attempts_after=5,
        teams=[
            AsgardRaidTeamResult(
                slot=1,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_DISABLED,
            )
        ],
    )
    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "disabled: slot 1" in out
    assert "unknown reason" not in out


def test_asgard_raid_cancelled_skip_reason_without_flag_marks_interrupted(
    capsys,
):
    from hw_genie.main import _build_run_log_summary

    result = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        teams=[
            AsgardRaidTeamResult(
                slot=1,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_CANCELLED,
            )
        ],
    )
    assert result.interrupted is True
    entries, summary = _build_run_log_summary("asgard-raid", {"a": (result, None)})
    assert entries == [
        {"account": "a", "ok": True, "error": None, "interrupted": True}
    ]
    assert summary is None
    assert summarize_asgard_raid([("a", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "cancelled: slot 1" in out

    disabled = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        teams=[
            AsgardRaidTeamResult(
                slot=1,
                memo=None,
                enabled=False,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_CANCELLED,
                cancelled=True,
            )
        ],
    )
    assert disabled.interrupted is False


def test_summarize_and_cli_cancelled_flag_without_skip_reason(capsys):
    import hw_genie.commands.asgard_raid as asgard_raid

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
                cancelled=True,
            ),
            AsgardRaidTeamResult(
                slot=2,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_NO_ATTEMPTS,
            ),
            AsgardRaidTeamResult(
                slot=3,
                memo=None,
                enabled=False,
                status=ResponseStatus.SKIPPED,
                cancelled=True,
            ),
            AsgardRaidTeamResult(
                slot=4,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_DISABLED,
                cancelled=True,
            ),
        ],
    )

    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "disabled: slot 3, slot 4; cancelled: slot 1" in out
    assert "no attempts left" not in out
    assert "unknown reason" not in out

    asgard_raid._print_summary("Alice", result)
    cli_out = capsys.readouterr().out
    assert "slot 1: skipped (cancelled)" in cli_out
    assert "slot 2: skipped (no attempts left)" in cli_out
    assert "slot 3: skipped (disabled)" in cli_out
    assert "slot 4: skipped (disabled)" in cli_out


def test_enabled_disabled_reason_cancelled_flag_is_not_interrupted():
    from hw_genie.main import _build_run_log_summary

    result = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        teams=[
            AsgardRaidTeamResult(
                slot=1,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_DISABLED,
                cancelled=True,
            )
        ],
    )

    assert result.teams[0].is_cancelled is False
    assert result.interrupted is False
    entries, summary = _build_run_log_summary("asgard-raid", {"a": (result, None)})
    assert entries == [
        {"account": "a", "ok": True, "error": None, "interrupted": False}
    ]
    assert summary is None


@pytest.mark.parametrize(
    "reason",
    [SKIP_REASON_ALREADY_USED, SKIP_REASON_NO_ATTEMPTS, "mystery"],
)
def test_cancelled_flag_wins_over_other_skip_reasons(reason, capsys):
    import hw_genie.commands.asgard_raid as asgard_raid

    result = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        attempts_before=5,
        attempts_after=5,
        teams=[
            AsgardRaidTeamResult(
                slot=1,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                skip_reason=reason,
                cancelled=True,
            )
        ],
    )

    assert result.teams[0].is_cancelled is True
    assert result.interrupted is True
    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "cancelled: slot 1" in out
    assert "skipped already used" not in out
    assert "no attempts left" not in out
    assert "unknown reason" not in out

    asgard_raid._print_summary("Alice", result)
    cli_out = capsys.readouterr().out
    assert "slot 1: skipped (cancelled)" in cli_out


def test_summarize_and_cli_multiple_cancelled_slots(capsys):
    import hw_genie.commands.asgard_raid as asgard_raid

    result = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        attempts_before=5,
        attempts_after=5,
        teams=[
            AsgardRaidTeamResult(
                slot=1,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                cancelled=True,
            ),
            AsgardRaidTeamResult(
                slot=2,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_CANCELLED,
            ),
            AsgardRaidTeamResult(
                slot=3,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_ALREADY_USED,
                cancelled=True,
            ),
        ],
    )

    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "cancelled: slot 1, slot 2, slot 3" in out
    assert "skipped already used" not in out
    assert "unknown reason" not in out

    asgard_raid._print_summary("Alice", result)
    cli_out = capsys.readouterr().out
    for slot in (1, 2, 3):
        assert f"slot {slot}: skipped (cancelled)" in cli_out


def test_print_summary_disabled_team_always_shows_disabled(capsys):
    import hw_genie.commands.asgard_raid as asgard_raid

    result = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        teams=[
            AsgardRaidTeamResult(
                slot=1,
                memo=None,
                enabled=False,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_CANCELLED,
                cancelled=True,
            )
        ],
    )

    asgard_raid._print_summary("Alice", result)

    out = capsys.readouterr().out
    assert "slot 1: skipped (disabled)" in out
    assert "skipped (cancelled)" not in out


@pytest.mark.parametrize(
    ("enabled", "reason"),
    [(True, SKIP_REASON_DISABLED), (False, SKIP_REASON_CANCELLED)],
)
def test_print_summary_disabled_flag_or_reason_shows_disabled(
    capsys, enabled, reason
):
    import hw_genie.commands.asgard_raid as asgard_raid

    result = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        teams=[
            AsgardRaidTeamResult(
                slot=1,
                memo=None,
                enabled=enabled,
                status=ResponseStatus.SKIPPED,
                skip_reason=reason,
            )
        ],
    )
    asgard_raid._print_summary("Alice", result)
    out = capsys.readouterr().out
    assert "slot 1: skipped (disabled)" in out
    assert "skipped (cancelled)" not in out
    assert "skipped (unknown reason)" not in out


@pytest.mark.parametrize("skip_reason", [None, "", SKIP_REASON_UNKNOWN, "mystery"])
def test_summarize_asgard_raid_skipped_without_reason_uses_unknown_fallback(
    capsys, skip_reason
):
    result = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        teams=[
            AsgardRaidTeamResult(
                slot=1,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                skip_reason=skip_reason,
            )
        ],
    )

    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert f"{SKIP_REASON_UNKNOWN}: slot 1" in out


def test_summarize_asgard_raid_dry_run_skipped_without_reason_omits_unknown(
    capsys,
):
    result = AsgardRaidRunResult(
        boss="maestro",
        dry_run=True,
        teams=[
            AsgardRaidTeamResult(
                slot=1,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
            )
        ],
    )

    assert summarize_asgard_raid([("Alice", (result, None))], dry_run=True) == 0
    out = capsys.readouterr().out
    assert SKIP_REASON_UNKNOWN not in out


def test_summarize_asgard_raid_disabled_cancelled_does_not_suppress_no_attempts(
    capsys,
):
    result = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        attempts_before=0,
        attempts_after=0,
        teams=[
            AsgardRaidTeamResult(
                slot=1,
                memo=None,
                enabled=False,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_CANCELLED,
                cancelled=True,
            ),
            AsgardRaidTeamResult(
                slot=2,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_NO_ATTEMPTS,
            ),
        ],
    )

    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "no attempts left" in out
    assert "disabled: slot 1" in out
    assert "cancelled:" not in out


def test_summarize_asgard_raid_fixed_reason_order(capsys):
    result = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        attempts_before=5,
        attempts_after=5,
        teams=[
            AsgardRaidTeamResult(
                slot=1,
                memo=None,
                enabled=False,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_DISABLED,
            ),
            AsgardRaidTeamResult(
                slot=2,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_ALREADY_USED,
            ),
            AsgardRaidTeamResult(
                slot=3,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                skip_reason="mystery",
            ),
            AsgardRaidTeamResult(
                slot=4,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_NO_ATTEMPTS,
            ),
            AsgardRaidTeamResult(
                slot=5,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_CANCELLED,
                cancelled=True,
            ),
        ],
    )
    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert (
        "skipped already used: slot 2; no attempts left: slot 4; "
        "disabled: slot 1; cancelled: slot 5; unknown reason: slot 3"
        in out
    )


@pytest.mark.parametrize("failure_kind", ["error", "failed_count"])
def test_summarize_asgard_raid_zero_attempts_failure_keeps_no_attempts_note(
    capsys, failure_kind
):
    teams = [
        AsgardRaidTeamResult(
            slot=1,
            memo=None,
            enabled=True,
            status=ResponseStatus.SKIPPED,
            skip_reason=SKIP_REASON_NO_ATTEMPTS,
        )
    ]
    error = None
    if failure_kind == "error":
        error = "boom"
    else:
        teams.append(
            AsgardRaidTeamResult(
                slot=2,
                memo=None,
                enabled=True,
                status=ResponseStatus.ERROR,
                error="start failed",
            )
        )
    result = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        attempts_before=0,
        attempts_after=0,
        teams=teams,
        error=error,
    )

    assert summarize_asgard_raid([("Alice", (result, None))]) == 1
    out = capsys.readouterr().out
    if failure_kind == "error":
        assert "boom; no attempts left: slot 1" in out
    else:
        assert "1 team(s) failed; no attempts left: slot 1" in out


@pytest.mark.parametrize("failure_kind", ["error", "failed_count"])
def test_summarize_asgard_raid_zero_attempts_cancel_failure_keeps_skip_notes(
    capsys, failure_kind
):
    teams = [
        AsgardRaidTeamResult(
            slot=1,
            memo=None,
            enabled=True,
            status=ResponseStatus.SKIPPED,
            skip_reason=SKIP_REASON_CANCELLED,
            cancelled=True,
        ),
        AsgardRaidTeamResult(
            slot=2,
            memo=None,
            enabled=True,
            status=ResponseStatus.SKIPPED,
            skip_reason=SKIP_REASON_NO_ATTEMPTS,
        ),
    ]
    error = "boom" if failure_kind == "error" else None
    if failure_kind == "failed_count":
        teams.append(
            AsgardRaidTeamResult(
                slot=3,
                memo=None,
                enabled=True,
                status=ResponseStatus.ERROR,
                error="start failed",
            )
        )
    result = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        attempts_before=0,
        attempts_after=0,
        teams=teams,
        error=error,
    )

    assert summarize_asgard_raid([("Alice", (result, None))]) == 1
    out = capsys.readouterr().out
    if failure_kind == "error":
        assert "boom; no attempts left: slot 2; cancelled: slot 1" in out
    else:
        assert (
            "1 team(s) failed; no attempts left: slot 2; cancelled: slot 1"
            in out
        )


def test_summarize_asgard_raid_unknown_reason_order_and_grouping(capsys):
    result = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        attempts_before=5,
        attempts_after=5,
        teams=[
            AsgardRaidTeamResult(
                slot=1,
                memo=None,
                enabled=False,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_DISABLED,
            ),
            AsgardRaidTeamResult(
                slot=2,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_CANCELLED,
                cancelled=True,
            ),
            AsgardRaidTeamResult(
                slot=3,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
            ),
            AsgardRaidTeamResult(
                slot=4,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                skip_reason="mystery",
            ),
        ],
    )
    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "disabled: slot 1; cancelled: slot 2; unknown reason: slot 3, slot 4" in out


def test_summarize_asgard_raid_notes_mid_run_no_attempts_and_disabled(capsys):
    result = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        attempts_before=1,
        attempts_after=0,
        teams=[
            AsgardRaidTeamResult(
                slot=1,
                memo=None,
                enabled=True,
                status=ResponseStatus.SUCCESS,
                damage=10,
            ),
            AsgardRaidTeamResult(
                slot=2,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_NO_ATTEMPTS,
            ),
            AsgardRaidTeamResult(
                slot=3,
                memo=None,
                enabled=False,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_DISABLED,
            ),
        ],
    )
    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "no attempts left: slot 2; disabled: slot 3" in out


@pytest.mark.parametrize("attempts", [0, -1])
def test_summarize_asgard_raid_no_attempts_with_disabled_team(capsys, attempts):
    result = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        attempts_before=attempts,
        attempts_after=attempts,
        teams=[
            AsgardRaidTeamResult(
                slot=1,
                memo=None,
                enabled=False,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_DISABLED,
            ),
            AsgardRaidTeamResult(
                slot=2,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_NO_ATTEMPTS,
            ),
        ],
    )
    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "no attempts left; disabled: slot 1" in out
    assert "no attempts left: slot 2" not in out


@pytest.mark.parametrize("attempts", [0, -1])
def test_summarize_asgard_raid_zero_attempts_disabled_and_cancelled(
    capsys, attempts
):
    result = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        attempts_before=attempts,
        attempts_after=attempts,
        teams=[
            AsgardRaidTeamResult(
                slot=1,
                memo=None,
                enabled=False,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_DISABLED,
            ),
            AsgardRaidTeamResult(
                slot=2,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_CANCELLED,
                cancelled=True,
            ),
        ],
    )
    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "disabled: slot 1; cancelled: slot 2" in out
    assert "no attempts left" not in out


def test_summarize_asgard_raid_zero_attempts_cancelled_suppresses_no_attempts(
    capsys,
):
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
                skip_reason=SKIP_REASON_NO_ATTEMPTS,
            ),
            AsgardRaidTeamResult(
                slot=2,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_CANCELLED,
                cancelled=True,
            ),
        ],
    )
    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "cancelled: slot 2" in out
    assert "no attempts left" not in out


def test_summarize_asgard_raid_unknown_week_uses_week_not_detected_note(
    capsys,
):
    result = AsgardRaidRunResult(
        boss=None,
        dry_run=False,
        teams=[],
    )
    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "week not detected" in out
    assert "no teams registered" not in out


def test_summarize_asgard_raid_keeps_no_teams_note_when_attempts_zero(capsys):
    result = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        attempts_before=0,
        attempts_after=0,
        teams=[],
    )
    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "no teams registered" in out
    assert "no attempts left" not in out


def test_summarize_asgard_raid_mid_run_no_attempts_coexists_with_cancel(capsys):
    result = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        attempts_before=1,
        attempts_after=0,
        teams=[
            AsgardRaidTeamResult(
                slot=1,
                memo=None,
                enabled=True,
                status=ResponseStatus.SUCCESS,
                damage=10,
            ),
            AsgardRaidTeamResult(
                slot=2,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_NO_ATTEMPTS,
            ),
            AsgardRaidTeamResult(
                slot=3,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_CANCELLED,
                cancelled=True,
            ),
        ],
    )
    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "no attempts left: slot 2; cancelled: slot 3" in out


def test_summarize_asgard_raid_success_used_and_disabled_notes(capsys):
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
            ),
            AsgardRaidTeamResult(
                slot=2,
                memo=None,
                enabled=True,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_ALREADY_USED,
            ),
            AsgardRaidTeamResult(
                slot=3,
                memo=None,
                enabled=False,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_DISABLED,
            ),
        ],
    )
    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "skipped already used: slot 2; disabled: slot 3" in out


def test_summarize_asgard_raid_all_disabled_with_zero_attempts(capsys):
    result = AsgardRaidRunResult(
        boss="maestro",
        dry_run=False,
        attempts_before=0,
        attempts_after=0,
        teams=[
            AsgardRaidTeamResult(
                slot=1,
                memo=None,
                enabled=False,
                status=ResponseStatus.SKIPPED,
                skip_reason=SKIP_REASON_DISABLED,
            )
        ],
    )
    assert summarize_asgard_raid([("Alice", (result, None))]) == 0
    out = capsys.readouterr().out
    assert "disabled: slot 1" in out
    assert "no attempts left" not in out


def test_summarize_asgard_raid_interrupted_error_is_ok(capsys):
    failed = summarize_asgard_raid([("Alice", (None, _PendingInterruptError()))])
    assert failed == 0
    out = capsys.readouterr().out
    row = next(line for line in out.splitlines() if line.startswith("Alice"))
    assert row.rstrip().endswith("| interrupted")
    assert "✅ 1 account(s) completed, ❌ 0 failed." in out


def test_summarize_asgard_raid_pending_interrupted_dry_run_note(capsys):
    failed = summarize_asgard_raid(
        [("Alice", (None, _PendingInterruptError()))], dry_run=True
    )
    assert failed == 0
    out = capsys.readouterr().out
    row = next(line for line in out.splitlines() if line.startswith("Alice"))
    assert row.rstrip().endswith("| dry-run; interrupted")
    assert "✅ 1 account(s) planned, ❌ 0 failed." in out


def test_summarize_asgard_raid_plain_interrupted_error_is_failed(capsys):
    failed = summarize_asgard_raid(
        [("Alice", (None, InterruptedError("interrupted by user")))]
    )
    assert failed == 1
    out = capsys.readouterr().out
    row = next(line for line in out.splitlines() if line.startswith("Alice"))
    assert row.rstrip().endswith("| interrupted by user")
    assert "✅ 0 account(s) completed, ❌ 1 failed." in out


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


def test_cli_run_exits_1_on_all_enabled_not_available_error(
    monkeypatch, capsys
):
    _register_alice()

    def fake_run(client, **kwargs):
        return AsgardRaidRunResult(
            boss="maestro",
            dry_run=False,
            error=ALL_ENABLED_TEAMS_SKIPPED_ERROR,
        )

    _patch_run_cli(monkeypatch, fake_run)
    result = _invoke_main(
        ["hw-genie", "asgard-raid", "run", "-a", "Alice"],
        monkeypatch,
        expect_exit=True,
    )

    assert result.value.code == 1
    err = capsys.readouterr().err
    assert ALL_ENABLED_TEAMS_SKIPPED_ERROR in err


def test_cli_run_exits_1_on_unresolved_cancel_error(monkeypatch, capsys):
    _register_alice()

    def fake_run(client, **kwargs):
        return AsgardRaidRunResult(
            boss="maestro",
            dry_run=False,
            teams=[
                AsgardRaidTeamResult(
                    slot=1,
                    memo=None,
                    enabled=True,
                    status=ResponseStatus.ERROR,
                    error="cancelled after unresolved end",
                    cancelled=True,
                )
            ],
            error="slot 1: cancelled after unresolved end",
        )

    _patch_run_cli(monkeypatch, fake_run)
    result = _invoke_main(
        ["hw-genie", "asgard-raid", "run", "-a", "Alice"],
        monkeypatch,
        expect_exit=True,
    )

    assert result.value.code == 1
    assert "cancelled after unresolved end" in capsys.readouterr().err


def test_cli_run_cancelled_skip_exits_zero(monkeypatch, capsys):
    _register_alice()

    def fake_run(client, **kwargs):
        return AsgardRaidRunResult(
            boss="maestro",
            dry_run=False,
            teams=[
                AsgardRaidTeamResult(
                    slot=1,
                    memo=None,
                    enabled=True,
                    status=ResponseStatus.SKIPPED,
                    skip_reason=SKIP_REASON_CANCELLED,
                    cancelled=True,
                )
            ],
        )

    _patch_run_cli(monkeypatch, fake_run)
    result = _invoke_main(
        ["hw-genie", "asgard-raid", "run", "-a", "Alice"],
        monkeypatch,
    )

    assert result is None
    assert capsys.readouterr().err == ""


def test_cli_team_set_list_and_remove(monkeypatch, capsys):
    _register_alice()
    monkeypatch.setattr("hw_genie.commands.asgard_raid.load_library", lambda: None)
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


def test_cli_run_keyboard_interrupt_exits_130_without_rewards(
    mock_client, monkeypatch, capsys
):
    """単体 asgard-raid run で `KeyboardInterrupt` が送出された場合は即中断 (exit 130) で報酬を受け取らない。"""
    client, mock_call = _setup_single_slot(mock_client)
    mock_call.side_effect = [
        _ok(_info(attempts=5)),
        _ok(_start_detail()),
        KeyboardInterrupt(),
    ]
    monkeypatch.setattr("hw_genie.main.HWClient", lambda headers: client)
    monkeypatch.setattr(
        "hw_genie.main._ensure_session",
        lambda args, account=None: {"x-auth-token": "test"},
    )

    result = _invoke_main(
        ["hw-genie", "asgard-raid", "run", "-a", "Alice"],
        monkeypatch,
        expect_exit=True,
    )

    assert result.value.code == 130
    assert "Interrupted (Ctrl+C)." in capsys.readouterr().err
    calls = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert "clanRaid_startBossBattle" in calls
    assert "clanRaid_farmRatingReward" not in calls
    assert "clanRaid_farmBossReward" not in calls
    assert "clanRaid_farmBossDamageReward" not in calls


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


# --- single-run cooperative Ctrl+C ----------------------------------------


def _trigger_sigint():
    import signal

    handler = signal.getsignal(signal.SIGINT)
    assert callable(handler), "expected an installed SIGINT handler"
    handler(signal.SIGINT, None)


def _patch_sigint(monkeypatch, *, original=None):
    """Install fake signal.getsignal/signal.signal and return (installed, state)."""
    import signal

    if original is None:
        original = signal.SIG_DFL
    installed: list = []
    state = {"current": original}
    monkeypatch.setattr(signal, "getsignal", lambda sig: state["current"])

    def fake_signal(sig, handler):
        installed.append(handler)
        state["current"] = handler
        return None

    monkeypatch.setattr(signal, "signal", fake_signal)
    return installed, state


def test_cooperative_sigint_first_press_requests_cancel_without_raising(monkeypatch, capsys):
    import signal

    from hw_genie import main, runner

    installed, state = _patch_sigint(monkeypatch)
    runner.request_cancel()
    with main._cooperative_sigint("stopping after current battle..."):
        assert runner.is_cancelled() is False
        assert callable(state["current"])
        _trigger_sigint()
        assert runner.is_cancelled() is True
    assert runner.is_cancelled() is False
    assert installed[-1] is signal.SIG_DFL
    out = capsys.readouterr().out
    assert "stopping after current battle..." in out
    assert "forced abort." not in out


def test_cooperative_sigint_restores_custom_handler_on_normal_exit(monkeypatch):
    from hw_genie import main, runner

    def custom_handler(signum, frame):
        return None

    installed, state = _patch_sigint(monkeypatch, original=custom_handler)
    with main._cooperative_sigint("stop"):
        assert callable(state["current"])
        assert state["current"] is not custom_handler
    assert state["current"] is custom_handler
    assert installed[-1] is custom_handler
    assert runner.is_cancelled() is False


def test_cooperative_sigint_second_press_forces_sig_dfl_and_exit_130(monkeypatch, capsys):
    import signal

    from hw_genie import main, runner

    def custom_handler(signum, frame):
        return None

    installed, state = _patch_sigint(monkeypatch, original=custom_handler)
    with main._cooperative_sigint("stop now"):
        handler = state["current"]
        assert callable(handler)
        handler(signal.SIGINT, None)
        assert runner.is_cancelled() is True
        with pytest.raises(SystemExit) as exc:
            handler(signal.SIGINT, None)
        assert exc.value.code == 130
        assert state["current"] is signal.SIG_DFL
    # A forced abort keeps SIG_DFL installed so a later Ctrl+C during shutdown
    # cannot raise KeyboardInterrupt inside atexit.
    assert installed[-1] is signal.SIG_DFL
    assert runner.is_cancelled() is False
    assert "forced abort." in capsys.readouterr().out


def test_cooperative_sigint_restores_state_on_exception(monkeypatch):
    import signal

    from hw_genie import main, runner

    installed, _ = _patch_sigint(monkeypatch)
    with pytest.raises(RuntimeError, match="boom"):
        with main._cooperative_sigint("stop"):
            _trigger_sigint()
            raise RuntimeError("boom")
    assert installed[-1] is signal.SIG_DFL
    assert runner.is_cancelled() is False


def test_cooperative_sigint_tolerates_signal_install_failure(monkeypatch):
    import signal

    from hw_genie import main, runner

    def _fail(*args, **kwargs):
        raise ValueError("signal only works in main thread")

    monkeypatch.setattr(signal, "getsignal", _fail)
    monkeypatch.setattr(signal, "signal", _fail)
    with main._cooperative_sigint("stop"):
        assert runner.is_cancelled() is False
    assert runner.is_cancelled() is False


def test_cooperative_sigint_getsignal_failure_skips_restore(monkeypatch):
    import signal

    from hw_genie import main, runner

    installed, _ = _patch_sigint(monkeypatch)

    def _fail_getsignal(*args, **kwargs):
        raise ValueError("signal only works in main thread")

    monkeypatch.setattr(signal, "getsignal", _fail_getsignal)
    with main._cooperative_sigint("stop"):
        assert runner.is_cancelled() is False
    assert len(installed) == 1
    assert callable(installed[0])
    assert runner.is_cancelled() is False


def test_cooperative_sigint_getsignal_failure_forced_abort_skips_restore(monkeypatch):
    import signal

    from hw_genie import main, runner

    installed, _ = _patch_sigint(monkeypatch)

    def _fail_getsignal(*args, **kwargs):
        raise ValueError("signal only works in main thread")

    monkeypatch.setattr(signal, "getsignal", _fail_getsignal)
    with pytest.raises(SystemExit) as exc:
        with main._cooperative_sigint("stop"):
            main._force_abort_sigint({"forced": False})
    assert exc.value.code == 130
    assert len(installed) == 2
    assert callable(installed[0])
    assert installed[1] is signal.SIG_DFL
    assert runner.is_cancelled() is False


def _patch_run_client(monkeypatch, client):
    monkeypatch.setattr("hw_genie.main.HWClient", lambda headers: client)
    monkeypatch.setattr(
        "hw_genie.main._ensure_session",
        lambda args, account=None: {"x-auth-token": "test"},
    )


def _rpc(name: str, response, *, before=None, during=None):
    """Describe one expected RPC; ``before``/``during`` fire before returning the response."""
    return (name, response, before, during)


def _rpc_sequence(monkeypatch, client, mock_call, steps):
    """Dispatch RPCs strictly in the given order, running before/during hooks."""
    index = {"i": 0}

    def fake_call(payload, **kwargs):
        i = index["i"]
        assert i < len(steps), f"unexpected extra RPC #{i}"
        expected_name, response, before, during = steps[i]
        index["i"] += 1
        actual_name = payload["calls"][0]["name"]
        assert actual_name == expected_name, (
            f"RPC #{i}: expected {expected_name}, got {actual_name}"
        )
        if before is not None:
            before()
        if during is not None:
            during()
        return response

    mock_call.side_effect = fake_call
    _patch_run_client(monkeypatch, client)
    return index


def test_cli_run_sigint_between_start_and_end_stops_cleanly(
    mock_client, monkeypatch, capsys
):
    """1st Ctrl+C between start and end: end is sent, next slot skipped (cancelled), rewards claimed, exit 0."""
    import signal

    from hw_genie import runner

    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    set_asgard_raid_team("Alice", _team(slot=3, enabled=False, heroes=(1, 2, 3, 4, 5)))
    installed, state = _patch_sigint(monkeypatch)
    index = _rpc_sequence(
        monkeypatch,
        client,
        mock_call,
        [
            _rpc("clanRaid_getInfo", _ok(_info(attempts=5))),
            _rpc(
                "clanRaid_startBossBattle",
                _ok(_start_detail()),
                before=_trigger_sigint,
            ),
            _rpc("clanRaid_endBossBattle", _ok(_end_detail(10, "r1"))),
            _rpc("clanRaid_farmRatingReward", _reward_ok()),
            _rpc("clanRaid_farmRatingReward", _reward_ok()),
            _rpc("clanRaid_getInfo", _ok(_info(attempts=4, damage=10))),
        ],
    )
    result = _invoke_main(
        ["hw-genie", "asgard-raid", "run", "-a", "Alice"], monkeypatch
    )
    assert result is None
    assert index["i"] == 6
    out = capsys.readouterr().out
    assert "slot 1: damage=" in out
    assert "slot 2: skipped (cancelled)" in out
    assert "slot 3: skipped (disabled)" not in out
    assert "stopping after current battle..." in out
    assert "Interrupted by user (Ctrl+C); stopped cleanly." in out
    assert "Total battle damage: 10" in out
    assert runner.is_cancelled() is False
    assert installed[-1] is signal.SIG_DFL
    assert state["current"] is signal.SIG_DFL


def test_cli_run_sigint_before_team_loop_records_cancelled_skip(
    mock_client, monkeypatch, capsys
):
    """1st Ctrl+C during initial getInfo: slot 1 is skipped (cancelled), no start/end sent, rewards claimed."""
    import signal

    from hw_genie import runner

    client, mock_call = _setup_single_slot(mock_client)
    installed, state = _patch_sigint(monkeypatch)
    index = _rpc_sequence(
        monkeypatch,
        client,
        mock_call,
        [
            _rpc(
                "clanRaid_getInfo", _ok(_info(attempts=5)), before=_trigger_sigint
            ),
            _rpc("clanRaid_farmRatingReward", _reward_ok()),
            _rpc("clanRaid_farmRatingReward", _reward_ok()),
            _rpc("clanRaid_getInfo", _ok(_info(attempts=5))),
        ],
    )
    result = _invoke_main(
        ["hw-genie", "asgard-raid", "run", "-a", "Alice"], monkeypatch
    )
    assert result is None
    assert index["i"] == 4
    out = capsys.readouterr().out
    assert "slot 1: skipped (cancelled)" in out
    assert "Interrupted by user (Ctrl+C); stopped cleanly." in out
    assert runner.is_cancelled() is False
    assert installed[-1] is signal.SIG_DFL
    assert state["current"] is signal.SIG_DFL


def test_cli_run_sigint_during_unresolved_verification_exits_1(
    mock_client, monkeypatch, capsys
):
    """Cancel at unresolved-end verification boundary records error and exits 1 with rewards claimed."""
    import signal

    from hw_genie import runner

    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    installed, state = _patch_sigint(monkeypatch)
    index = _rpc_sequence(
        monkeypatch,
        client,
        mock_call,
        [
            _rpc("clanRaid_getInfo", _ok(_info(attempts=5))),
            _rpc("clanRaid_startBossBattle", _ok(_start_detail())),
            _rpc(
                "clanRaid_endBossBattle",
                _ok(_end_detail(0, "", after_invalid=False)),
                before=_trigger_sigint,
            ),
            _rpc("clanRaid_farmRatingReward", _reward_ok()),
            _rpc("clanRaid_farmRatingReward", _reward_ok()),
            _rpc("clanRaid_getInfo", _ok(_info(attempts=5))),
        ],
    )
    result = _invoke_main(
        ["hw-genie", "asgard-raid", "run", "-a", "Alice"],
        monkeypatch,
        expect_exit=True,
    )
    assert result.value.code == 1
    assert index["i"] == 6
    out, err = capsys.readouterr()
    assert "slot 1: ERROR cancelled after unresolved end" in out
    assert "cancelled after unresolved end" in err
    assert "stopped cleanly" not in out
    assert "slot 2: skipped" not in out
    assert runner.is_cancelled() is False
    assert installed[-1] is signal.SIG_DFL
    assert state["current"] is signal.SIG_DFL


def test_cli_run_sigint_during_verification_rpc_exits_1_without_retry(
    mock_client, monkeypatch, capsys
):
    """Cancel while waiting for the verification getInfo is an unresolved-end error; no retry start is sent."""
    import signal

    client, mock_call = _setup_single_slot(mock_client)
    installed, state = _patch_sigint(monkeypatch)
    index = _rpc_sequence(
        monkeypatch,
        client,
        mock_call,
        [
            _rpc("clanRaid_getInfo", _ok(_info(attempts=5))),
            _rpc("clanRaid_startBossBattle", _ok(_start_detail())),
            _rpc("clanRaid_endBossBattle", _ok(_end_detail(0, "", after_invalid=False))),
            _rpc(
                "clanRaid_getInfo",
                _ok(_info(attempts=5)),
                during=_trigger_sigint,
            ),
            _rpc("clanRaid_farmRatingReward", _reward_ok()),
            _rpc("clanRaid_farmRatingReward", _reward_ok()),
            _rpc("clanRaid_getInfo", _ok(_info(attempts=5))),
        ],
    )
    result = _invoke_main(
        ["hw-genie", "asgard-raid", "run", "-a", "Alice"],
        monkeypatch,
        expect_exit=True,
    )
    assert result.value.code == 1
    assert index["i"] == 7
    out, err = capsys.readouterr()
    assert "slot 1: ERROR cancelled after unresolved end" in out
    assert "cancelled after unresolved end" in err
    assert installed[-1] is signal.SIG_DFL
    assert state["current"] is signal.SIG_DFL


def test_cli_run_sigint_after_verification_result_received_exits_1_without_retry(
    mock_client, monkeypatch, capsys
):
    """Cancel after the verification getInfo result is received records an unresolved-end error without detail."""
    import signal

    import hw_genie.commands.asgard_raid as asgard_raid
    from hw_genie import runner

    client, mock_call = _setup_single_slot(mock_client)
    real_fetch = asgard_raid._fetch_boss_attempts

    def fetch_then_cancel(*args, **kwargs):
        attempts = real_fetch(*args, **kwargs)
        _trigger_sigint()
        return attempts

    monkeypatch.setattr(asgard_raid, "_fetch_boss_attempts", fetch_then_cancel)
    installed, state = _patch_sigint(monkeypatch)
    index = _rpc_sequence(
        monkeypatch,
        client,
        mock_call,
        [
            _rpc("clanRaid_getInfo", _ok(_info(attempts=5))),
            _rpc("clanRaid_startBossBattle", _ok(_start_detail())),
            _rpc("clanRaid_endBossBattle", _ok(_end_detail(0, "", after_invalid=False))),
            _rpc("clanRaid_getInfo", _ok(_info(attempts=5))),
            _rpc("clanRaid_farmRatingReward", _reward_ok()),
            _rpc("clanRaid_farmRatingReward", _reward_ok()),
            _rpc("clanRaid_getInfo", _ok(_info(attempts=5))),
        ],
    )

    result = _invoke_main(
        ["hw-genie", "asgard-raid", "run", "-a", "Alice"],
        monkeypatch,
        expect_exit=True,
    )

    assert result.value.code == 1
    assert index["i"] == 7
    out, err = capsys.readouterr()
    assert "slot 1: ERROR cancelled after unresolved end" in out
    assert "cancelled after unresolved end" in err
    assert "cancelled after unresolved end (" not in err
    assert "retrying" not in out
    assert "clanRaid_startBossBattle" not in [
        call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list[3:]
    ]
    assert runner.is_cancelled() is False
    assert installed[-1] is signal.SIG_DFL
    assert state["current"] is signal.SIG_DFL


def test_cli_run_sigint_after_retry_decision_skips_retry_and_exits_0(
    mock_client, monkeypatch, capsys
):
    """Cancel after retry decision records skipped (cancelled) on retry boundary and exits 0."""
    import signal

    import hw_genie.commands.asgard_raid as asgard_raid
    from hw_genie import runner

    client, mock_call = _setup_single_slot(mock_client)
    set_asgard_raid_team("Alice", _team(slot=2, heroes=(13, 46, 40, 64, 29)))
    real_verify = asgard_raid._verify_unresolved_end

    def verify_then_cancel(*args, **kwargs):
        team_result = real_verify(*args, **kwargs)
        if team_result is None:
            _trigger_sigint()
        return team_result

    monkeypatch.setattr(asgard_raid, "_verify_unresolved_end", verify_then_cancel)
    installed, state = _patch_sigint(monkeypatch)
    index = _rpc_sequence(
        monkeypatch,
        client,
        mock_call,
        [
            _rpc("clanRaid_getInfo", _ok(_info(attempts=5))),
            _rpc("clanRaid_startBossBattle", _ok(_start_detail())),
            _rpc("clanRaid_endBossBattle", _ok(_end_detail(0, "", after_invalid=False))),
            _rpc("clanRaid_getInfo", _ok(_info(attempts=5))),
            _rpc("clanRaid_farmRatingReward", _reward_ok()),
            _rpc("clanRaid_farmRatingReward", _reward_ok()),
            _rpc("clanRaid_getInfo", _ok(_info(attempts=5))),
        ],
    )
    result = _invoke_main(
        ["hw-genie", "asgard-raid", "run", "-a", "Alice"], monkeypatch
    )
    assert result is None
    assert index["i"] == 7
    out = capsys.readouterr().out
    assert "cancelled; stopping before slot 1 retry." in out
    assert "slot 1: skipped (cancelled)" in out
    assert "Interrupted by user (Ctrl+C); stopped cleanly." in out
    assert runner.is_cancelled() is False
    assert installed[-1] is signal.SIG_DFL
    assert state["current"] is signal.SIG_DFL


def test_cli_run_second_sigint_forces_exit_130(monkeypatch, capsys):
    import signal

    from hw_genie import runner

    _register_alice()

    def fake_run(client, **kwargs):
        _trigger_sigint()
        _trigger_sigint()
        return AsgardRaidRunResult(boss="maestro", dry_run=False)

    _patch_run_cli(monkeypatch, fake_run)
    installed, state = _patch_sigint(monkeypatch)
    result = _invoke_main(
        ["hw-genie", "asgard-raid", "run", "-a", "Alice"],
        monkeypatch,
        expect_exit=True,
    )
    assert result.value.code == 130
    out, err = capsys.readouterr()
    assert "forced abort." in out
    assert "Unexpected Error" not in err
    assert runner.is_cancelled() is False
    # A forced abort keeps SIG_DFL installed so a later Ctrl+C during
    # shutdown cannot raise KeyboardInterrupt inside atexit.
    assert installed[-1] is signal.SIG_DFL
    assert state["current"] is signal.SIG_DFL


def test_cli_run_dry_run_unaffected_by_cooperative_sigint(monkeypatch, capsys):
    import signal

    from hw_genie import runner

    _register_alice()
    _patch_run_cli(
        monkeypatch,
        lambda client, **kwargs: AsgardRaidRunResult(boss="maestro", dry_run=True),
    )
    installed, state = _patch_sigint(monkeypatch)
    result = _invoke_main(
        ["hw-genie", "asgard-raid", "run", "-a", "Alice", "--dry-run"],
        monkeypatch,
    )
    assert result is None
    assert installed == []
    assert state["current"] is signal.SIG_DFL
    assert runner.is_cancelled() is False
    out = capsys.readouterr().out
    assert "stopped cleanly" not in out
    assert "stopping after current battle" not in out


# --- import-log boss auto-detection ---------------------------------------


def _import_log_single() -> dict:
    return {
        "11111111": {
            "b1": _battle_entry(100, [1, 2, 3, 4, 5], 6002, {1: 6001}, 1001, 10),
        }
    }


def test_import_teams_from_log_auto_detects_osh(mock_client, capsys):
    client, mock_call = mock_client
    _register_alice()
    mock_call.side_effect = [
        _ok(_info(maestro=False)),
        _ok({"response": {"id": "11111111"}}),
        _ok({"response": _import_log_single()}),
    ]

    result = import_teams_from_log(client, account_alias="Alice")

    assert result.boss == "osh"
    assert result.imported_slots == [1]
    assert [team.slot for team in list_asgard_raid_teams("Alice", "osh")] == [1]
    assert list_asgard_raid_teams("Alice", "maestro") == []
    names = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert names == ["clanRaid_getInfo", "userGetInfo", "clanRaid_logBoss"]
    assert "Auto-detected current Asgard boss: osh (Osh)." in capsys.readouterr().out


def test_import_teams_from_log_auto_detects_maestro(mock_client, capsys):
    client, mock_call = mock_client
    _register_alice()
    mock_call.side_effect = [
        _ok(_info(maestro=True)),
        _ok({"response": _import_log_single()}),
    ]

    result = import_teams_from_log(client, account_alias="Alice", user_id="11111111")

    assert result.boss == "maestro"
    assert result.imported_slots == [1]
    assert [team.slot for team in list_asgard_raid_teams("Alice", "maestro")] == [1]
    names = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert names == ["clanRaid_getInfo", "clanRaid_logBoss"]
    assert "Auto-detected current Asgard boss: maestro (Maestro)." in capsys.readouterr().out


def test_import_teams_from_log_auto_detect_failure_does_not_read_log(mock_client):
    client, mock_call = mock_client
    _register_alice()
    mock_call.side_effect = [_ok({"response": {"shop": {"6": {"buffId": 999}}}})]

    with pytest.raises(AsgardRaidError, match=r"--boss osh or --boss maestro"):
        import_teams_from_log(client, account_alias="Alice")

    assert mock_call.call_count == 1
    assert mock_call.call_args_list[0].args[0]["calls"][0]["name"] == "clanRaid_getInfo"
    assert list_asgard_raid_teams("Alice") == []


def test_import_teams_from_log_explicit_boss_skips_get_info(mock_client):
    client, mock_call = mock_client
    _register_alice()
    mock_call.side_effect = [_ok({"response": _import_log_single()})]

    result = import_teams_from_log(
        client, account_alias="Alice", boss="osh", user_id="11111111"
    )

    assert result.imported_slots == [1]
    assert mock_call.call_count == 1
    assert mock_call.call_args_list[0].args[0]["calls"][0]["name"] == "clanRaid_logBoss"


def test_cli_import_log_without_boss_auto_detects(mock_client, monkeypatch, capsys):
    from hw_genie.main import _build_parser

    client, mock_call = mock_client
    _register_alice()
    assert (
        _build_parser().parse_args(
            ["asgard-raid", "team", "import-log", "-a", "Alice"]
        ).boss
        is None
    )
    mock_call.side_effect = [
        _ok(_info(maestro=True)),
        _ok({"response": _import_log_single()}),
    ]
    _patch_run_client(monkeypatch, client)

    result = _invoke_main(
        [
            "hw-genie",
            "asgard-raid",
            "team",
            "import-log",
            "-a",
            "Alice",
            "--user-id",
            "11111111",
        ],
        monkeypatch,
    )

    assert result is None
    assert "Auto-detected current Asgard boss: maestro (Maestro)." in capsys.readouterr().out
    assert [team.slot for team in list_asgard_raid_teams("Alice", "maestro")] == [1]
    names = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert names == ["clanRaid_getInfo", "clanRaid_logBoss"]


def test_cli_import_log_without_boss_fails_when_week_undetectable(
    mock_client, monkeypatch, capsys
):
    client, mock_call = mock_client
    _register_alice()
    mock_call.side_effect = [_ok({"response": {"shop": {"6": {"buffId": 999}}}})]
    _patch_run_client(monkeypatch, client)

    result = _invoke_main(
        ["hw-genie", "asgard-raid", "team", "import-log", "-a", "Alice"],
        monkeypatch,
        expect_exit=True,
    )

    assert result.value.code == 1
    assert "--boss osh or --boss maestro" in capsys.readouterr().err
    names = [call.args[0]["calls"][0]["name"] for call in mock_call.call_args_list]
    assert names == ["clanRaid_getInfo"]
    assert list_asgard_raid_teams("Alice") == []


# --- team set Library ID validation ---------------------------------------


def _library_info() -> LibraryInfo:
    heroes = (50, 60, 58, 51, 72, 13, 46, 40, 64, 29)
    return LibraryInfo(
        names={
            "hero": {str(hero): f"Hero {hero}" for hero in heroes},
            "heroMaster": {str(hero): f"Hero {hero}" for hero in heroes},
            "pet": {"6005": "Pet 6005"},
        },
        locale="en",
        fetched_at="",
        source={},
    )


def test_validate_team_library_ids_accepts_known_ids():
    validate_team_library_ids(_team(slot=1), library=_library_info())


def test_validate_team_library_ids_rejects_unknown_hero_pet_and_patron():
    info = _library_info()
    with pytest.raises(AsgardRaidError, match=r"unknown hero IDs: \[9001, 9999\]"):
        validate_team_library_ids(
            _team(slot=1, heroes=(50, 9999, 9001, 51, 72)), library=info
        )
    with pytest.raises(AsgardRaidError, match=r"unknown pet/patron IDs: \[7007\]"):
        validate_team_library_ids(_team(slot=1, pet=7007), library=info)
    with pytest.raises(AsgardRaidError, match=r"unknown pet/patron IDs: \[7008\]"):
        validate_team_library_ids(_team(slot=1, favor={50: 7008}), library=info)


def test_validate_team_library_ids_rejects_cross_category_ids():
    heroes = (50, 60, 58, 51, 72)
    info = LibraryInfo(
        names={
            "hero": {
                **{str(hero): f"Hero {hero}" for hero in heroes},
                "4000": "Titan 4000",
                "6000": "Pet 6000",
            },
            "heroMaster": {str(hero): f"Hero {hero}" for hero in heroes},
            "pet": {"6000": "Pet 6000"},
        },
        locale="en",
        fetched_at="",
        source={},
    )
    with pytest.raises(AsgardRaidError, match=r"unknown hero IDs: \[6000\]"):
        validate_team_library_ids(
            _team(slot=1, heroes=(50, 60, 58, 51, 6000)), library=info
        )
    with pytest.raises(AsgardRaidError, match=r"unknown hero IDs: \[4000\]"):
        validate_team_library_ids(
            _team(slot=1, heroes=(50, 60, 58, 51, 4000)), library=info
        )
    with pytest.raises(AsgardRaidError, match=r"unknown pet/patron IDs: \[50\]"):
        validate_team_library_ids(
            _team(slot=1, pet=50, favor={50: 6000}), library=info
        )
    with pytest.raises(AsgardRaidError, match=r"unknown pet/patron IDs: \[50\]"):
        validate_team_library_ids(
            _team(slot=1, pet=6000, favor={50: 50}), library=info
        )
    validate_team_library_ids(
        _team(slot=1, heroes=heroes, pet=6000, favor={50: 6000}), library=info
    )


LIBRARY_CATEGORY_WARNINGS = {
    ("pet", "heroMaster"): (
        "Library cache lacks dedicated pet and hero master categories; "
        "using the merged hero map for those checks."
    ),
    ("pet",): (
        "Library cache lacks a dedicated pet category; "
        "using the merged hero map for pet/patron checks."
    ),
    ("heroMaster",): (
        "Library cache lacks a dedicated hero master category; "
        "using the merged hero map for hero checks."
    ),
}


@pytest.mark.parametrize(
    "missing_categories",
    [("pet",), ("heroMaster",), ("pet", "heroMaster")],
)
def test_validate_team_library_ids_missing_category_keys_warns(
    capsys, missing_categories
):
    heroes = (50, 60, 58, 51, 72)
    names = {
        "hero": {
            **{str(hero): f"Hero {hero}" for hero in heroes},
            "6000": "Pet 6000",
        },
        "pet": {"6000": "Pet 6000"},
        "heroMaster": {str(hero): f"Hero {hero}" for hero in heroes},
    }
    for category in missing_categories:
        del names[category]
    info = LibraryInfo(
        names=names,
        locale="en",
        fetched_at="",
        source={},
    )
    validate_team_library_ids(
        _team(slot=1, heroes=heroes, pet=6000, favor={50: 6000}), library=info
    )
    out = capsys.readouterr().out
    assert Emojis.WARNING in out
    assert LIBRARY_CATEGORY_WARNINGS[missing_categories] in out
    assert "merged hero map" in out
    assert "library sync" in out
    assert out.count(Emojis.WARNING) == 1
    assert "contains no hero names" not in out
    if "pet" not in missing_categories:
        assert "lacks a dedicated pet category" not in out
    if "heroMaster" not in missing_categories:
        assert "lacks a dedicated hero master category" not in out


@pytest.mark.parametrize(
    "empty_categories",
    [("pet",), ("heroMaster",), ("pet", "heroMaster")],
)
def test_validate_team_library_ids_empty_category_maps_warns(capsys, empty_categories):
    heroes = (50, 60, 58, 51, 72)
    names = {
        "hero": {
            **{str(hero): f"Hero {hero}" for hero in heroes},
            "6000": "Pet 6000",
        },
        "pet": {"6000": "Pet 6000"},
        "heroMaster": {str(hero): f"Hero {hero}" for hero in heroes},
    }
    for category in empty_categories:
        names[category] = {}
    info = LibraryInfo(
        names=names,
        locale="en",
        fetched_at="",
        source={},
    )
    validate_team_library_ids(
        _team(slot=1, heroes=heroes, pet=6000, favor={50: 6000}), library=info
    )
    out = capsys.readouterr().out
    assert Emojis.WARNING in out
    assert LIBRARY_CATEGORY_WARNINGS[empty_categories] in out
    assert "merged hero map" in out
    assert "library sync" in out
    assert out.count(Emojis.WARNING) == 1
    assert "contains no hero names" not in out
    if "pet" not in empty_categories:
        assert "lacks a dedicated pet category" not in out
    if "heroMaster" not in empty_categories:
        assert "lacks a dedicated hero master category" not in out


@pytest.mark.parametrize("empty_pet", [True, False])
def test_validate_team_library_ids_missing_pet_without_pet_ids_does_not_warn(
    capsys, empty_pet
):
    heroes = (50, 60, 58, 51, 72)
    names = {
        "hero": {
            **{str(hero): f"Hero {hero}" for hero in heroes},
            "6000": "Pet 6000",
        },
        "heroMaster": {str(hero): f"Hero {hero}" for hero in heroes},
    }
    if empty_pet:
        names["pet"] = {}
    info = LibraryInfo(names=names, locale="en", fetched_at="", source={})
    validate_team_library_ids(
        _team(slot=1, heroes=heroes, pet=None, favor={}), library=info
    )
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "names",
    [
        {},
        {
            "hero": {},
            "heroMaster": {str(hero): f"Hero {hero}" for hero in (50, 60, 58, 51, 72)},
            "pet": {"6000": "Pet 6000"},
        },
    ],
)
def test_validate_team_library_ids_empty_hero_names_skips_validation(capsys, names):
    info = LibraryInfo(names=names, locale="en", fetched_at="", source={})
    validate_team_library_ids(
        _team(slot=1, heroes=(50, 9999, 58, 51, 72), pet=7007, favor={50: 7008}),
        library=info,
    )
    out = capsys.readouterr().out
    assert out.count(Emojis.WARNING) == 1
    assert "Library cache contains no hero names" in out
    assert "skipping hero/pet" in out
    assert "library sync" in out


def test_validate_team_library_ids_missing_cache_warns_and_skips(capsys):
    validate_team_library_ids(_team(slot=1), library=None)
    out = capsys.readouterr().out
    assert "Library cache unavailable" in out
    assert "library sync" in out


def test_cli_team_set_valid_library_ids_saves(monkeypatch, capsys):
    _register_alice()
    monkeypatch.setattr(
        "hw_genie.commands.asgard_raid.load_library", lambda: _library_info()
    )
    _invoke_main(
        [
            "hw-genie", "asgard-raid", "team", "set", "1", "--boss", "maestro",
            "-a", "Alice", "--heroes", "50", "60", "58", "51", "72",
            "--pet", "6005", "--favor", "50=6005",
        ],
        monkeypatch,
    )
    assert list_asgard_raid_teams("Alice", "maestro") == [_team(slot=1)]
    assert "Saved maestro slot 1" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        (["--heroes", "50", "60", "58", "51", "9999"], "unknown hero IDs: [9999]"),
        (
            ["--heroes", "50", "60", "58", "51", "72", "--pet", "7007"],
            "unknown pet/patron IDs: [7007]",
        ),
        (
            ["--heroes", "50", "60", "58", "51", "72", "--favor", "50=7008"],
            "unknown pet/patron IDs: [7008]",
        ),
    ],
)
def test_cli_team_set_unknown_library_ids_rejected(
    monkeypatch, capsys, extra, expected
):
    _register_alice()
    monkeypatch.setattr(
        "hw_genie.commands.asgard_raid.load_library", lambda: _library_info()
    )
    result = _invoke_main(
        [
            "hw-genie", "asgard-raid", "team", "set", "1", "--boss", "maestro",
            "-a", "Alice", *extra,
        ],
        monkeypatch,
        expect_exit=True,
    )
    assert result.value.code == 1
    assert expected in capsys.readouterr().err
    assert list_asgard_raid_teams("Alice", "maestro") == []


def test_cli_team_set_invalid_favor_hero_rejected_before_library_cache(monkeypatch, capsys):
    from hw_genie.main import cmd_asgard_raid_team_set

    _register_alice()

    def _fail_load_library(*args, **kwargs):
        raise AssertionError("load_library must not be called")

    monkeypatch.setattr(
        "hw_genie.commands.asgard_raid.load_library", _fail_load_library
    )
    args = SimpleNamespace(
        account="Alice",
        boss="maestro",
        slot="1",
        heroes=[50, 60, 58, 51, 72],
        pet=None,
        favor=["13=6005"],
        disabled=False,
        memo=None,
    )
    with pytest.raises(AsgardRaidError, match="Favor heroes must be part of the team"):
        cmd_asgard_raid_team_set(args)
    assert capsys.readouterr().out == ""
    assert list_asgard_raid_teams("Alice", "maestro") == []


def test_cli_team_set_missing_library_cache_warns_and_saves(monkeypatch, capsys):
    _register_alice()
    monkeypatch.setattr("hw_genie.commands.asgard_raid.load_library", lambda: None)
    _invoke_main(
        [
            "hw-genie", "asgard-raid", "team", "set", "1", "--boss", "maestro",
            "-a", "Alice", "--heroes", "50", "60", "58", "51", "72",
            "--pet", "6005", "--favor", "50=6005",
        ],
        monkeypatch,
    )
    out = capsys.readouterr().out
    assert "Library cache unavailable" in out
    assert "Saved maestro slot 1" in out
    assert list_asgard_raid_teams("Alice", "maestro") == [_team(slot=1)]
