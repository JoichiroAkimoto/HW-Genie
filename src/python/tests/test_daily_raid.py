from unittest.mock import MagicMock, patch, call
from hw_genie.commands.daily_raid import run_daily_raid
from hw_genie.core.session_manager import SessionManager
from hw_genie.core.client import ResponseStatus, ApiAction, ErrorName

@patch("hw_genie.commands.daily_raid.HERO_MISSION_IDS", [1, 2])
def test_daily_raid_phase1_stamina_stops_phase2(mock_client, mock_sleep):
    """Phase 1 でスタミナ切れが発生した際、Phase 2 だけをスキップしショップと換金は継続する"""
    client, mock_call = mock_client
    # DB初期化（実名の単一アカウント）
    SessionManager.repo.save_data("DailyUser", {"headers": {}, "player": {"id": "daily_id", "name": "DailyUser"}})
    
    mock_responses = []
    
    # 1. Hero Raid - Checking mission status
    res_status_all = MagicMock()
    res_status_all.is_success = True
    res_status_all.detail = {"response": []}
    mock_responses.append(res_status_all)

    # 2. Mission 1 Success
    res_m1 = MagicMock()
    res_m1.is_success = True
    res_m1.status = ResponseStatus.SUCCESS
    res_m1.detail = {"response": {}}
    mock_responses.append(res_m1)

    # 3. Mission 2 Stamina Error
    res_m2 = MagicMock()
    res_m2.is_success = False
    res_m2.status = ResponseStatus.ERROR
    res_m2.error_name = ErrorName.NOT_ENOUGH_STAMINA
    res_m2.detail = {"description": "need stamina"}
    mock_responses.append(res_m2)

    # 4. Shop - shopGetAll
    res_shop_all = MagicMock()
    res_shop_all.is_success = True
    res_shop_all.detail = {"response": {}}
    mock_responses.append(res_shop_all)

    # 5. inventoryExchangeStones
    res_h_ex = MagicMock()
    res_h_ex.is_success = True
    res_h_ex.exchange_info = MagicMock(stones=0)
    mock_responses.append(res_h_ex)

    mock_call.side_effect = mock_responses

    run_daily_raid(client)

    # 検証: アイテムレイドはスキップされるが、ショップと換金は継続する
    assert mock_call.call_count == 5
    mock_call.assert_has_calls([
        call({'calls': [{'name': ApiAction.MISSION_GET_ALL, 'args': {}, 'ident': 'body'}]}),
        call({'calls': [{'name': ApiAction.MISSION_RAID, 'args': {'id': 1, 'times': 3}, 'context': {'actionTs': 0}, 'ident': 'body'}]}),
        call({'calls': [{'name': ApiAction.MISSION_RAID, 'args': {'id': 2, 'times': 3}, 'context': {'actionTs': 0}, 'ident': 'body'}]}),
        call({'calls': [{'name': ApiAction.SHOP_GET_ALL, 'args': {}, 'ident': 'shopGetAll'}]}),
        call({'calls': [{'name': ApiAction.INVENTORY_EXCHANGE_STONES, 'args': {}, 'ident': 'exchange_stones'}]}),
    ])

@patch("hw_genie.commands.daily_raid.run_item_raid")
@patch("hw_genie.commands.daily_raid.run_hero_raid")
def test_daily_raid_item_payload_from_calls(mock_hero_raid, mock_item_raid, mock_client, mock_sleep):
    """curl形式のペイロード（callsに含まれるID）が正しく認識され、アイテムレイドが実行されることを検証"""
    client, mock_call = mock_client
    
    # run_hero_raid の戻り値を設定 (hero_res, recovery_count, ex_info)
    # hero_res の中に STAMINA_ERROR がないようにする
    mock_hero_res = [MagicMock(status=ResponseStatus.SUCCESS)]
    mock_hero_raid.return_value = (mock_hero_res, 0, MagicMock())
    
    # status fetch 用
    mock_call.return_value = MagicMock(name="PlayerStatus")
    
    # curl形式のペイロード
    item_payload = {
        "calls": [
            {"name": "missionRaid", "args": {"id": 176, "times": 10}, "ident": "body"}
        ]
    }
    
    with patch("hw_genie.commands.daily_raid.resolve_account", return_value="daily_user"):
        run_daily_raid(client, item_payload=item_payload)
    
    # run_item_raid が呼ばれたこと、および mission_id が正しくセットされていることを検証
    mock_item_raid.assert_called_once()
    called_payload = mock_item_raid.call_args[0][1]
    assert called_payload["mission_id"] == 176


@patch("hw_genie.commands.daily_raid.run_item_raid")
@patch("hw_genie.commands.daily_raid.run_hero_raid")
def test_daily_raid_passes_item_max_iterations(mock_hero_raid, mock_item_raid, mock_client, mock_sleep):
    """run_daily_raid の item_max_iterations が run_item_raid の max_iterations に渡ること。"""
    client, _ = mock_client
    mock_hero_raid.return_value = ([MagicMock(status=ResponseStatus.SUCCESS)], 0, MagicMock())

    item_payload = {
        "calls": [{"name": "missionRaid", "args": {"id": 176, "times": 10}, "ident": "body"}]
    }
    with patch("hw_genie.commands.daily_raid.resolve_account", return_value="daily_user"):
        run_daily_raid(client, item_payload=item_payload, item_max_iterations=5)

    mock_item_raid.assert_called_once()
    _, kwargs = mock_item_raid.call_args
    assert kwargs["max_iterations"] == 5



def test_daily_raid_compact_prints_item_raid_skip_without_mission_id(
    monkeypatch, mock_client, mock_sleep, capsys
):
    """Compact mode still reports the skipped item raid step."""
    from hw_genie.commands import daily_raid as mod

    client, _ = mock_client
    monkeypatch.setattr(mod, "resolve_account", lambda alias=None: "daily_user")
    monkeypatch.setattr(mod, "run_hero_raid", lambda *a, **k: ([], 0, None))
    monkeypatch.setattr(mod, "run_hero_shopping", lambda *a, **k: ([], None))
    monkeypatch.setattr(mod, "exchange_soul_stones", lambda *a, **k: None)
    monkeypatch.setattr(
        mod.SessionManager,
        "get_last_mission_id",
        staticmethod(lambda account="default": None),
    )
    monkeypatch.setattr(
        mod,
        "run_item_raid",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not run")),
    )

    for payload in (None, {"mission_id": None, "calls": []}):
        run_daily_raid(
            client,
            item_payload=payload,
            exchange=False,
            status_check=False,
            verbose=False,
        )
        out = capsys.readouterr().out
        assert "Item Raid: skipped (no mission ID)" in out
        assert "📦 Item Raid: skipped (no mission ID)" in out


def test_daily_raid_single_status_fetch_exchange_last(monkeypatch, mock_client, mock_sleep):
    """daily fetches status once and exchanges after shop (compact-safe flags)."""
    from hw_genie.commands import daily_raid as mod

    client, _ = mock_client
    events = []

    from hw_genie.core.client import PlayerStatus

    status = PlayerStatus(name="TestUser", level=130, gold=1000, gems=100, energy=100, arena_rank=1, grand_rank=1)
    client.exchange_stones = MagicMock(
        side_effect=lambda: (events.append("exchange"), MagicMock(exchange_info=None))[1]
    )
    client.fetch_player_status = MagicMock(
        side_effect=lambda: (events.append("status"), status)[1]
    )
    monkeypatch.setattr(mod, "resolve_account", lambda alias=None: "daily_user")
    monkeypatch.setattr(
        mod,
        "run_hero_raid",
        lambda *a, **k: (events.append("hero"), ([MagicMock(status=ResponseStatus.SUCCESS)], 0, None))[1],
    )
    monkeypatch.setattr(
        mod,
        "run_item_raid",
        lambda *a, **k: events.append("item"),
    )
    monkeypatch.setattr(
        mod,
        "run_hero_shopping",
        lambda *a, **k: (events.append("shop"), ([], None))[1],
    )

    payload = {"mission_id": 176, "calls": []}
    run_daily_raid(client, item_payload=payload, verbose=False)

    assert events == ["hero", "item", "shop", "exchange", "status"]
    assert client.exchange_stones.call_count == 1
    assert client.fetch_player_status.call_count == 1


def test_daily_raid_forwards_hero_shop_options(monkeypatch, mock_client, mock_sleep):
    """full-style options (mission list, recovery, hero shops) reach each step."""
    from hw_genie.commands import daily_raid as mod
    from hw_genie.commands.hero_shopping import TARGET_SHOP_IDS

    client, _ = mock_client
    client.exchange_stones = MagicMock(return_value=MagicMock(exchange_info=None))
    client.fetch_player_status = MagicMock(return_value=MagicMock())
    captured = {}

    def fake_hero(client, mission_ids, **kwargs):
        captured["hero"] = (list(mission_ids), kwargs)
        return ([], 0, None)

    def fake_item(client, payload, **kwargs):
        captured["item"] = kwargs

    def fake_shop(client, **kwargs):
        captured["shop"] = kwargs
        return ([], None)

    monkeypatch.setattr(mod, "resolve_account", lambda alias=None: "daily_user")
    monkeypatch.setattr(mod, "run_hero_raid", fake_hero)
    monkeypatch.setattr(mod, "run_item_raid", fake_item)
    monkeypatch.setattr(mod, "run_hero_shopping", fake_shop)

    run_daily_raid(
        client,
        item_payload={"mission_id": 176, "calls": []},
        hero_mission_ids=[1, 5],
        hero_allow_recovery=True,
        hero_shop_ids=TARGET_SHOP_IDS,
        exchange=False,
        status_check=False,
        verbose=False,
    )

    assert captured["hero"] == (
        [1, 5],
        {"times": 3, "allow_recovery": True, "status_check": False, "exchange": False, "verbose": False},
    )
    assert captured["item"]["status_check"] is False
    assert captured["item"]["verbose"] is False
    assert captured["shop"] == {
        "buy_soul_shop_items": True,
        "hero_shop_ids": TARGET_SHOP_IDS,
        "buy_pet_potions": True,
        "buy_town_shop_items": True,
        "verbose": False,
    }
    client.exchange_stones.assert_not_called()
    client.fetch_player_status.assert_not_called()


def test_daily_raid_stamina_empty_skips_only_item_raid(monkeypatch, mock_client, mock_sleep):
    """Stamina empty in hero raid skips item raid but still runs merged shop, exchange and status."""
    from hw_genie.commands import daily_raid as mod
    from hw_genie.commands.hero_shopping import TARGET_SHOP_IDS
    from hw_genie.core.client import PlayerStatus

    client, _ = mock_client
    calls = []
    client.exchange_stones = MagicMock(
        side_effect=lambda: (calls.append("exchange"), MagicMock(exchange_info=None))[1]
    )
    client.fetch_player_status = MagicMock(
        side_effect=lambda: (
            calls.append("status"),
            PlayerStatus(
                name="TestUser",
                level=130,
                gold=1000,
                gems=100,
                energy=100,
                arena_rank=1,
                grand_rank=1,
            ),
        )[1]
    )
    monkeypatch.setattr(mod, "resolve_account", lambda alias=None: "daily_user")
    monkeypatch.setattr(
        mod,
        "run_hero_raid",
        lambda *a, **k: (
            calls.append("hero"),
            ([MagicMock(status=ResponseStatus.STAMINA_ERROR)], 0, None),
        )[1],
    )
    monkeypatch.setattr(
        mod,
        "run_item_raid",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("item raid must be skipped")),
    )
    monkeypatch.setattr(
        mod,
        "run_hero_shopping",
        lambda *a, **k: (calls.append(("shop", k)), ([], None))[1],
    )

    run_daily_raid(
        client,
        item_payload={"mission_id": 176, "calls": []},
        hero_shop_ids=TARGET_SHOP_IDS,
        verbose=False,
    )

    assert calls[0] == "hero"
    assert calls[1][0] == "shop"
    shop_kwargs = calls[1][1]
    assert shop_kwargs["buy_pet_potions"] is True
    assert shop_kwargs["hero_shop_ids"] == TARGET_SHOP_IDS
    assert calls[2:] == ["exchange", "status"]
