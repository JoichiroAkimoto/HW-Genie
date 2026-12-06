"""Survival Campaign command tests.

The command must check ``missionGetAll`` before touching the game, must not
send ``missionEnd`` when the battle simulation fails, and must surface the
server's 200-response ``Invalid battle`` error.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from hw_genie.battle.engine import BattleEstimate, BridgeTimeoutError
from hw_genie.commands.survival import SurvivalTeam, run_survival
from hw_genie.core.client import HWClient, ResponseStatus


def _response(detail=None, *, success=True, error_name=None):
    return MagicMock(
        status=ResponseStatus.SUCCESS if success else ResponseStatus.ERROR,
        is_success=success,
        detail=detail,
        error_name=error_name,
    )


def _mission_get_all(tries: int):
    return _response(
        {
            "response": [
                {
                    "id": 219,
                    "stars": 3,
                    "triesSpent": tries,
                    "resetToday": 0,
                    "attempts": 10,
                    "wins": 10,
                }
            ]
        }
    )


def _team_get_all():
    return _response({"response": {"mission": [46, 58, 13, 37, 60, 6006]}})


def _team_get_favor():
    return _response(
        {
            "response": {
                "mission": {"13": 6002, "37": 6009, "46": 6006, "58": 6005, "60": 6001}
            }
        }
    )


class FakeEngine:
    def __init__(self, estimate=None, error=None):
        self.estimate = estimate
        self.error = error
        self.calls = []

    def calc(self, battle):
        self.calls.append(battle)
        if self.error:
            raise self.error
        return self.estimate


GENUINE_PROGRESS = [
    {"attackers": {"heroes": {"1": {"hp": 100}}}, "defenders": {"heroes": {}}}
]


def _client(**overrides):
    client = HWClient(headers={"x-auth-user-id": "26754937", "x-auth-token": "t"})
    client.sleep = MagicMock()
    client.mission_get_all = MagicMock(side_effect=overrides.get("mission_get_all", [_mission_get_all(0)]))
    client.team_get_all = MagicMock(return_value=overrides.get("team_get_all", _team_get_all()))
    client.team_get_favor = MagicMock(return_value=overrides.get("team_get_favor", _team_get_favor()))
    client.mission_start = MagicMock(return_value=overrides.get("mission_start", _response(
        {
            "response": {
                "seed": 123,
                "type": "mission",
                "defenders": [{}],
                "attackers": {"1": {"id": 1, "hp": 100}},
            }
        }
    )))
    client.mission_end = MagicMock(return_value=overrides.get("mission_end", _response({"response": {"result": {"win": True}}})))
    return client


def test_skips_when_already_done_today():
    client = _client(mission_get_all=[_mission_get_all(1)])
    result = run_survival(client, "Alice", confirm=True)
    assert result.status == ResponseStatus.SKIPPED
    assert result.tries_spent == 1
    client.team_get_all.assert_not_called()
    client.mission_start.assert_not_called()
    client.mission_end.assert_not_called()


def test_malformed_tries_spent_refuses_to_start():
    client = _client(
        mission_get_all=[
            _response({"response": [{"id": 219, "stars": 3, "triesSpent": "unknown"}]})
        ]
    )
    result = run_survival(client, "Alice", confirm=True)
    assert result.status == ResponseStatus.ERROR
    assert "triesSpent" in result.error
    client.team_get_all.assert_not_called()
    client.mission_start.assert_not_called()


def test_dry_run_checks_availability_and_team_only():
    client = _client()
    result = run_survival(client, "Alice", dry_run=True, confirm=True)
    assert result.status == ResponseStatus.SUCCESS
    assert result.team == SurvivalTeam(
        heroes=[46, 58, 13, 37, 60],
        pet=6006,
        favor={"13": 6002, "37": 6009, "46": 6006, "58": 6005, "60": 6001},
    )
    client.mission_start.assert_not_called()
    client.mission_end.assert_not_called()


def test_success_starts_simulates_and_ends(monkeypatch):
    client = _client(
        mission_get_all=[_mission_get_all(0), _mission_get_all(1)],
    )
    engine = FakeEngine(BattleEstimate(win=True, stars=3, progress=GENUINE_PROGRESS))
    monkeypatch.setattr("hw_genie.commands.survival._bridge_health_ok", lambda *a, **k: True)

    result = run_survival(
        client,
        "Alice",
        confirm=True,
        engine_factory=lambda **kwargs: engine,
    )

    assert result.status == ResponseStatus.SUCCESS
    assert result.win is True
    assert result.stars == 3
    assert result.tries_spent == 1
    assert engine.calls[0]["battleConfig"] == "get_pve"
    client.mission_start.assert_called_once_with(
        219,
        [46, 58, 13, 37, 60],
        pet=6006,
        favor={"13": 6002, "37": 6009, "46": 6006, "58": 6005, "60": 6001},
    )
    client.mission_end.assert_called_once_with(
        219,
        {"win": True, "stars": 3},
        GENUINE_PROGRESS,
    )


def test_custom_battle_config_is_forwarded_to_bridge(monkeypatch):
    client = _client(mission_get_all=[_mission_get_all(0), _mission_get_all(1)])
    engine = FakeEngine(BattleEstimate(win=True, stars=3, progress=GENUINE_PROGRESS))
    monkeypatch.setattr("hw_genie.commands.survival._bridge_health_ok", lambda *a, **k: True)

    result = run_survival(
        client,
        "Alice",
        confirm=True,
        battle_config="get_missionBoss",
        engine_factory=lambda **kwargs: engine,
    )

    assert result.status == ResponseStatus.SUCCESS
    assert engine.calls[0]["battleConfig"] == "get_missionBoss"


def test_bridge_timeout_does_not_send_mission_end(monkeypatch):
    client = _client()
    engine = FakeEngine(error=BridgeTimeoutError("userscript did not answer"))
    monkeypatch.setattr("hw_genie.commands.survival._bridge_health_ok", lambda *a, **k: True)

    result = run_survival(
        client,
        "Alice",
        confirm=True,
        engine_factory=lambda **kwargs: engine,
    )

    assert result.status == ResponseStatus.ERROR
    assert "battle bridge failed" in result.error
    client.mission_start.assert_called_once()
    client.mission_end.assert_not_called()


def test_empty_progress_does_not_send_mission_end(monkeypatch):
    client = _client()
    engine = FakeEngine(BattleEstimate(win=False, stars=0, progress=[], diag="ordinal drift"))
    monkeypatch.setattr("hw_genie.commands.survival._bridge_health_ok", lambda *a, **k: True)

    result = run_survival(
        client,
        "Alice",
        confirm=True,
        engine_factory=lambda **kwargs: engine,
    )

    assert result.status == ResponseStatus.ERROR
    assert "empty or dummy progress" in result.error
    assert "ordinal drift" in result.error
    client.mission_end.assert_not_called()


def test_invalid_battle_is_reported(monkeypatch):
    client = _client(
        mission_end=_response({"response": {"error": "Invalid battle", "serverVersion": 304}}),
    )
    engine = FakeEngine(BattleEstimate(win=True, stars=3, progress=GENUINE_PROGRESS))
    monkeypatch.setattr("hw_genie.commands.survival._bridge_health_ok", lambda *a, **k: True)

    result = run_survival(
        client,
        "Alice",
        confirm=True,
        engine_factory=lambda **kwargs: engine,
    )

    assert result.status == ResponseStatus.ERROR
    assert "Invalid battle" in result.error


def test_unreachable_bridge_does_not_start_mission(monkeypatch):
    client = _client()
    monkeypatch.setattr("hw_genie.commands.survival._bridge_health_ok", lambda *a, **k: False)

    result = run_survival(client, "Alice", confirm=True)

    assert result.status == ResponseStatus.ERROR
    assert "not reachable" in result.error
    client.mission_start.assert_not_called()
    client.mission_end.assert_not_called()


def test_missing_mission_team_is_an_error():
    client = _client(team_get_all=_response({"response": {}}))
    result = run_survival(client, "Alice", confirm=True)
    assert result.status == ResponseStatus.ERROR
    assert "mission team" in result.error
    client.mission_start.assert_not_called()


def test_mission_start_failure_is_reported(monkeypatch):
    client = _client(mission_start=_response({"name": "NotEnough"}, success=False, error_name="NotEnough"))
    monkeypatch.setattr("hw_genie.commands.survival._bridge_health_ok", lambda *a, **k: True)
    result = run_survival(client, "Alice", confirm=True)
    assert result.status == ResponseStatus.ERROR
    assert "missionStart failed" in result.error
    client.mission_end.assert_not_called()


def test_cancelled_confirmation_sends_nothing(monkeypatch):
    client = _client()
    monkeypatch.setattr("builtins.input", lambda *a, **k: "n")
    result = run_survival(client, "Alice", confirm=False)
    assert result.status == ResponseStatus.SKIPPED
    assert "cancelled" in result.error
    client.mission_start.assert_not_called()
    client.mission_end.assert_not_called()


def test_dummy_loss_with_nonempty_progress_does_not_send_mission_end(monkeypatch):
    """The userscript dummy loss has one empty round plus a diagnostic."""
    client = _client()
    engine = FakeEngine(
        BattleEstimate(
            win=False,
            stars=0,
            progress=[{"attackers": {"heroes": {}}, "defenders": {"heroes": {}}}],
            diag="ordinal drift",
        )
    )
    monkeypatch.setattr("hw_genie.commands.survival._bridge_health_ok", lambda *a, **k: True)

    result = run_survival(
        client,
        "Alice",
        confirm=True,
        engine_factory=lambda **kwargs: engine,
    )

    assert result.status == ResponseStatus.ERROR
    assert "empty or dummy progress" in result.error
    assert "ordinal drift" in result.error
    assert result.tries_spent == 0
    client.mission_end.assert_not_called()


def test_post_check_zero_tries_is_an_error(monkeypatch):
    client = _client(mission_get_all=[_mission_get_all(0), _mission_get_all(0)])
    engine = FakeEngine(BattleEstimate(win=True, stars=3, progress=GENUINE_PROGRESS))
    monkeypatch.setattr("hw_genie.commands.survival._bridge_health_ok", lambda *a, **k: True)

    result = run_survival(
        client,
        "Alice",
        confirm=True,
        engine_factory=lambda **kwargs: engine,
    )

    assert result.status == ResponseStatus.ERROR
    assert "triesSpent is still 0" in result.error
    assert result.tries_spent == 0
    client.mission_end.assert_called_once()


def test_post_check_unreadable_tries_is_an_error(monkeypatch):
    client = _client(
        mission_get_all=[
            _mission_get_all(0),
            _response({"response": [{"id": 219, "triesSpent": "unknown"}]}),
        ]
    )
    engine = FakeEngine(BattleEstimate(win=True, stars=3, progress=GENUINE_PROGRESS))
    monkeypatch.setattr("hw_genie.commands.survival._bridge_health_ok", lambda *a, **k: True)

    result = run_survival(
        client,
        "Alice",
        confirm=True,
        engine_factory=lambda **kwargs: engine,
    )

    assert result.status == ResponseStatus.ERROR
    assert "could not be read" in result.error
    assert result.tries_spent is None
    client.mission_end.assert_called_once()


def test_mission_start_embedded_error_is_reported(monkeypatch):
    client = _client(mission_start=_response({"response": {"error": "Already started"}}))
    monkeypatch.setattr("hw_genie.commands.survival._bridge_health_ok", lambda *a, **k: True)

    result = run_survival(client, "Alice", confirm=True)

    assert result.status == ResponseStatus.ERROR
    assert "missionStart returned an error" in result.error
    assert "Already started" in result.error
    client.mission_end.assert_not_called()


@pytest.mark.parametrize(
    "start_detail",
    [
        {},
        {"response": {}},
        {"response": {"seed": 123, "defenders": [{}], "attackers": {}}},
        {"response": {"seed": 123, "attackers": {"1": {"id": 1}}}},
        {"response": {"defenders": [{}], "attackers": {"1": {"id": 1}}}},
    ],
)
def test_mission_start_unusable_battle_is_an_error(monkeypatch, start_detail):
    client = _client(mission_start=_response(start_detail))
    monkeypatch.setattr("hw_genie.commands.survival._bridge_health_ok", lambda *a, **k: True)

    result = run_survival(client, "Alice", confirm=True)

    assert result.status == ResponseStatus.ERROR
    assert "unusable battle" in result.error or "missing battle" in result.error
    client.mission_end.assert_not_called()


def test_team_get_favor_failure_aborts_before_start():
    client = _client(
        team_get_favor=_response({}, success=False, error_name="ServerError"),
    )

    result = run_survival(client, "Alice", confirm=True)

    assert result.status == ResponseStatus.ERROR
    assert "teamGetFavor failed" in result.error
    client.mission_start.assert_not_called()
    client.mission_end.assert_not_called()


def test_favor_is_filtered_to_selected_heroes():
    favor = _response(
        {
            "response": {
                "mission": {
                    "13": 6002,
                    "37": 6009,
                    "46": 6006,
                    "58": 6005,
                    "60": 6001,
                    "99": 6003,
                }
            }
        }
    )
    client = _client(team_get_favor=favor)

    result = run_survival(client, "Alice", dry_run=True, confirm=True)

    assert result.status == ResponseStatus.SUCCESS
    assert result.team is not None
    assert "99" not in result.team.favor
    assert result.team.favor == {"13": 6002, "37": 6009, "46": 6006, "58": 6005, "60": 6001}


def test_missing_favor_entries_warn(capsys):
    client = _client(team_get_favor=_response({"response": {"mission": {"13": 6002}}}))

    result = run_survival(client, "Alice", dry_run=True, confirm=True)

    out = capsys.readouterr().out
    assert "has no entry for heroes" in out
    assert result.team is not None
    assert result.team.favor == {"13": 6002}


def test_missing_user_id_aborts_before_mission_start(monkeypatch):
    client = _client()
    client.headers = {"x-auth-token": "t"}
    monkeypatch.setattr("hw_genie.commands.survival._bridge_health_ok", lambda *a, **k: True)

    result = run_survival(client, "Alice", confirm=True)

    assert result.status == ResponseStatus.ERROR
    assert "x-auth-user-id" in result.error
    client.mission_start.assert_not_called()
    client.mission_end.assert_not_called()


@pytest.mark.parametrize(
    "mission",
    [
        [46, 58, 13, 37, 0],
        [46, 58, 13, 37, -1],
        [46, 58, 13, 37, 6006, 6007],
    ],
)
def test_invalid_mission_team_ids_are_rejected(mission):
    client = _client(team_get_all=_response({"response": {"mission": mission}}))

    result = run_survival(client, "Alice", confirm=True)

    assert result.status == ResponseStatus.ERROR
    assert "non-positive" in result.error or "at most one pet" in result.error
    client.mission_start.assert_not_called()


def test_client_mission_start_and_end_payloads_use_no_retries():
    client = HWClient(headers={"x-auth-user-id": "123"})
    client.call = MagicMock()

    client.mission_start(219, [1, 2, 3, 4, 5], pet=6006, favor={1: 6002})
    start_args, start_kwargs = client.call.call_args
    assert start_kwargs == {"max_retries": 0}
    start_call = start_args[0]["calls"][0]
    assert start_call["name"] == "missionStart"
    assert start_call["args"] == {
        "id": 219,
        "heroes": [1, 2, 3, 4, 5],
        "pet": 6006,
        "favor": {"1": 6002},
    }

    client.call.reset_mock()
    client.mission_end(219, {"win": True, "stars": 3}, [{"attackers": {"heroes": {}}}])
    end_args, end_kwargs = client.call.call_args
    assert end_kwargs == {"max_retries": 0}
    end_call = end_args[0]["calls"][0]
    assert end_call["name"] == "missionEnd"
    assert end_call["args"] == {
        "id": 219,
        "result": {"win": True, "stars": 3},
        "progress": [{"attackers": {"heroes": {}}}],
    }
