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
                "timestamp": 1700000000,
            }
        ]
    }


def _sent_calls(mock_call) -> list[dict]:
    return [call.args[0]["calls"][0] for call in mock_call.call_args_list]


def test_dry_run_only_reads_state_and_prizes(mock_client, mock_sleep, capsys):
    from hw_genie.commands.fates_wish import run_fates_wish

    client, mock_call = mock_client
    mock_call.side_effect = [
        _res_from(_response(state="idle", wheel=25, tickets=2)),
        _res_from(_prizes_response()),
    ]
    result = run_fates_wish(client, dry_run=True, account_alias="Alice")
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


def test_dry_run_choosing_with_zero_vault_completes_in_progress_game(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.fates_wish import run_fates_wish

    client, mock_call = mock_client
    choosing = {"currentStep": 0, "forceBlackBox": False}
    mock_call.side_effect = [
        _res_from(
            _response(
                state="choosing",
                wheel=0,
                tickets=0,
                super_game=choosing,
            )
        ),
        _res_from(_prizes_response()),
    ]
    result = run_fates_wish(client, dry_run=True, account_alias="Alice")
    calls = _sent_calls(mock_call)
    assert [c["name"] for c in calls] == [
        ApiAction.WHEEL_OF_FORTUNE_GET_STATE,
        ApiAction.WHEEL_OF_FORTUNE_GET_SUPER_PRIZES,
    ]
    assert result.is_failure is False
    out = capsys.readouterr().out
    assert "would complete 1 in-progress game" in out
    assert "No Vault of Fate remaining after the in-progress game." in out
    assert "No Vault of Fate to play." not in out


def test_dry_run_choosing_with_vault_counts_in_progress_plus_tickets(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.fates_wish import run_fates_wish

    client, mock_call = mock_client
    choosing = {"currentStep": 0, "forceBlackBox": False}
    mock_call.side_effect = [
        _res_from(
            _response(
                state="choosing",
                wheel=0,
                tickets=2,
                super_game=choosing,
            )
        ),
        _res_from(_prizes_response()),
    ]
    result = run_fates_wish(client, dry_run=True, account_alias="Alice")
    calls = _sent_calls(mock_call)
    assert [c["name"] for c in calls] == [
        ApiAction.WHEEL_OF_FORTUNE_GET_STATE,
        ApiAction.WHEEL_OF_FORTUNE_GET_SUPER_PRIZES,
    ]
    assert result.is_failure is False
    out = capsys.readouterr().out
    assert "would complete 1 in-progress game" in out
    assert "Then would play 2 additional Treasure of Fate game(s)" in out
    assert "total 3 game(s)" in out
    assert "No Vault of Fate to play." not in out
    assert "No Vault of Fate remaining" not in out


def test_spin_chunks_by_10_and_remainder_by_1_until_zero(
    mock_client, mock_sleep
):
    from hw_genie.commands.fates_wish import run_fates_wish

    client, mock_call = mock_client
    reward = [{"reward": {"consumable": {"20": 100}}}]
    mock_call.side_effect = [
        _res_from(_response(wheel=12, tickets=0)),
        _res_from(_prizes_response()),
        _res_from(_response(wheel=2, tickets=0, spin_results=reward)),
        _res_from(_response(wheel=1, tickets=0, spin_results=reward)),
        _res_from(_response(wheel=0, tickets=0, spin_results=reward)),
    ]
    result = run_fates_wish(client, account_alias="Alice")
    calls = _sent_calls(mock_call)
    spin_calls = [c for c in calls if c["name"] == ApiAction.WHEEL_OF_FORTUNE_SPIN]
    assert [c["args"]["count"] for c in spin_calls] == [10, 1, 1]
    assert result.spins == 12
    assert result.spin_requests == 3
    assert result.super_games == 0
    assert result.rewards == {"consumable:20": 300}
    assert result.is_failure is False


def test_spin_not_enough_is_clean_stop(mock_client, mock_sleep, capsys):
    from hw_genie.commands.fates_wish import run_fates_wish

    client, mock_call = mock_client
    mock_call.side_effect = [
        _res_from(_response(wheel=5, tickets=0)),
        _res_from(_prizes_response()),
        _err_res("NotEnough"),
    ]
    result = run_fates_wish(client, account_alias="Alice")
    assert result.spins == 0
    assert result.failed == 0
    assert result.spin_requests == 1
    assert result.last_error == "NotEnough"
    assert result.is_failure is False
    out = capsys.readouterr().out
    assert "Spins: 0 coin(s) in 1 request(s)" in out


def test_spin_choosing_finishes_then_resumes_remaining_spins(
    mock_client, mock_sleep
):
    from hw_genie.commands.fates_wish import run_fates_wish

    client, mock_call = mock_client
    choosing = {"currentStep": 0, "forceBlackBox": False}
    ongoing = {
        "type": "continued",
        "receivedReward": None,
    }
    mock_call.side_effect = [
        _res_from(_response(state="idle", wheel=20, tickets=0)),
        _res_from(_prizes_response()),
        _res_from(
            _response(
                state="choosing",
                wheel=10,
                tickets=0,
                super_game=choosing,
                super_result=ongoing,
                spin_results=[{"reward": {"consumable": {"20": 100}}}],
            )
        ),
        _res_from(
            _response(
                state="idle",
                wheel=10,
                tickets=0,
                super_result={
                    "type": "blackBox",
                    "receivedReward": {"consumable": {"9": 100}},
                },
            )
        ),
        _res_from(
            _response(
                state="idle",
                wheel=0,
                tickets=0,
                spin_results=[{"reward": {"consumable": {"20": 100}}}],
            )
        ),
    ]
    result = run_fates_wish(client, account_alias="Alice")
    calls = _sent_calls(mock_call)
    assert [c["name"] for c in calls] == [
        ApiAction.WHEEL_OF_FORTUNE_GET_STATE,
        ApiAction.WHEEL_OF_FORTUNE_GET_SUPER_PRIZES,
        ApiAction.WHEEL_OF_FORTUNE_SPIN,
        ApiAction.WHEEL_OF_FORTUNE_CHOOSE_SUPER_GAME,
        ApiAction.WHEEL_OF_FORTUNE_SPIN,
    ]
    assert result.spins == 20
    assert result.spin_requests == 2
    assert result.super_games == 1
    assert result.choose_calls == 1
    assert result.event_state == "idle"
    assert result.wheel_ticket_balance == 0
    assert result.super_game_ticket_balance == 0
    assert result.rewards == {
        "consumable:20": 200,
        "consumable:9": 100,
    }
    assert result.is_failure is False


def test_spin_unexpected_raises_read_error(mock_client, mock_sleep):
    from hw_genie.commands.fates_wish import FatesWishReadError, run_fates_wish

    client, mock_call = mock_client
    mock_call.side_effect = [
        _res_from(_response(wheel=5, tickets=0)),
        _res_from(_prizes_response()),
        _unexpected_res("network_or_parse_error"),
    ]
    with pytest.raises(FatesWishReadError):
        run_fates_wish(client, account_alias="Alice")


def test_super_game_chooses_until_black_box(mock_client, mock_sleep):
    from hw_genie.commands.fates_wish import run_fates_wish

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
    result = run_fates_wish(client, account_alias="Alice")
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
    from hw_genie.commands.fates_wish import run_fates_wish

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
    result = run_fates_wish(client, account_alias="Alice")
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
    from hw_genie.commands.fates_wish import run_fates_wish

    client, mock_call = mock_client
    mock_call.side_effect = [
        _res_from(_response(wheel=0, tickets=1)),
        _res_from(_prizes_response()),
        _err_res("NotEnough"),
    ]
    result = run_fates_wish(client, account_alias="Alice")
    assert result.super_games == 0
    assert result.failed == 0
    assert result.last_error == "NotEnough"
    assert result.is_failure is False


def test_start_non_not_enough_error_marks_failed(mock_client, mock_sleep):
    from hw_genie.commands.fates_wish import run_fates_wish

    client, mock_call = mock_client
    mock_call.side_effect = [
        _res_from(_response(wheel=0, tickets=1)),
        _res_from(_prizes_response()),
        _err_res("LimitReached"),
    ]
    result = run_fates_wish(client, account_alias="Alice")
    assert result.super_games == 0
    assert result.failed == 1
    assert result.last_error == "LimitReached"
    assert result.is_failure is True


@pytest.mark.parametrize("phase", ["start", "choose"])
def test_super_game_unexpected_raises_read_error(
    mock_client, mock_sleep, phase
):
    from hw_genie.commands.fates_wish import FatesWishReadError, run_fates_wish

    client, mock_call = mock_client
    choosing = {"currentStep": 0, "forceBlackBox": False}
    if phase == "start":
        mock_call.side_effect = [
            _res_from(_response(wheel=0, tickets=1)),
            _res_from(_prizes_response()),
            _unexpected_res("network_or_parse_error"),
        ]
    else:
        mock_call.side_effect = [
            _res_from(
                _response(state="choosing", wheel=0, tickets=0, super_game=choosing)
            ),
            _res_from(_prizes_response()),
            _unexpected_res("network_or_parse_error"),
        ]
    with pytest.raises(FatesWishReadError):
        run_fates_wish(client, account_alias="Alice")


@pytest.mark.parametrize("error_name", ["NotEnough", "LimitReached"])
def test_choose_error_marks_failed(mock_client, mock_sleep, error_name):
    from hw_genie.commands.fates_wish import run_fates_wish

    client, mock_call = mock_client
    choosing = {"currentStep": 0, "forceBlackBox": False}
    mock_call.side_effect = [
        _res_from(_response(wheel=0, tickets=1)),
        _res_from(_prizes_response()),
        _res_from(_response(state="choosing", tickets=0, super_game=choosing)),
        _err_res(error_name),
    ]
    result = run_fates_wish(client, account_alias="Alice")
    assert result.failed == 1
    assert result.last_error == error_name
    assert result.super_games == 0
    assert result.rewards == {}
    assert result.is_failure is True


def test_get_state_error_sets_error(mock_client, mock_sleep):
    from hw_genie.commands.fates_wish import run_fates_wish

    client, mock_call = mock_client
    mock_call.side_effect = [_err_res("NotAvailable")]
    result = run_fates_wish(client, account_alias="Alice")
    assert result.error is not None
    assert "NotAvailable" in result.error
    assert result.is_failure is True
    assert mock_call.call_count == 1


def test_get_state_unexpected_sets_error(mock_client, mock_sleep):
    from hw_genie.commands.fates_wish import run_fates_wish

    client, mock_call = mock_client
    mock_call.side_effect = [_unexpected_res("network_or_parse_error")]
    result = run_fates_wish(client, account_alias="Alice")
    assert result.error is not None
    assert "wheelOfFortune_getState" in result.error
    assert result.is_failure is True
    assert mock_call.call_count == 1


def test_prizes_failure_is_warning_only(mock_client, mock_sleep, capsys):
    from hw_genie.commands.fates_wish import run_fates_wish

    client, mock_call = mock_client
    mock_call.side_effect = [
        _res_from(_response(wheel=0, tickets=0)),
        _unexpected_res("network_or_parse_error"),
    ]
    result = run_fates_wish(client, dry_run=True, account_alias="Alice")
    assert result.is_failure is False
    assert result.error is None
    assert result.super_prizes_fetched is False
    out = capsys.readouterr().out
    assert "Failed to fetch super prizes" in out
    assert "Super prize entries: -" in out
    assert "Super prize entries: 0" not in out


@pytest.mark.parametrize(
    "response",
    [
        {},
        {"entries": None},
        {"entries": "bad"},
        {"entries": {"x": 1}},
        {"entries": ["bad"]},
        {"entries": [{"userId": 1}, "bad"]},
    ],
)
def test_fetch_super_prizes_malformed_raises_read_error(
    mock_client, mock_sleep, response
):
    from hw_genie.commands.fates_wish import (
        FatesWishReadError,
        fetch_super_prizes,
    )

    client, mock_call = mock_client
    mock_call.side_effect = [_res_from(response)]
    with pytest.raises(FatesWishReadError):
        fetch_super_prizes(client)


def test_prizes_malformed_is_warning_only_and_unavailable(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.fates_wish import run_fates_wish

    client, mock_call = mock_client
    mock_call.side_effect = [
        _res_from(_response(wheel=0, tickets=0)),
        _res_from({"entries": "bad"}),
    ]
    result = run_fates_wish(client, dry_run=True, account_alias="Alice")
    assert result.is_failure is False
    assert result.super_prizes_fetched is False
    out = capsys.readouterr().out
    assert "Failed to fetch super prizes" in out
    assert "Super prize entries: -" in out


def test_total_spins_null_is_not_shown_as_zero(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.fates_wish import run_fates_wish

    client, mock_call = mock_client
    state = _response(state="idle", wheel=0, tickets=0, total_spins=None)
    mock_call.side_effect = [
        _res_from(state),
        _res_from({"entries": []}),
    ]
    result = run_fates_wish(client, dry_run=True, account_alias="Alice")
    assert result.total_spins is None
    out = capsys.readouterr().out
    assert "total spins: -" in out
    assert "total spins: 0" not in out
    assert "Super prize entries: 0" in out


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
    monkeypatch.setattr("hw_genie.commands.fates_wish.run_fates_wish", run_fake)
    return main_mod


def test_cmd_fates_wish_success(monkeypatch):
    from hw_genie.commands.fates_wish import FatesWishResult

    seen = {}

    def fake_run(client, dry_run=False, account_alias=None):
        seen.update(dry_run=dry_run, account_alias=account_alias)
        return FatesWishResult(wheel_ticket_balance=0, super_game_ticket_balance=0)

    main_mod = _patch_handler(monkeypatch, fake_run)
    main_mod.cmd_fates_wish(_handler_args(dry_run=False, account="Alice"))
    assert seen == {"dry_run": False, "account_alias": "Alice"}


def test_cmd_fates_wish_passes_resolved_alias_when_account_omitted(monkeypatch):
    from hw_genie.commands.fates_wish import FatesWishResult

    seen = {}
    resolved_calls = []

    def fake_run(client, dry_run=False, account_alias=None):
        seen.update(dry_run=dry_run, account_alias=account_alias)
        return FatesWishResult(wheel_ticket_balance=0, super_game_ticket_balance=0)

    main_mod = _patch_handler(monkeypatch, fake_run)

    def fake_resolve(account):
        resolved_calls.append(account)
        return "Alice"

    monkeypatch.setattr(main_mod, "resolve_account", fake_resolve)
    main_mod.cmd_fates_wish(_handler_args(dry_run=False, account=None))
    assert resolved_calls == [None]
    assert seen == {"dry_run": False, "account_alias": "Alice"}


def _patch_main_for_real_run(monkeypatch, client):
    import hw_genie.main as main_mod

    monkeypatch.setattr(main_mod, "resolve_account", lambda account: account or "Alice")
    monkeypatch.setattr(
        main_mod, "_ensure_session", lambda args, account=None: {"x-auth-token": "test"}
    )
    monkeypatch.setattr(main_mod, "HWClient", lambda headers: client)
    monkeypatch.setattr("hw_genie.core.database.init_db", lambda **kwargs: None)
    monkeypatch.setattr(
        "hw_genie.core.database.install_token_masking_filter", lambda: None
    )
    monkeypatch.setattr(main_mod, "setup_logging", lambda debug=False, quiet=False: None)
    return main_mod


def test_main_fates_wish_get_state_unexpected_exits_1(monkeypatch, capsys):
    """getState の UNEXPECTED は result.error になり、CLI は終了コード1・stderr になる。"""
    client = MagicMock()
    client.call.return_value = _unexpected_res("network_or_parse_error")
    main_mod = _patch_main_for_real_run(monkeypatch, client)

    with pytest.raises(SystemExit) as exc:
        main_mod.main(["fates-wish", "-a", "Alice"])

    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "Fate's Wish failed:" in err
    assert "wheelOfFortune_getState" in err
    assert "Unexpected Error" not in err


def test_main_fates_wish_spin_unexpected_exits_1(monkeypatch, capsys):
    """spin の通信・パース失敗は FatesWishReadError として main() で終了コード1になる。"""
    client = MagicMock()
    client.sleep = MagicMock()
    client.call.side_effect = [
        _res_from(_response(wheel=10, tickets=0)),
        _res_from(_prizes_response()),
        _unexpected_res("network_or_parse_error"),
    ]
    main_mod = _patch_main_for_real_run(monkeypatch, client)

    with pytest.raises(SystemExit) as exc:
        main_mod.main(["fates-wish", "-a", "Alice"])

    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "❌" in err
    assert "wheelOfFortune_spin" in err
    assert "Unexpected Error" not in err


def test_cmd_fates_wish_failure_raises_cli_error(monkeypatch):
    from hw_genie.commands.fates_wish import FatesWishResult
    from hw_genie.core.client import HWCliError

    main_mod = _patch_handler(
        monkeypatch,
        lambda *a, **k: FatesWishResult(failed=1, last_error="LimitReached"),
    )
    with pytest.raises(HWCliError, match="Fate's Wish failed: LimitReached"):
        main_mod.cmd_fates_wish(_handler_args())


def test_cmd_fates_wish_failure_falls_back_to_count(monkeypatch):
    from hw_genie.commands.fates_wish import FatesWishResult
    from hw_genie.core.client import HWCliError

    main_mod = _patch_handler(
        monkeypatch,
        lambda *a, **k: FatesWishResult(failed=2),
    )
    with pytest.raises(HWCliError, match="Fate's Wish failed: 2 operation\\(s\\) failed"):
        main_mod.cmd_fates_wish(_handler_args())


def test_cmd_fates_wish_error_result_raises_cli_error(monkeypatch):
    from hw_genie.commands.fates_wish import FatesWishResult
    from hw_genie.core.client import HWCliError

    main_mod = _patch_handler(
        monkeypatch,
        lambda *a, **k: FatesWishResult(
            error="wheelOfFortune_getState failed (NotAvailable)"
        ),
    )
    with pytest.raises(
        HWCliError,
        match="Fate's Wish failed: wheelOfFortune_getState failed \\(NotAvailable\\)",
    ):
        main_mod.cmd_fates_wish(_handler_args())


def test_fates_wish_help_and_multi_parse(monkeypatch, capsys):
    import sys

    import hw_genie.main as main_mod

    monkeypatch.setattr(sys, "argv", ["hw-genie", "fates-wish", "--help"])
    with pytest.raises(SystemExit) as e:
        main_mod.main()
    assert e.value.code == 0
    assert "--dry-run" in capsys.readouterr().out

    args = main_mod._build_parser().parse_args(["multi", "fates-wish", "Alice", "--dry-run"])
    assert args.mode == "fates-wish"
    assert args.accounts == ["Alice"]
    assert args.dry_run is True


def test_summarize_fates_wish_wraps_rewards_in_note(capsys):
    from hw_genie.commands.fates_wish import FatesWishResult
    from hw_genie.core.utils import display_width
    from hw_genie.runner import summarize_fates_wish

    rewards = {f"consumable:{i}": i * 100 for i in range(1, 6)}
    result = FatesWishResult(
        spins=10,
        super_games=1,
        event_state="idle",
        wheel_ticket_balance=0,
        super_game_ticket_balance=0,
        rewards=rewards,
    )
    failed = summarize_fates_wish([("Alice", (result, None))])
    assert failed == 0
    out = capsys.readouterr().out
    assert "🎁 consumable:1 x100, consumable:2 x200" in out
    assert "   consumable:3 x300, consumable:4 x400" in out
    assert "   consumable:5 x500" in out
    table_lines = [line for line in out.splitlines() if " | " in line]
    assert table_lines
    assert not any(
        "consumable:1 x100, consumable:2 x200, consumable:3" in line
        for line in table_lines
    )
    assert (
        "🎁 Total rewards: consumable:1 x100, consumable:2 x200, "
        "consumable:3 x300, consumable:4 x400, consumable:5 x500"
    ) in out
    assert len({display_width(line) for line in table_lines}) == 1


def test_summarize_fates_wish_total_rewards_across_accounts(capsys):
    from hw_genie.commands.fates_wish import FatesWishResult
    from hw_genie.runner import summarize_fates_wish

    first = FatesWishResult(
        spins=10,
        super_games=1,
        wheel_ticket_balance=0,
        super_game_ticket_balance=0,
        rewards={"consumable:20": 100, "coin:1": 5},
    )
    second = FatesWishResult(
        spins=5,
        super_games=0,
        wheel_ticket_balance=0,
        super_game_ticket_balance=0,
        rewards={"consumable:20": 50},
    )
    failed = summarize_fates_wish(
        [("Alice", (first, None)), ("Bob", (second, None))]
    )
    assert failed == 0
    out = capsys.readouterr().out
    assert "🎁 Total rewards: coin:1 x5, consumable:20 x150" in out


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


def test_reward_note_lines_keep_oversized_single_item_intact():
    from hw_genie.core.utils import display_width
    from hw_genie.runner import _reward_note_lines

    oversized = "consumable:VeryLongItemNameExceedingMaxWidth"
    lines = _reward_note_lines(
        {oversized: 1, "x:y": 2},
        max_width=20,
    )
    assert lines == [f"🎁 {oversized} x1", "   x:y x2"]
    assert display_width(lines[0]) > 20


def test_run_log_failure_for_fates_wish():
    from hw_genie.commands.fates_wish import FatesWishResult
    from hw_genie.main import _run_log_account_failure

    ok = FatesWishResult(spins=10, super_games=1)
    assert _run_log_account_failure("fates-wish", ok, None) is None
    clean = FatesWishResult(last_error="NotEnough")
    assert _run_log_account_failure("fates-wish", clean, None) is None
    failed = FatesWishResult(failed=1, last_error="LimitReached")
    assert (
        _run_log_account_failure("fates-wish", failed, None)
        == "fates-wish failed: LimitReached"
    )
    generic = FatesWishResult(failed=2)
    assert (
        _run_log_account_failure("fates-wish", generic, None)
        == "2 operation(s) failed"
    )
    errored = FatesWishResult(error="wheelOfFortune_getState failed")
    assert (
        _run_log_account_failure("fates-wish", errored, None)
        == "wheelOfFortune_getState failed"
    )
    assert (
        _run_log_account_failure("fates-wish", "not a result", None)
        == "fates-wish result unavailable"
    )


def _call_retries(mock_call) -> list[object]:
    return [call.kwargs.get("max_retries") for call in mock_call.call_args_list]


def test_operation_rpcs_disable_retries_and_reads_use_default(
    mock_client, mock_sleep
):
    from hw_genie.commands.fates_wish import run_fates_wish

    client, mock_call = mock_client
    choosing = {"currentStep": 0, "forceBlackBox": False}
    mock_call.side_effect = [
        _res_from(_response(wheel=10, tickets=0)),
        _res_from(_prizes_response()),
        _res_from(
            _response(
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
                    "receivedReward": {"battlePassExp": {"3096000901": 100}},
                },
            )
        ),
    ]
    result = run_fates_wish(client, account_alias="Alice")
    assert result.is_failure is False
    names = [c["name"] for c in _sent_calls(mock_call)]
    assert names == [
        ApiAction.WHEEL_OF_FORTUNE_GET_STATE,
        ApiAction.WHEEL_OF_FORTUNE_GET_SUPER_PRIZES,
        ApiAction.WHEEL_OF_FORTUNE_SPIN,
        ApiAction.WHEEL_OF_FORTUNE_START_SUPER_GAME,
        ApiAction.WHEEL_OF_FORTUNE_CHOOSE_SUPER_GAME,
    ]
    assert _call_retries(mock_call) == [None, None, 0, 0, 0]


def test_start_response_stale_super_result_is_not_counted(
    mock_client, mock_sleep
):
    from hw_genie.commands.fates_wish import run_fates_wish

    client, mock_call = mock_client
    choosing = {"currentStep": 0, "forceBlackBox": False}
    mock_call.side_effect = [
        _res_from(_response(wheel=0, tickets=1)),
        _res_from(_prizes_response()),
        _res_from(
            _response(
                state="choosing",
                tickets=0,
                super_game=choosing,
                super_result={
                    "type": "blackBox",
                    "receivedReward": {"consumable": {"9": 999}},
                },
            )
        ),
        _res_from(
            _response(
                state="idle",
                tickets=0,
                super_result={
                    "type": "blackBox",
                    "receivedReward": {"consumable": {"9": 100}},
                },
            )
        ),
    ]
    result = run_fates_wish(client, account_alias="Alice")
    assert result.super_games == 1
    assert result.rewards == {"consumable:9": 100}


def test_start_only_stale_super_result_is_not_counted(mock_client, mock_sleep):
    from hw_genie.commands.fates_wish import run_fates_wish

    client, mock_call = mock_client
    choosing = {"currentStep": 0, "forceBlackBox": False}
    mock_call.side_effect = [
        _res_from(_response(wheel=0, tickets=1)),
        _res_from(_prizes_response()),
        _res_from(
            _response(
                state="choosing",
                tickets=0,
                super_game=choosing,
                super_result={
                    "type": "blackBox",
                    "receivedReward": {"consumable": {"9": 999}},
                },
            )
        ),
        _res_from(
            _response(
                state="idle",
                tickets=0,
                super_result={"type": "blackBox", "receivedReward": {}},
            )
        ),
    ]
    result = run_fates_wish(client, account_alias="Alice")
    assert result.super_games == 1
    assert result.rewards == {}
    assert result.is_failure is False


def test_start_idle_state_raises_read_error(mock_client, mock_sleep):
    from hw_genie.commands.fates_wish import FatesWishReadError, run_fates_wish

    client, mock_call = mock_client
    choosing = {"currentStep": 0, "forceBlackBox": False}
    mock_call.side_effect = [
        _res_from(_response(wheel=0, tickets=1)),
        _res_from(_prizes_response()),
        _res_from(_response(state="idle", tickets=0, super_game=choosing)),
    ]
    with pytest.raises(FatesWishReadError):
        run_fates_wish(client, account_alias="Alice")


def test_choose_reward_not_counted_when_post_choose_balance_increases(
    mock_client, mock_sleep
):
    from hw_genie.commands.fates_wish import run_fates_wish

    client, mock_call = mock_client
    choosing = {"currentStep": 0, "forceBlackBox": False}
    mock_call.side_effect = [
        _res_from(_response(wheel=0, tickets=1)),
        _res_from(_prizes_response()),
        _res_from(_response(state="choosing", tickets=0, super_game=choosing)),
        _res_from(
            _response(
                state="idle",
                tickets=1,
                super_result={
                    "type": "blackBox",
                    "receivedReward": {"consumable": {"9": 100}},
                },
            )
        ),
    ]
    result = run_fates_wish(client, account_alias="Alice")
    assert result.super_games == 0
    assert result.failed == 1
    assert result.last_error == "superGameTicketBalance changed during choosing"
    assert result.rewards == {}
    assert result.is_failure is True


def test_continued_response_stale_received_reward_is_not_counted(
    mock_client, mock_sleep
):
    from hw_genie.commands.fates_wish import run_fates_wish

    client, mock_call = mock_client
    choosing = {"currentStep": 0, "forceBlackBox": False}
    mock_call.side_effect = [
        _res_from(_response(wheel=0, tickets=1)),
        _res_from(_prizes_response()),
        _res_from(_response(state="choosing", tickets=0, super_game=choosing)),
        _res_from(
            _response(
                state="choosing",
                tickets=0,
                super_game=choosing,
                super_result={
                    "type": "continued",
                    "receivedReward": {"consumable": {"8": 50}},
                },
            )
        ),
        _res_from(
            _response(
                state="idle",
                tickets=0,
                super_result={
                    "type": "blackBox",
                    "receivedReward": {"consumable": {"8": 100}},
                },
            )
        ),
    ]
    result = run_fates_wish(client, account_alias="Alice")
    assert result.super_games == 1
    assert result.choose_calls == 2
    assert result.rewards == {"consumable:8": 100}


def test_two_games_same_reward_total_once_each(mock_client, mock_sleep):
    from hw_genie.commands.fates_wish import run_fates_wish

    client, mock_call = mock_client
    choosing = {"currentStep": 0, "forceBlackBox": False}
    final = {
        "type": "blackBox",
        "receivedReward": {"consumable": {"7": 100}},
    }
    mock_call.side_effect = [
        _res_from(_response(wheel=0, tickets=2)),
        _res_from(_prizes_response()),
        _res_from(_response(state="choosing", tickets=1, super_game=choosing)),
        _res_from(_response(state="idle", tickets=1, super_result=final)),
        _res_from(_response(state="choosing", tickets=0, super_game=choosing)),
        _res_from(_response(state="idle", tickets=0, super_result=final)),
    ]
    result = run_fates_wish(client, account_alias="Alice")
    assert result.super_games == 2
    assert result.rewards == {"consumable:7": 200}


def test_post_spin_choosing_finishes_and_counts_game(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.fates_wish import run_fates_wish

    client, mock_call = mock_client
    choosing = {"currentStep": 0, "forceBlackBox": False}
    mock_call.side_effect = [
        _res_from(_response(wheel=10, tickets=0)),
        _res_from(_prizes_response()),
        _res_from(
            _response(
                state="choosing",
                wheel=0,
                tickets=0,
                super_game=choosing,
            )
        ),
        _res_from(
            _response(
                state="idle",
                tickets=0,
                super_result={
                    "type": "blackBox",
                    "receivedReward": {"consumable": {"4": 5}},
                },
            )
        ),
    ]
    result = run_fates_wish(client, account_alias="Alice")
    assert result.super_games == 1
    assert result.choose_calls == 1
    assert result.rewards == {"consumable:4": 5}
    out = capsys.readouterr().out
    assert "Result: [Alice]" in out
    assert "Treasure of Fate #1 finished." in out


@pytest.mark.parametrize(
    "response",
    [
        {},
        {
            "event": {"state": "idle"},
            "superGameTicketBalance": 0,
        },
        {
            "event": {"state": "idle"},
            "wheelTicketBalance": 0,
        },
        {
            "event": {"totalSpins": 1},
            "wheelTicketBalance": 0,
            "superGameTicketBalance": 0,
        },
        {
            "event": {"state": "unknown"},
            "wheelTicketBalance": 0,
            "superGameTicketBalance": 0,
        },
        {
            "event": {"state": "idle"},
            "wheelTicketBalance": 0,
            "superGameTicketBalance": 0,
            "superGameResult": {"type": "   ", "receivedReward": None},
        },
        {
            "event": {"state": "idle"},
            "wheelTicketBalance": 0,
            "superGameTicketBalance": 0,
            "superGameResult": {"type": " blackBox ", "receivedReward": None},
        },
        {
            "event": {"state": "idle"},
            "wheelTicketBalance": 0,
            "superGameTicketBalance": 0,
            "superGameResult": {"type": " continued ", "receivedReward": None},
        },
        {
            "event": {"state": "idle"},
            "wheelTicketBalance": 0,
            "superGameTicketBalance": 0,
            "superGameResult": {
                "type": "blackBox",
                "receivedReward": {"": {"": 1}},
            },
        },
    ],
)
def test_get_state_malformed_raises_read_error(
    mock_client, mock_sleep, response
):
    from hw_genie.commands.fates_wish import (
        FatesWishReadError,
        fetch_fates_wish_state,
    )

    client, mock_call = mock_client
    mock_call.side_effect = [_res_from(response)]
    with pytest.raises(FatesWishReadError):
        fetch_fates_wish_state(client)


def test_get_state_malformed_sets_failure_in_run(mock_client, mock_sleep):
    from hw_genie.commands.fates_wish import run_fates_wish

    client, mock_call = mock_client
    mock_call.side_effect = [_res_from({})]
    result = run_fates_wish(client, dry_run=True, account_alias="Alice")
    assert result.is_failure is True
    assert result.error is not None


@pytest.mark.parametrize(
    "spin_response",
    [
        {},
        {"event": {"state": "idle"}, "superGameTicketBalance": 0, "spinResults": []},
        {"event": {"state": "idle"}, "wheelTicketBalance": 0, "spinResults": []},
        {"event": {"state": "idle"}, "wheelTicketBalance": 0, "superGameTicketBalance": 0},
        {
            "event": {"state": "idle"},
            "wheelTicketBalance": 0,
            "superGameTicketBalance": 0,
            "spinResults": ["bad"],
        },
        {
            "event": {"state": "idle"},
            "wheelTicketBalance": 0,
            "superGameTicketBalance": 0,
            "spinResults": [],
            "superGameResult": "bad",
        },
        {
            "event": {"state": "idle"},
            "wheelTicketBalance": 0,
            "superGameTicketBalance": 0,
            "spinResults": [],
            "superGameResult": {"receivedReward": {}},
        },
        {
            "event": {"state": "idle"},
            "wheelTicketBalance": 0,
            "superGameTicketBalance": 0,
            "spinResults": [],
            "superGameResult": {"type": "   ", "receivedReward": None},
        },
        {
            "event": {"state": "idle"},
            "wheelTicketBalance": 0,
            "superGameTicketBalance": 0,
            "spinResults": [],
            "superGameResult": {"type": " blackBox ", "receivedReward": None},
        },
        {
            "event": {"state": "idle"},
            "wheelTicketBalance": 0,
            "superGameTicketBalance": 0,
            "spinResults": [],
            "superGameResult": {"type": " continued ", "receivedReward": None},
        },
        {
            "event": {"state": "idle"},
            "wheelTicketBalance": 0,
            "superGameTicketBalance": 0,
            "spinResults": [{"reward": {"": {"1": 1}}}],
        },
        {
            "event": {"state": "idle"},
            "wheelTicketBalance": 0,
            "superGameTicketBalance": 0,
            "spinResults": [{"reward": {"consumable": {"": 1}}}],
        },
    ],
)
def test_spin_malformed_raises_read_error(
    mock_client, mock_sleep, spin_response
):
    from hw_genie.commands.fates_wish import FatesWishReadError, run_fates_wish

    client, mock_call = mock_client
    mock_call.side_effect = [
        _res_from(_response(wheel=10, tickets=0)),
        _res_from(_prizes_response()),
        _res_from(spin_response),
    ]
    with pytest.raises(FatesWishReadError):
        run_fates_wish(client, account_alias="Alice")


@pytest.mark.parametrize("amount", [-1, "-1"])
@pytest.mark.parametrize("phase", ["spin", "choose"])
def test_negative_reward_amount_raises_read_error(
    mock_client, mock_sleep, amount, phase
):
    from hw_genie.commands.fates_wish import FatesWishReadError, run_fates_wish

    client, mock_call = mock_client
    choosing = {"currentStep": 0, "forceBlackBox": False}
    if phase == "spin":
        mock_call.side_effect = [
            _res_from(_response(wheel=10, tickets=0)),
            _res_from(_prizes_response()),
            _res_from(
                _response(
                    wheel=0,
                    tickets=0,
                    spin_results=[{"reward": {"coin": {"1": amount}}}],
                )
            ),
        ]
    else:
        mock_call.side_effect = [
            _res_from(
                _response(state="choosing", wheel=0, tickets=0, super_game=choosing)
            ),
            _res_from(_prizes_response()),
            _res_from(
                _response(
                    state="idle",
                    tickets=0,
                    super_result={
                        "type": "blackBox",
                        "receivedReward": {"coin": {"1": amount}},
                    },
                )
            ),
        ]
    with pytest.raises(FatesWishReadError):
        run_fates_wish(client, account_alias="Alice")


def test_start_malformed_raises_read_error(mock_client, mock_sleep):
    from hw_genie.commands.fates_wish import FatesWishReadError, run_fates_wish

    client, mock_call = mock_client
    mock_call.side_effect = [
        _res_from(_response(wheel=0, tickets=1)),
        _res_from(_prizes_response()),
        _res_from({}),
    ]
    with pytest.raises(FatesWishReadError):
        run_fates_wish(client, account_alias="Alice")


@pytest.mark.parametrize(
    "choose_response",
    [
        {},
        {"event": {}},
        _response(state="idle", tickets=0, super_result=None),
        _response(
            state="idle",
            tickets=0,
            super_result={"type": "blackBox"},
        ),
        _response(
            state="idle",
            tickets=0,
            super_result={"type": "", "receivedReward": {}},
        ),
        _response(
            state="idle",
            tickets=0,
            super_result={"type": "blackBox", "receivedReward": "bad"},
        ),
        _response(
            state="idle",
            tickets=0,
            super_result={"type": "continued", "receivedReward": None},
        ),
        _response(
            state="idle",
            tickets=0,
            super_result={"type": "continued", "receivedReward": {}},
        ),
        _response(
            state="idle",
            tickets=0,
            super_result={"type": "   ", "receivedReward": {}},
        ),
        _response(
            state="idle",
            tickets=0,
            super_result={"type": " blackBox ", "receivedReward": {}},
        ),
        _response(
            state="idle",
            tickets=0,
            super_result={"type": " continued ", "receivedReward": {}},
        ),
        _response(
            state="idle",
            tickets=0,
            super_result={
                "type": "blackBox",
                "receivedReward": {"": {"1": 1}},
            },
        ),
        _response(
            state="idle",
            tickets=0,
            super_result={
                "type": "blackBox",
                "receivedReward": {"consumable": {"": 1}},
            },
        ),
        _response(
            state="choosing",
            tickets=0,
            super_result={"type": "blackBox"},
        ),
        _response(
            state="choosing",
            tickets=0,
            super_result={"type": "blackBox", "receivedReward": {}},
        ),
    ],
)
def test_choose_malformed_raises_read_error(
    mock_client, mock_sleep, choose_response
):
    from hw_genie.commands.fates_wish import FatesWishReadError, run_fates_wish

    client, mock_call = mock_client
    choosing = {"currentStep": 0, "forceBlackBox": False}
    mock_call.side_effect = [
        _res_from(
            _response(state="choosing", wheel=0, tickets=0, super_game=choosing)
        ),
        _res_from(_prizes_response()),
        _res_from(choose_response),
    ]
    with pytest.raises(FatesWishReadError):
        run_fates_wish(client, account_alias="Alice")


@pytest.mark.parametrize("phase", ["state", "prizes", "spin", "start", "choose"])
def test_hw_auth_error_propagates(mock_client, mock_sleep, phase):
    from hw_genie.commands.fates_wish import run_fates_wish
    from hw_genie.core.client import HWAuthError

    client, mock_call = mock_client
    choosing = {"currentStep": 0, "forceBlackBox": False}
    auth_error = HWAuthError("expired")
    if phase == "state":
        side_effect = [auth_error]
    elif phase == "prizes":
        side_effect = [_res_from(_response()), auth_error]
    elif phase == "spin":
        side_effect = [
            _res_from(_response(wheel=10)),
            _res_from(_prizes_response()),
            auth_error,
        ]
    elif phase == "start":
        side_effect = [
            _res_from(_response(wheel=0, tickets=1)),
            _res_from(_prizes_response()),
            auth_error,
        ]
    else:
        side_effect = [
            _res_from(
                _response(
                    state="choosing",
                    wheel=0,
                    tickets=0,
                    super_game=choosing,
                )
            ),
            _res_from(_prizes_response()),
            auth_error,
        ]
    mock_call.side_effect = side_effect
    with pytest.raises(HWAuthError):
        run_fates_wish(client, account_alias="Alice")


def test_spin_request_limit_applies_across_choosing_reentry(
    mock_client, mock_sleep, monkeypatch
):
    import hw_genie.commands.fates_wish as fw

    monkeypatch.setattr(fw, "MAX_SPIN_REQUESTS", 2)
    client, mock_call = mock_client
    choosing = {"currentStep": 0, "forceBlackBox": False}
    mock_call.side_effect = [
        _res_from(_response(state="idle", wheel=30, tickets=0)),
        _res_from(_prizes_response()),
        _res_from(
            _response(
                state="choosing",
                wheel=20,
                tickets=0,
                super_game=choosing,
            )
        ),
        _res_from(
            _response(
                state="idle",
                wheel=20,
                tickets=0,
                super_result={
                    "type": "blackBox",
                    "receivedReward": {"consumable": {"9": 100}},
                },
            )
        ),
        _res_from(_response(state="idle", wheel=10, tickets=0)),
        _res_from(_response(state="idle", wheel=0, tickets=0)),
    ]
    result = fw.run_fates_wish(client, account_alias="Alice")
    spin_calls = [
        c
        for c in _sent_calls(mock_call)
        if c["name"] == ApiAction.WHEEL_OF_FORTUNE_SPIN
    ]
    assert len(spin_calls) == 2
    assert result.spin_requests == 2
    assert result.wheel_ticket_balance == 10
    assert result.failed == 1
    assert result.last_error == "spin request limit exceeded"
    assert result.is_failure is True


def test_spin_request_limit_fails_if_balance_remains(mock_client, mock_sleep, monkeypatch):
    import hw_genie.commands.fates_wish as fw

    monkeypatch.setattr(fw, "MAX_SPIN_REQUESTS", 1)
    client, mock_call = mock_client
    mock_call.side_effect = [
        _res_from(_response(wheel=20, tickets=0)),
        _res_from(_prizes_response()),
        _res_from(_response(wheel=10, tickets=0)),
    ]
    result = fw.run_fates_wish(client, account_alias="Alice")
    assert result.failed == 1
    assert result.last_error == "spin request limit exceeded"
    assert result.is_failure is True


def test_spin_request_limit_no_failure_when_final_request_empties_balance(
    mock_client, mock_sleep, monkeypatch
):
    import hw_genie.commands.fates_wish as fw

    monkeypatch.setattr(fw, "MAX_SPIN_REQUESTS", 1)
    client, mock_call = mock_client
    mock_call.side_effect = [
        _res_from(_response(wheel=10, tickets=0)),
        _res_from(_prizes_response()),
        _res_from(_response(wheel=0, tickets=0)),
    ]
    result = fw.run_fates_wish(client, account_alias="Alice")
    assert result.failed == 0
    assert result.spins == 10
    assert result.spin_requests == 1
    assert result.last_error is None
    assert result.is_failure is False


def test_choose_call_limit_fails(mock_client, mock_sleep, monkeypatch):
    import hw_genie.commands.fates_wish as fw

    monkeypatch.setattr(fw, "MAX_CHOOSE_CALLS", 2)
    client, mock_call = mock_client
    choosing = {"currentStep": 0, "forceBlackBox": False}
    continued = {
        "type": "continued",
        "receivedReward": None,
    }
    mock_call.side_effect = [
        _res_from(
            _response(state="choosing", wheel=0, tickets=0, super_game=choosing)
        ),
        _res_from(_prizes_response()),
        _res_from(
            _response(
                state="choosing",
                tickets=0,
                super_game=choosing,
                super_result=continued,
            )
        ),
        _res_from(
            _response(
                state="choosing",
                tickets=0,
                super_game=choosing,
                super_result=continued,
            )
        ),
    ]
    result = fw.run_fates_wish(client, account_alias="Alice")
    assert result.choose_calls == 2
    assert result.super_games == 0
    assert result.failed == 1
    assert result.last_error == "chooseSuperGame did not finish"


def test_choose_call_limit_allows_success_on_last_call(
    mock_client, mock_sleep, monkeypatch
):
    import hw_genie.commands.fates_wish as fw

    limit = 2
    monkeypatch.setattr(fw, "MAX_CHOOSE_CALLS", limit)
    client, mock_call = mock_client
    choosing = {"currentStep": 0, "forceBlackBox": False}
    continued = {
        "type": "continued",
        "receivedReward": None,
    }
    mock_call.side_effect = [
        _res_from(
            _response(state="choosing", wheel=0, tickets=0, super_game=choosing)
        ),
        _res_from(_prizes_response()),
        _res_from(
            _response(
                state="choosing",
                tickets=0,
                super_game=choosing,
                super_result=continued,
            )
        ),
        _res_from(
            _response(
                state="idle",
                tickets=0,
                super_result={
                    "type": "blackBox",
                    "receivedReward": {"consumable": {"9": 100}},
                },
            )
        ),
    ]
    result = fw.run_fates_wish(client, account_alias="Alice")
    assert result.choose_calls == limit
    assert result.super_games == 1
    assert result.failed == 0
    assert result.last_error is None
    assert result.rewards == {"consumable:9": 100}
    assert result.is_failure is False


@pytest.mark.parametrize("new_wheel", [10, 8])
def test_spin_balance_not_decreasing_fails(mock_client, mock_sleep, new_wheel):
    from hw_genie.commands.fates_wish import run_fates_wish

    client, mock_call = mock_client
    mock_call.side_effect = [
        _res_from(_response(wheel=10, tickets=0)),
        _res_from(_prizes_response()),
        _res_from(
            _response(
                wheel=new_wheel,
                tickets=0,
                spin_results=[{"reward": {"consumable": {"20": 100}}}],
            )
        ),
    ]
    result = run_fates_wish(client, account_alias="Alice")
    assert result.spin_requests == 1
    assert result.spins == 0
    assert result.rewards == {}
    assert result.failed == 1
    assert result.last_error == "wheelTicketBalance did not decrease by 10"
    assert result.is_failure is True


def test_super_game_loop_runs_multiple_games_with_decreasing_balance(
    mock_client, mock_sleep
):
    from hw_genie.commands.fates_wish import run_fates_wish

    client, mock_call = mock_client
    choosing = {"currentStep": 0, "forceBlackBox": False}
    final = {
        "type": "blackBox",
        "receivedReward": {"consumable": {"6": 100}},
    }
    mock_call.side_effect = [
        _res_from(_response(wheel=0, tickets=2)),
        _res_from(_prizes_response()),
        _res_from(_response(state="choosing", tickets=1, super_game=choosing)),
        _res_from(_response(state="idle", tickets=1, super_result=final)),
        _res_from(_response(state="choosing", tickets=0, super_game=choosing)),
        _res_from(_response(state="idle", tickets=0, super_result=final)),
    ]
    result = run_fates_wish(client, account_alias="Alice")
    assert result.super_games == 2
    assert result.super_game_ticket_balance == 0
    assert result.rewards == {"consumable:6": 200}
    names = [c["name"] for c in _sent_calls(mock_call)]
    assert names.count(ApiAction.WHEEL_OF_FORTUNE_START_SUPER_GAME) == 2
    assert names.count(ApiAction.WHEEL_OF_FORTUNE_CHOOSE_SUPER_GAME) == 2


def test_super_game_limit_no_failure_when_final_game_completes(
    mock_client, mock_sleep, monkeypatch
):
    import hw_genie.commands.fates_wish as fw

    monkeypatch.setattr(fw, "MAX_SUPER_GAMES", 1)
    client, mock_call = mock_client
    choosing = {"currentStep": 0, "forceBlackBox": False}
    mock_call.side_effect = [
        _res_from(_response(wheel=0, tickets=1)),
        _res_from(_prizes_response()),
        _res_from(_response(state="choosing", tickets=0, super_game=choosing)),
        _res_from(
            _response(
                state="idle",
                tickets=0,
                super_result={
                    "type": "blackBox",
                    "receivedReward": {"consumable": {"6": 100}},
                },
            )
        ),
    ]
    result = fw.run_fates_wish(client, account_alias="Alice")
    assert result.super_games == 1
    assert result.failed == 0
    assert result.last_error is None
    assert result.is_failure is False


def test_super_game_limit_guard_fails(mock_client, mock_sleep, monkeypatch):
    import hw_genie.commands.fates_wish as fw

    monkeypatch.setattr(fw, "MAX_SUPER_GAMES", 1)
    client, mock_call = mock_client
    mock_call.side_effect = [
        _res_from(_response(wheel=0, tickets=2)),
        _res_from(_prizes_response()),
        _res_from(_response(state="choosing", tickets=1)),
        _res_from(
            _response(
                state="idle",
                tickets=1,
                super_result={"type": "blackBox", "receivedReward": {}},
            )
        ),
    ]
    result = fw.run_fates_wish(client, account_alias="Alice")
    assert result.super_games == 1
    assert result.failed == 1
    assert result.last_error == "super game limit exceeded"


def test_start_unchanged_balance_fails_immediately(
    mock_client, mock_sleep, monkeypatch, capsys
):
    import hw_genie.commands.fates_wish as fw

    monkeypatch.setattr(fw, "MAX_SUPER_GAMES", 5)
    client, mock_call = mock_client
    mock_call.side_effect = [
        _res_from(_response(wheel=0, tickets=1)),
        _res_from(_prizes_response()),
        _res_from(_response(state="choosing", tickets=1)),
    ]
    result = fw.run_fates_wish(client, account_alias="Alice")
    names = [c["name"] for c in _sent_calls(mock_call)]
    assert names.count(ApiAction.WHEEL_OF_FORTUNE_START_SUPER_GAME) == 1
    assert result.super_games == 0
    assert result.failed == 1
    assert result.last_error == "superGameTicketBalance did not decrease by 1"
    assert result.is_failure is True
    out = capsys.readouterr().out
    assert "superGameTicketBalance did not decrease by 1" in out


def test_start_and_post_choose_balance_change_fails(
    mock_client, mock_sleep, monkeypatch
):
    import hw_genie.commands.fates_wish as fw

    monkeypatch.setattr(fw, "MAX_SUPER_GAMES", 5)
    client, mock_call = mock_client
    choosing = {"currentStep": 0, "forceBlackBox": False}
    mock_call.side_effect = [
        _res_from(_response(wheel=0, tickets=1)),
        _res_from(_prizes_response()),
        _res_from(_response(state="choosing", tickets=0, super_game=choosing)),
        _res_from(
            _response(
                state="idle",
                tickets=1,
                super_result={
                    "type": "blackBox",
                    "receivedReward": {"consumable": {"3": 1}},
                },
            )
        ),
    ]
    result = fw.run_fates_wish(client, account_alias="Alice")
    names = [c["name"] for c in _sent_calls(mock_call)]
    assert names.count(ApiAction.WHEEL_OF_FORTUNE_START_SUPER_GAME) == 1
    assert result.super_games == 0
    assert result.failed == 1
    assert result.last_error == "superGameTicketBalance changed during choosing"
    assert result.rewards == {}
    assert result.is_failure is True


@pytest.mark.parametrize("from_start", [False, True])
def test_choose_balance_change_then_revert_fails(
    mock_client, mock_sleep, from_start
):
    from hw_genie.commands.fates_wish import run_fates_wish

    client, mock_call = mock_client
    choosing = {"currentStep": 0, "forceBlackBox": False}
    initial_responses = [
        _res_from(_response(wheel=0, tickets=1)),
        _res_from(_prizes_response()),
        _res_from(_response(state="choosing", tickets=0, super_game=choosing)),
    ] if from_start else [
        _res_from(
            _response(state="choosing", wheel=0, tickets=0, super_game=choosing)
        ),
        _res_from(_prizes_response()),
    ]
    mock_call.side_effect = [
        *initial_responses,
        _res_from(
            _response(
                state="choosing",
                tickets=1,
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
                    "receivedReward": {"consumable": {"9": 100}},
                },
            )
        ),
    ]
    result = run_fates_wish(client, account_alias="Alice")
    assert result.super_games == 0
    assert result.choose_calls == 1
    assert result.failed == 1
    assert result.last_error == "superGameTicketBalance changed during choosing"
    assert result.rewards == {}
    assert result.is_failure is True


def test_start_balance_decrease_by_two_fails(mock_client, mock_sleep):
    from hw_genie.commands.fates_wish import run_fates_wish

    client, mock_call = mock_client
    choosing = {"currentStep": 0, "forceBlackBox": False}
    mock_call.side_effect = [
        _res_from(_response(wheel=0, tickets=2)),
        _res_from(_prizes_response()),
        _res_from(_response(state="choosing", tickets=0, super_game=choosing)),
    ]
    result = run_fates_wish(client, account_alias="Alice")
    names = [c["name"] for c in _sent_calls(mock_call)]
    assert names.count(ApiAction.WHEEL_OF_FORTUNE_START_SUPER_GAME) == 1
    assert names.count(ApiAction.WHEEL_OF_FORTUNE_CHOOSE_SUPER_GAME) == 0
    assert result.super_games == 0
    assert result.failed == 1
    assert result.last_error == "superGameTicketBalance did not decrease by 1"
    assert result.rewards == {}
    assert result.is_failure is True


def test_start_decrease_by_one_then_choose_same_balance_succeeds(
    mock_client, mock_sleep
):
    from hw_genie.commands.fates_wish import run_fates_wish

    client, mock_call = mock_client
    choosing = {"currentStep": 0, "forceBlackBox": False}
    mock_call.side_effect = [
        _res_from(_response(wheel=0, tickets=2)),
        _res_from(_prizes_response()),
        _res_from(_response(state="choosing", tickets=1, super_game=choosing)),
        _res_from(
            _response(
                state="idle",
                tickets=1,
                super_result={
                    "type": "blackBox",
                    "receivedReward": {"consumable": {"3": 1}},
                },
            )
        ),
        _res_from(_response(state="choosing", tickets=0, super_game=choosing)),
        _res_from(
            _response(
                state="idle",
                tickets=0,
                super_result={
                    "type": "blackBox",
                    "receivedReward": {"consumable": {"3": 1}},
                },
            )
        ),
    ]
    result = run_fates_wish(client, account_alias="Alice")
    assert result.super_games == 2
    assert result.failed == 0
    assert result.rewards == {"consumable:3": 2}
    assert result.is_failure is False


@pytest.mark.parametrize(
    ("initial_balance", "final_balance"),
    [(0, 1), (1, 0)],
)
def test_resume_choosing_balance_change_fails(
    mock_client, mock_sleep, initial_balance, final_balance
):
    from hw_genie.commands.fates_wish import run_fates_wish

    client, mock_call = mock_client
    choosing = {"currentStep": 0, "forceBlackBox": False}
    mock_call.side_effect = [
        _res_from(
            _response(
                state="choosing",
                wheel=0,
                tickets=initial_balance,
                super_game=choosing,
            )
        ),
        _res_from(_prizes_response()),
        _res_from(
            _response(
                state="idle",
                tickets=final_balance,
                super_result={
                    "type": "blackBox",
                    "receivedReward": {"consumable": {"9": 100}},
                },
            )
        ),
    ]
    result = run_fates_wish(client, account_alias="Alice")
    assert result.super_games == 0
    assert result.failed == 1
    assert result.last_error == "superGameTicketBalance changed during choosing"
    assert result.rewards == {}
    assert result.is_failure is True


def test_post_spin_choosing_balance_change_fails(mock_client, mock_sleep):
    from hw_genie.commands.fates_wish import run_fates_wish

    client, mock_call = mock_client
    choosing = {"currentStep": 0, "forceBlackBox": False}
    mock_call.side_effect = [
        _res_from(_response(wheel=10, tickets=0)),
        _res_from(_prizes_response()),
        _res_from(
            _response(
                state="choosing",
                wheel=0,
                tickets=0,
                super_game=choosing,
            )
        ),
        _res_from(
            _response(
                state="idle",
                tickets=1,
                super_result={
                    "type": "blackBox",
                    "receivedReward": {"consumable": {"4": 5}},
                },
            )
        ),
    ]
    result = run_fates_wish(client, account_alias="Alice")
    assert result.spins == 10
    assert result.super_games == 0
    assert result.failed == 1
    assert result.last_error == "superGameTicketBalance changed during choosing"
    assert result.rewards == {}
    assert result.is_failure is True


def test_result_and_error_lines_include_account_prefix(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.fates_wish import run_fates_wish

    client, mock_call = mock_client
    mock_call.side_effect = [
        _res_from(_response(wheel=10, tickets=0)),
        _res_from(_prizes_response()),
        _err_res("LimitReached"),
    ]
    result = run_fates_wish(client, account_alias="Alice")
    assert result.is_failure is True
    out = capsys.readouterr().out
    result_lines = [
        line for line in out.splitlines() if "Result:" in line or "Error:" in line
    ]
    assert result_lines
    assert all("[Alice]" in line for line in result_lines)


def test_summarize_fates_wish_exception_row_and_failed_reason(capsys):
    from hw_genie.runner import summarize_fates_wish

    failed = summarize_fates_wish([("Alice", (None, RuntimeError("boom")))])
    assert failed == 1
    out = capsys.readouterr().out
    row = next(line for line in out.splitlines() if line.startswith("Alice"))
    assert [cell.strip() for cell in row.split("|")] == [
        "Alice",
        "-",
        "-",
        "-",
        "boom",
    ]
    assert "Alice (boom)" in out


def test_summarize_fates_wish_unavailable_row_and_failed_reason(capsys):
    from hw_genie.runner import summarize_fates_wish

    failed = summarize_fates_wish([("Alice", ("not a result", None))])
    assert failed == 1
    out = capsys.readouterr().out
    row = next(line for line in out.splitlines() if line.startswith("Alice"))
    assert [cell.strip() for cell in row.split("|")] == [
        "Alice",
        "-",
        "-",
        "-",
        "fates-wish result unavailable",
    ]
    assert "Alice (fates-wish result unavailable)" in out


def test_summarize_fates_wish_failure_note_includes_last_error(capsys):
    from hw_genie.commands.fates_wish import FatesWishResult
    from hw_genie.runner import summarize_fates_wish

    result = FatesWishResult(failed=1, last_error="LimitReached")
    failed = summarize_fates_wish([("Alice", (result, None))])
    assert failed == 1
    out = capsys.readouterr().out
    assert "LimitReached" in out
    assert "Alice (fates-wish failed: LimitReached)" in out


def test_summarize_fates_wish_dry_run_uses_planned(capsys):
    from hw_genie.commands.fates_wish import FatesWishResult
    from hw_genie.runner import summarize_fates_wish

    result = FatesWishResult(
        event_state="idle",
        wheel_ticket_balance=10,
        super_game_ticket_balance=0,
    )
    failed = summarize_fates_wish([("Alice", (result, None))], dry_run=True)
    assert failed == 0
    out = capsys.readouterr().out
    assert "1 account(s) planned, ❌ 0 failed." in out
    assert "completed" not in out


def test_cmd_multi_fates_wish_dispatch_and_dry_run_sequential(monkeypatch):
    import hw_genie.main as main_mod
    import hw_genie.runner as runner_mod

    captured: dict = {"max_parallels": [], "routines": [], "summaries": []}
    monkeypatch.setattr(
        main_mod,
        "_preflight_multi_accounts",
        lambda accounts: (list(dict.fromkeys(accounts or [])), {}),
    )

    def fake_run(routine, accounts=None, max_parallel=None, cooperative_wait=False):
        captured["routines"].append(routine)
        captured["max_parallels"].append(max_parallel)
        return {acc: (None, None) for acc in accounts or []}

    monkeypatch.setattr(main_mod, "run_all_accounts", fake_run)

    def fake_summarize(items, dry_run=False):
        captured["summaries"].append((list(items), dry_run))
        return 0

    monkeypatch.setattr("hw_genie.runner.summarize_fates_wish", fake_summarize)

    dry_args = type(
        "A",
        (),
        {
            "mode": "fates-wish",
            "accounts": ["Alice"],
            "parallel": 4,
            "debug": False,
            "dry_run": True,
        },
    )()
    main_mod.cmd_multi(dry_args)
    live_args = type(
        "A",
        (),
        {
            "mode": "fates-wish",
            "accounts": ["Alice"],
            "parallel": 4,
            "debug": False,
            "dry_run": False,
        },
    )()
    main_mod.cmd_multi(live_args)

    assert captured["max_parallels"] == [1, 4]
    assert [r.func for r in captured["routines"]] == [
        runner_mod.fates_wish_routine,
        runner_mod.fates_wish_routine,
    ]
    assert [r.keywords for r in captured["routines"]] == [
        {"dry_run": True},
        {"dry_run": False},
    ]
    assert [dry for _items, dry in captured["summaries"]] == [True, False]


def test_dry_run_displays_initial_super_result_and_zero_super_prizes(
    mock_client, mock_sleep, capsys
):
    from hw_genie.commands.fates_wish import run_fates_wish

    client, mock_call = mock_client
    mock_call.side_effect = [
        _res_from(
            _response(
                state="idle",
                wheel=5,
                tickets=0,
                super_result={
                    "type": "blackBox",
                    "receivedReward": {"consumable": {"1": 100}},
                },
            )
        ),
        _res_from({"entries": []}),
    ]
    result = run_fates_wish(client, dry_run=True, account_alias="Alice")
    assert result.rewards == {}
    out = capsys.readouterr().out
    assert "superGameResult: type=blackBox" in out
    assert "consumable:1 x100" in out
    assert "display only" in out
    assert "Super prize entries: 0" in out

def test_summarize_fates_wish_resolves_library_names_and_fallback(capsys):
    from hw_genie.commands.fates_wish import FatesWishResult
    from hw_genie.core.library import save_library
    from hw_genie.runner import summarize_fates_wish

    save_library(
        {"consumable": {"20": "Wish Shard"}, "coin": {"1": "Arena coin"}},
        locale="en",
        source={},
    )
    result = FatesWishResult(
        spins=1,
        super_games=0,
        wheel_ticket_balance=0,
        super_game_ticket_balance=0,
        rewards={"consumable:20": 150, "coin:1": 5, "pseudo:999": 7},
    )

    assert summarize_fates_wish([("Alice", (result, None))]) == 0

    out = capsys.readouterr().out
    assert (
        "🎁 Total rewards: Arena coin x5, Wish Shard x150, pseudo:999 x7"
    ) in out
