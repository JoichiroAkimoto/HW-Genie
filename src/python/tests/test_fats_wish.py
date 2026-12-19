from unittest.mock import MagicMock

import pytest

from hw_genie.core.client import ApiAction, ResponseStatus


def test_api_action_has_wheel_of_fortune():
    assert ApiAction.WHEEL_OF_FORTUNE_GET_STATE == "wheelOfFortune_getState"
    assert (
        ApiAction.WHEEL_OF_FORTUNE_GET_SUPER_PRIZES
        == "wheelOfFortune_getSuperPrizes"
    )
    assert ApiAction.WHEEL_OF_FORTUNE_SPIN == "wheelOfFortune_spin"
    assert (
        ApiAction.WHEEL_OF_FORTUNE_START_SUPER_GAME
        == "wheelOfFortune_startSuperGame"
    )
    assert (
        ApiAction.WHEEL_OF_FORTUNE_CHOOSE_SUPER_GAME
        == "wheelOfFortune_chooseSuperGame"
    )


def _res_from(response: dict) -> MagicMock:
    res = MagicMock()
    res.is_success = True
    res.status = ResponseStatus.SUCCESS
    res.detail = {"response": response}
    return res


def _err_res(name: str = "NotEnough") -> MagicMock:
    res = MagicMock()
    res.is_success = False
    res.status = ResponseStatus.ERROR
    res.error_name = name
    return res


def _unexpected_res(name: str = "network_or_parse_error") -> MagicMock:
    res = MagicMock()
    res.is_success = False
    res.status = ResponseStatus.UNEXPECTED
    res.error_name = name
    return res


def _response(
    *,
    state: str = "idle",
    wheel: int = 0,
    tickets: int = 0,
    total_spins: int = 30,
    super_result: dict | None = None,
    spin_results: list | None = None,
    super_game: dict | None = None,
) -> dict:
    return {
        "event": {
            "id": 3115000001,
            "state": state,
            "totalSpins": total_spins,
            "tutorialCompleted": True,
            "superGame": super_game,
        },
        "wheelTicketBalance": wheel,
        "superGameTicketBalance": tickets,
        "spinResults": spin_results or [],
        "superGameResult": super_result,
        "tutorialResources": None,
    }


def _prizes_response() -> dict:
    return {
        "entries": [
            {
                "userId": 1,
                "userName": "Bob",
                "reward": {"coin": {"3961001091": 100}},
                "refusedReward": {"consumable": {"44": 14}},
                "timestamp": 1797642790,
            }
        ]
    }


def _sent_calls(mock_call) -> list[dict]:
    return [call.args[0]["calls"][0] for call in mock_call.call_args_list]


def test_dry_run_only_reads_state_and_prizes(mock_client, mock_sleep, capsys):
    from hw_genie.commands.fats_wish import run_fats_wish

    client, mock_call = mock_client
    mock_call.side_effect = [
        _res_from(_response(state="idle", wheel=25, tickets=2)),
        _res_from(_prizes_response()),
    ]
    result = run_fats_wish(client, dry_run=True, account_alias="Alice")
    calls = _sent_calls(mock_call)
    assert [c["name"] for c in calls] == [
        ApiAction.WHEEL_OF_FORTUNE_GET_STATE,
        ApiAction.WHEEL_OF_FORTUNE_GET_SUPER_PRIZES,
    ]
    assert result.is_failure is False
    assert result.spins == 0
    assert result.super_games == 0
    assert result.wheel_ticket_balance == 25
    assert result.super_game_ticket_balance == 2
    assert len(result.super_prizes) == 1
    out = capsys.readouterr().out
    assert "Would spin 25 Wish Coin(s) in 7 request(s)" in out
    assert "Would play 2 Treasure of Fate game(s)" in out


def test_spin_chunks_by_10_and_remainder_by_1_until_zero(
    mock_client, mock_sleep
):
    from hw_genie.commands.fats_wish import run_fats_wish

    client, mock_call = mock_client
    reward = [{"reward": {"consumable": {"20": 100}}}]
    mock_call.side_effect = [
        _res_from(_response(wheel=12, tickets=0)),
        _res_from(_prizes_response()),
        _res_from(_response(wheel=2, tickets=0, spin_results=reward)),
        _res_from(_response(wheel=1, tickets=0, spin_results=reward)),
        _res_from(_response(wheel=0, tickets=0, spin_results=reward)),
    ]
    result = run_fats_wish(client, account_alias="Alice")
    calls = _sent_calls(mock_call)
    spin_calls = [c for c in calls if c["name"] == ApiAction.WHEEL_OF_FORTUNE_SPIN]
    assert [c["args"]["count"] for c in spin_calls] == [10, 1, 1]
    assert result.spins == 12
    assert result.spin_requests == 3
    assert result.super_games == 0
    assert result.rewards == {"consumable:20": 300}
    assert result.is_failure is False


def test_spin_not_enough_is_clean_stop(mock_client, mock_sleep):
    from hw_genie.commands.fats_wish import run_fats_wish

    client, mock_call = mock_client
    mock_call.side_effect = [
        _res_from(_response(wheel=5, tickets=0)),
        _res_from(_prizes_response()),
        _err_res("NotEnough"),
    ]
    result = run_fats_wish(client, account_alias="Alice")
    assert result.spins == 0
    assert result.failed == 0
    assert result.last_error == "NotEnough"
    assert result.is_failure is False


def test_spin_unexpected_raises_read_error(mock_client, mock_sleep):
    from hw_genie.commands.fats_wish import FatsWishReadError, run_fats_wish

    client, mock_call = mock_client
    mock_call.side_effect = [
        _res_from(_response(wheel=5, tickets=0)),
        _res_from(_prizes_response()),
        _unexpected_res("network_or_parse_error"),
    ]
    with pytest.raises(FatsWishReadError):
        run_fats_wish(client, account_alias="Alice")


def test_super_game_chooses_until_black_box(mock_client, mock_sleep):
    from hw_genie.commands.fats_wish import run_fats_wish

    client, mock_call = mock_client
    choosing = {"currentStep": 0, "forceBlackBox": False}
    mock_call.side_effect = [
        _res_from(_response(state="idle", wheel=0, tickets=1)),
        _res_from(_prizes_response()),
        _res_from(_response(state="choosing", tickets=0, super_game=choosing)),
        _res_from(
            _response(
                state="choosing",
                tickets=0,
                super_game=choosing,
                super_result={"type": "continued", "receivedReward": None},
            )
        ),
        _res_from(
            _response(
                state="idle",
                tickets=0,
                super_result={
                    "type": "blackBox",
                    "receivedReward": {"battlePassExp": {"3096000901": 1000}},
                },
            )
        ),
    ]
    result = run_fats_wish(client, account_alias="Alice")
    calls = _sent_calls(mock_call)
    names = [c["name"] for c in calls]
    assert names == [
        ApiAction.WHEEL_OF_FORTUNE_GET_STATE,
        ApiAction.WHEEL_OF_FORTUNE_GET_SUPER_PRIZES,
        ApiAction.WHEEL_OF_FORTUNE_START_SUPER_GAME,
        ApiAction.WHEEL_OF_FORTUNE_CHOOSE_SUPER_GAME,
        ApiAction.WHEEL_OF_FORTUNE_CHOOSE_SUPER_GAME,
    ]
    choose_calls = [
        c for c in calls if c["name"] == ApiAction.WHEEL_OF_FORTUNE_CHOOSE_SUPER_GAME
    ]
    assert all(c["args"] == {"choice": "blackBox"} for c in choose_calls)
    assert result.super_games == 1
    assert result.choose_calls == 2
    assert result.event_state == "idle"
    assert result.rewards == {"battlePassExp:3096000901": 1000}
    assert result.is_failure is False


def test_resume_choosing_then_spin_and_play_generated_ticket(
    mock_client, mock_sleep
):
    from hw_genie.commands.fats_wish import run_fats_wish

    client, mock_call = mock_client
    choosing = {"currentStep": 0, "forceBlackBox": False}
    mock_call.side_effect = [
        _res_from(_response(state="choosing", wheel=10, tickets=0, super_game=choosing)),
        _res_from(_prizes_response()),
        _res_from(
            _response(
                state="idle",
                wheel=10,
                tickets=0,
                super_result={
                    "type": "blackBox",
                    "receivedReward": {"battlePassExp": {"3096000901": 100}},
                },
            )
        ),
        _res_from(
            _response(
                state="idle",
                wheel=0,
                tickets=1,
                spin_results=[{"reward": {"consumable": {"51": 20}}}],
            )
        ),
        _res_from(_response(state="choosing", tickets=0, super_game=choosing)),
        _res_from(
            _response(
                state="idle",
                tickets=0,
                super_result={
                    "type": "blackBox",
                    "receivedReward": {"battlePassExp": {"3096000901": 1000}},
                },
            )
        ),
    ]
    result = run_fats_wish(client, account_alias="Alice")
    calls = _sent_calls(mock_call)
    assert [c["name"] for c in calls] == [
        ApiAction.WHEEL_OF_FORTUNE_GET_STATE,
        ApiAction.WHEEL_OF_FORTUNE_GET_SUPER_PRIZES,
        ApiAction.WHEEL_OF_FORTUNE_CHOOSE_SUPER_GAME,
        ApiAction.WHEEL_OF_FORTUNE_SPIN,
        ApiAction.WHEEL_OF_FORTUNE_START_SUPER_GAME,
        ApiAction.WHEEL_OF_FORTUNE_CHOOSE_SUPER_GAME,
    ]
    spin = calls[3]
    assert spin["args"] == {"count": 10}
    assert result.spins == 10
    assert result.super_games == 2
    assert result.choose_calls == 2
    assert result.wheel_ticket_balance == 0
    assert result.super_game_ticket_balance == 0
    assert result.rewards == {
        "battlePassExp:3096000901": 1100,
        "consumable:51": 20,
    }
    assert result.is_failure is False


def test_start_not_enough_is_clean_stop(mock_client, mock_sleep):
    from hw_genie.commands.fats_wish import run_fats_wish

    client, mock_call = mock_client
    mock_call.side_effect = [
        _res_from(_response(wheel=0, tickets=1)),
        _res_from(_prizes_response()),
        _err_res("NotEnough"),
    ]
    result = run_fats_wish(client, account_alias="Alice")
    assert result.super_games == 0
    assert result.failed == 0
    assert result.last_error == "NotEnough"
    assert result.is_failure is False


def test_choose_error_marks_failed(mock_client, mock_sleep):
    from hw_genie.commands.fats_wish import run_fats_wish

    client, mock_call = mock_client
    choosing = {"currentStep": 0, "forceBlackBox": False}
    mock_call.side_effect = [
        _res_from(_response(wheel=0, tickets=1)),
        _res_from(_prizes_response()),
        _res_from(_response(state="choosing", tickets=0, super_game=choosing)),
        _err_res("LimitReached"),
    ]
    result = run_fats_wish(client, account_alias="Alice")
    assert result.failed == 1
    assert result.last_error == "LimitReached"
    assert result.super_games == 0
    assert result.is_failure is True


def test_get_state_error_sets_error(mock_client, mock_sleep):
    from hw_genie.commands.fats_wish import run_fats_wish

    client, mock_call = mock_client
    mock_call.side_effect = [_err_res("NotAvailable")]
    result = run_fats_wish(client, account_alias="Alice")
    assert result.error is not None
    assert "NotAvailable" in result.error
    assert result.is_failure is True
    assert mock_call.call_count == 1


def test_prizes_failure_is_warning_only(mock_client, mock_sleep):
    from hw_genie.commands.fats_wish import run_fats_wish

    client, mock_call = mock_client
    mock_call.side_effect = [
        _res_from(_response(wheel=0, tickets=0)),
        _unexpected_res("network_or_parse_error"),
    ]
    result = run_fats_wish(client, dry_run=True, account_alias="Alice")
    assert result.is_failure is False
    assert result.error is None


def _handler_args(dry_run=False, account=None):
    import argparse

    return argparse.Namespace(dry_run=dry_run, account=account)


def _patch_handler(monkeypatch, run_fake):
    import hw_genie.main as main_mod

    monkeypatch.setattr(main_mod, "resolve_account", lambda account: account or "Alice")
    monkeypatch.setattr(
        main_mod, "_ensure_session", lambda args, account=None: {"x-auth-token": "test"}
    )
    monkeypatch.setattr(main_mod, "HWClient", lambda headers: MagicMock())
    monkeypatch.setattr("hw_genie.commands.fats_wish.run_fats_wish", run_fake)
    return main_mod


def test_cmd_fats_wish_success(monkeypatch):
    from hw_genie.commands.fats_wish import FatsWishResult

    seen = {}

    def fake_run(client, dry_run=False, account_alias=None):
        seen.update(dry_run=dry_run, account_alias=account_alias)
        return FatsWishResult(wheel_ticket_balance=0, super_game_ticket_balance=0)

    main_mod = _patch_handler(monkeypatch, fake_run)
    main_mod.cmd_fats_wish(_handler_args(dry_run=False, account="Alice"))
    assert seen == {"dry_run": False, "account_alias": "Alice"}


def test_cmd_fats_wish_failure_raises_cli_error(monkeypatch):
    from hw_genie.commands.fats_wish import FatsWishResult
    from hw_genie.core.client import HWCliError

    main_mod = _patch_handler(
        monkeypatch,
        lambda *a, **k: FatsWishResult(failed=1, last_error="boom"),
    )
    with pytest.raises(HWCliError, match="1 operation\\(s\\) failed"):
        main_mod.cmd_fats_wish(_handler_args())


def test_fats_wish_help_and_multi_parse(monkeypatch, capsys):
    import sys

    import hw_genie.main as main_mod

    monkeypatch.setattr(sys, "argv", ["hw-genie", "fats-wish", "--help"])
    with pytest.raises(SystemExit) as e:
        main_mod.main()
    assert e.value.code == 0
    assert "--dry-run" in capsys.readouterr().out

    args = main_mod._build_parser().parse_args(["multi", "fats-wish", "Alice", "--dry-run"])
    assert args.mode == "fats-wish"
    assert args.accounts == ["Alice"]
    assert args.dry_run is True


def test_summarize_fats_wish_wraps_rewards_in_note(capsys):
    from hw_genie.commands.fats_wish import FatsWishResult
    from hw_genie.core.utils import display_width
    from hw_genie.runner import summarize_fats_wish

    rewards = {f"consumable:{i}": i * 100 for i in range(1, 6)}
    result = FatsWishResult(
        spins=10,
        super_games=1,
        event_state="idle",
        wheel_ticket_balance=0,
        super_game_ticket_balance=0,
        rewards=rewards,
    )
    failed = summarize_fats_wish([("Alice", (result, None))])
    assert failed == 0
    out = capsys.readouterr().out
    assert "🎁 consumable:1 x100, consumable:2 x200" in out
    assert "   consumable:3 x300, consumable:4 x400" in out
    assert "   consumable:5 x500" in out
    assert "consumable:1 x100, consumable:2 x200, consumable:3" not in out
    table_lines = [line for line in out.splitlines() if " | " in line]
    assert table_lines
    assert len({display_width(line) for line in table_lines}) == 1


def test_reward_note_lines_split_when_item_names_are_long():
    from hw_genie.runner import _reward_note_lines

    lines = _reward_note_lines(
        {
            "consumable:VeryLongItemNameNumberOne": 1,
            "consumable:VeryLongItemNameNumberTwo": 2,
        }
    )
    assert len(lines) == 2
    assert lines[0].startswith("🎁 consumable:VeryLongItemNameNumberOne")
    assert lines[1].startswith("   consumable:VeryLongItemNameNumberTwo")


def test_run_log_failure_for_fats_wish():
    from hw_genie.commands.fats_wish import FatsWishResult
    from hw_genie.main import _run_log_account_failure

    ok = FatsWishResult(spins=10, super_games=1)
    assert _run_log_account_failure("fats-wish", ok, None) is None
    clean = FatsWishResult(last_error="NotEnough")
    assert _run_log_account_failure("fats-wish", clean, None) is None
    failed = FatsWishResult(failed=1, last_error="LimitReached")
    assert (
        _run_log_account_failure("fats-wish", failed, None)
        == "1 operation(s) failed"
    )
    errored = FatsWishResult(error="wheelOfFortune_getState failed")
    assert (
        _run_log_account_failure("fats-wish", errored, None)
        == "wheelOfFortune_getState failed"
    )
    assert (
        _run_log_account_failure("fats-wish", "not a result", None)
        == "fats-wish result unavailable"
    )
