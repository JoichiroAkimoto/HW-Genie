import pytest
from unittest.mock import MagicMock, patch
from hw_genie.core.client import HWAuthError
from hw_genie.commands.item_raid import run_item_raid


def test_item_raid_max_iterations(mock_client, mock_sleep):
    """指定された最大回数でループが停止することを検証"""
    client, mock_call = mock_client

    # 常に成功を返す
    res_success = MagicMock()
    res_success.is_success = True

    # 3回分
    mock_call.side_effect = [res_success, res_success, res_success]

    # 最大 3 回で実行
    with patch("hw_genie.commands.item_raid.resolve_account", return_value="TestUser"):
        run_item_raid(client, {"calls": []}, max_iterations=3)

    # 検証: 3 回呼ばれるはず
    assert mock_call.call_count == 3


def test_item_raid_stops_on_stamina_error(mock_client, mock_sleep):
    """スタミナ不足時にループを抜けることを検証"""
    client, mock_call = mock_client

    # 1. 成功
    res_success = MagicMock()
    res_success.is_success = True

    # 2. スタミナ不足
    res_error = MagicMock()
    res_error.is_success = False
    res_error.error_name = "notEnoughStamina"

    mock_call.side_effect = [res_success, res_error]

    with patch("hw_genie.commands.item_raid.resolve_account", return_value="TestUser"):
        run_item_raid(client, {"calls": []})

    # 検証: 2 回で止まる
    assert mock_call.call_count == 2


def test_item_raid_auth_error_abort(mock_client, mock_sleep):
    """実行中に認証エラーが発生した場合、直ちに中断されることを検証"""
    client, mock_call = mock_client

    # 1. 成功
    res_success = MagicMock()
    res_success.is_success = True

    # 2. 認証エラー
    mock_call.side_effect = [res_success, HWAuthError("Session expired")]

    with pytest.raises(HWAuthError):
        with patch("hw_genie.commands.item_raid.resolve_account", return_value="TestUser"):
            run_item_raid(client, {"calls": []})


def test_item_raid_stops_on_limit_reached(mock_client, mock_sleep):
    """回数制限到達時にループを抜けることを検証"""
    client, mock_call = mock_client

    # 1. 成功
    res_success = MagicMock()
    res_success.is_success = True

    # 2. 回数制限到達
    res_limit = MagicMock()
    res_limit.is_success = False
    res_limit.error_name = "limitReached"

    mock_call.side_effect = [res_success, res_limit]

    with patch("hw_genie.commands.item_raid.resolve_account", return_value="TestUser"):
        run_item_raid(client, {"calls": []})

    # 検証: 2 回で止まる
    assert mock_call.call_count == 2


def test_item_raid_compact_skips_status_and_iteration_lines(mock_client, mock_sleep, capsys):
    """Compact mode prints one summary line and skips the status fetch."""
    client, mock_call = mock_client
    res_success = MagicMock()
    res_success.is_success = True
    res_limit = MagicMock()
    res_limit.is_success = False
    res_limit.error_name = "limitReached"
    mock_call.side_effect = [res_success, res_limit]

    with patch("hw_genie.commands.item_raid.resolve_account", return_value="TestUser"):
        run_item_raid(
            client,
            {"calls": []},
            status_check=False,
            verbose=False,
        )

    client.fetch_player_status.assert_not_called()
    out = capsys.readouterr().out
    assert "Iteration" not in out
    assert "📦 Item Raid: 1 successful raid(s) (stopped: limitReached)" in out


def test_item_raid_compact_suppresses_not_enough_failure_line(
    mock_client, mock_sleep, capsys
):
    client, mock_call = mock_client
    res_success = MagicMock()
    res_success.is_success = True
    res_not_enough = MagicMock()
    res_not_enough.is_success = False
    res_not_enough.error_name = "NotEnough"
    res_not_enough.detail = {"description": "Refillable 1"}
    mock_call.side_effect = [res_success, res_not_enough]

    with patch("hw_genie.commands.item_raid.resolve_account", return_value="TestUser"):
        run_item_raid(
            client,
            {"calls": []},
            status_check=False,
            verbose=False,
        )

    out = capsys.readouterr().out
    assert "📦 Item Raid: 1 successful raid(s)" in out
    assert "Item Raid failed" not in out
    assert "NotEnough" not in out


def test_item_raid_compact_prints_non_not_enough_failure_line(
    mock_client, mock_sleep, capsys
):
    client, mock_call = mock_client
    res_error = MagicMock()
    res_error.is_success = False
    res_error.error_name = "ServerError"
    res_error.detail = {"description": "boom"}
    mock_call.side_effect = [res_error]

    with patch("hw_genie.commands.item_raid.resolve_account", return_value="TestUser"):
        run_item_raid(
            client,
            {"calls": []},
            status_check=False,
            verbose=False,
        )

    out = capsys.readouterr().out
    assert "Item Raid failed (ServerError)" in out


def test_item_raid_stops_on_cooperative_cancel(mock_client, mock_sleep, capsys):
    from hw_genie import runner

    client, _ = mock_client
    res_success = MagicMock()
    res_success.is_success = True
    runner.reset_cancel()

    def fake_call(payload):
        runner.request_cancel()
        return res_success

    client.call = fake_call
    try:
        with patch("hw_genie.commands.item_raid.resolve_account", return_value="TestUser"):
            run_item_raid(
                client,
                {"calls": []},
                max_iterations=5,
                status_check=False,
                verbose=False,
            )
    finally:
        runner.reset_cancel()

    out = capsys.readouterr().out
    assert "📦 Item Raid: 1 successful raid(s) (stopped: cancelled)" in out


def test_item_raid_cancelled_before_start_skips_db_payload_and_api():
    """A pre-cancelled call returns before account resolution, DB, payload mutation and API."""
    from hw_genie import runner
    from hw_genie.commands import item_raid as mod

    client = MagicMock()
    payload = {"mission_id": 176, "calls": []}
    original = {"mission_id": 176, "calls": []}
    runner.reset_cancel()
    runner.request_cancel()
    try:
        with (
            patch.object(mod.SessionManager, "set_last_mission_id") as set_last,
            patch.object(mod.SessionManager, "get_last_mission_id") as get_last,
            patch.object(mod, "resolve_account") as resolve_account,
            patch.object(mod, "HWClient") as hw_client,
        ):
            mod.run_item_raid(client, payload)
            mod.run_item_raid({"headers": {}}, payload)
        set_last.assert_not_called()
        get_last.assert_not_called()
        resolve_account.assert_not_called()
        hw_client.assert_not_called()
    finally:
        runner.reset_cancel()

    assert payload == original
    client.fetch_player_status.assert_not_called()
    client.prepare_item_payload.assert_not_called()
    client.call.assert_not_called()

def test_item_raid_resolves_mission_name(mock_client, mock_sleep, capsys):
    from hw_genie.core.library import save_library
    from hw_genie.commands import item_raid as item_raid_mod

    save_library({"mission": {"176": "Ashen Road"}}, locale="en", source={})
    client, mock_call = mock_client
    res_success = MagicMock()
    res_success.is_success = True
    res_limit = MagicMock()
    res_limit.is_success = False
    res_limit.error_name = "limitReached"
    mock_call.side_effect = [res_success, res_limit]

    with (
        patch("hw_genie.commands.item_raid.resolve_account", return_value="TestUser"),
        patch.object(item_raid_mod.SessionManager, "set_last_mission_id"),
    ):
        run_item_raid(
            client,
            {"mission_id": 176, "calls": []},
            max_iterations=5,
            status_check=False,
            verbose=True,
        )

    out = capsys.readouterr().out
    assert "Mission ID: 176 (Ashen Road)" in out
