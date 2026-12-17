import logging

import pytest
import requests
from unittest.mock import MagicMock, patch

# パス追加

from . import dummy_responses as dummy
from hw_genie.core.client import HWClient, PlayerStatus, _safe_int


def test_exchange_stones_multi(mock_client, mock_sleep):
    """複数のヒーローIDが含まれる場合の換金テスト"""
    client, mock_call = mock_client

    # モックレスポンスの設定
    res = MagicMock()
    res.is_success = True
    res.detail = dummy.INVENTORY_EXCHANGE_STONES_MULTI["results"][0]["result"]
    mock_call.return_value = res

    result = client.exchange_stones()

    assert result.is_success
    assert result.exchange_info is not None
    # 5 (ID:3) + 3 (ID:12) + 7 (ID:8) = 15
    assert result.exchange_info.stones == 15


def test_exchange_stones_single(mock_client, mock_sleep):
    """単一のヒーローIDが含まれる場合の換金テスト"""
    client, mock_call = mock_client

    res = MagicMock()
    res.is_success = True
    res.detail = dummy.INVENTORY_EXCHANGE_STONES_SINGLE["results"][0]["result"]
    mock_call.return_value = res

    result = client.exchange_stones()

    assert result.is_success
    assert result.exchange_info.stones == 2


def test_stamina_error_handling(mock_client, mock_sleep):
    """スタミナエラーのパーステスト"""
    client, mock_call = mock_client

    # call() の中でパースは HWClient 自体の責務だが、
    # ここでは call() が返す HWResponse オブジェクトが期待通りかを確認する
    # (元々の unittest は requests.post を直接 patch していたが、
    # HWClient.call のテストとしてリライトする)

    res = MagicMock()
    res.is_success = False
    res.error_name = "notEnoughStamina"
    mock_call.return_value = res

    result = client.call({"calls": []})

    assert not result.is_success
    assert result.error_name == "notEnoughStamina"


def test_auth_error_handling_401(default_headers, mock_sleep):
    """HTTP 401 による認証エラー検知のテスト"""
    from hw_genie.core.client import HWAuthError

    client = HWClient(default_headers)

    with patch("requests.Session.post") as mock_post:
        mock_response = MagicMock()
        mock_response.status_code = 401
        mock_post.return_value = mock_response

        with pytest.raises(HWAuthError):
            client.call({"calls": []})


def test_auth_error_handling_json(default_headers, mock_sleep):
    """JSON 内の 'auth' エラー名による認証エラー検知のテスト"""
    from hw_genie.core.client import HWAuthError

    client = HWClient(default_headers)

    with patch("requests.Session.post") as mock_post:
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"error": {"name": "auth", "detail": "session expired"}}
        mock_post.return_value = mock_response

        with pytest.raises(HWAuthError):
            client.call({"calls": []})


def test_auth_error_handling_invalid_session(default_headers, mock_sleep):
    """InvalidSession による認証エラー検知のテスト"""
    from hw_genie.core.client import HWAuthError

    client = HWClient(default_headers)

    with patch("requests.Session.post") as mock_post:
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"error": {"name": "InvalidSession", "description": "session expired"}}
        mock_post.return_value = mock_response

        with pytest.raises(HWAuthError):
            client.call({"calls": []})


def test_update_headers_never_moves_request_id_backwards(default_headers, mock_sleep):
    """A stale DB snapshot must not rewind the request id."""
    client = HWClient(default_headers)
    client.update_headers({**default_headers, "x-request-id": "150"})
    assert client.request_id == 150
    client.update_headers({**default_headers, "x-request-id": "120"})
    assert client.request_id == 150


def test_player_status_is_valid():
    from hw_genie.core.client import PlayerStatus

    # 両方デフォルト値 → 無効
    assert not PlayerStatus(name="Unknown", level=0).is_valid

    # name は有効だが level が 0 → 無効
    assert not PlayerStatus(name="Alice", level=0).is_valid

    # level は有効だが name が Unknown → 無効
    assert not PlayerStatus(name="Unknown", level=130).is_valid

    # 両方有効 → 有効
    assert PlayerStatus(name="Alice", level=130).is_valid


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (42, 42),
        ("42", 42),
        ("0", 0),
        (0, 0),
        ("abc", 0),
        ({}, 0),
        ([], 0),
        (3.14, 3),
        ("", 0),
        ("123.0", 123),
        ("45.7", 45),
        ("3.99", 3),
        ("1e5", 100000),
        ("1.5e3", 1500),
    ],
)
def test_safe_int_normal(value, expected):
    assert _safe_int(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, 0),
        (True, 0),
        (False, 0),
    ],
)
def test_safe_int_bool_none(value, expected):
    assert _safe_int(value) == expected
    assert _safe_int(value, default=-1) == -1


def test_safe_int_custom_default():
    assert _safe_int("nope", default=99) == 99


def test_update_action_tss_updates_context_and_stash_params():
    """_update_action_tss は context と stashClient 内部 params の actionTs を更新する。"""
    payload = {
        "calls": [
            {"name": "a", "context": {"actionTs": 0}},
            {
                "name": "stashClient",
                "args": {
                    "data": [
                        {"params": {"actionTs": 0, "keep": 1}},
                        {"params": {"other": 2}},
                        "not-a-dict",
                    ]
                },
            },
            {"name": "b"},
        ]
    }

    with patch("hw_genie.core.client.time.time", return_value=1234567890):
        HWClient._update_action_tss(payload)

    assert payload["calls"][0]["context"]["actionTs"] == 1234567890
    assert payload["calls"][1]["args"]["data"][0]["params"] == {"actionTs": 1234567890, "keep": 1}
    assert payload["calls"][1]["args"]["data"][1]["params"] == {"other": 2}
    assert "context" not in payload["calls"][2]


def test_update_action_tss_without_calls_is_noop():
    payload = {"something": 1}
    HWClient._update_action_tss(payload)
    assert payload == {"something": 1}


def test_parse_response_global_auth_error_raises():
    from hw_genie.core.client import HWAuthError

    with pytest.raises(HWAuthError):
        HWClient._parse_response({"error": {"name": "auth"}}, 42)


def test_parse_response_single_success_and_error():
    from hw_genie.core.client import ResponseStatus

    ok = HWClient._parse_response({"results": [{"result": {"ok": True}}]}, 7)
    assert ok.status == ResponseStatus.SUCCESS
    assert ok.detail == {"ok": True}
    assert ok.request_id == 7

    err = HWClient._parse_response({"results": [{"error": {"name": "notEnoughStamina"}}]}, 7)
    assert err.status == ResponseStatus.ERROR
    assert err.error_name == "notEnoughStamina"


def test_parse_response_multiple_results_keyed_by_ident():
    res = HWClient._parse_response(
        {"results": [{"ident": "x", "result": 1}, {"result": 2}]}, 9
    )
    assert res.is_success
    assert res.detail == {"x": {"ident": "x", "result": 1}, "1": {"result": 2}}


def test_parse_response_empty_results_is_unexpected():
    from hw_genie.core.client import ResponseStatus

    res = HWClient._parse_response({"results": []}, 3)
    assert res.status == ResponseStatus.UNEXPECTED
    assert res.error_name == "empty_results"
    assert res.request_id == 3


def test_send_once_signs_the_body_it_posts(default_headers):
    """_send_once は送信 body に対して署名し、レスポンスをそのまま返す。"""
    from hw_genie.core.signing import compute_signature

    session = MagicMock()
    response = MagicMock(status_code=200)
    response.raise_for_status.return_value = None
    session.post.return_value = response
    client = HWClient(default_headers, session=session)
    headers = client.get_headers()

    returned = client._send_once({"calls": [{"name": "test", "ident": "x"}]}, headers)

    assert returned is response
    body = session.post.call_args.kwargs["data"].decode("utf-8")
    assert headers["x-auth-signature"] == compute_signature(headers, body)


def test_send_once_unserializable_payload_raises_internal_error(default_headers):
    from hw_genie.core.client import _InvalidPayloadError

    session = MagicMock()
    client = HWClient(default_headers, session=session)

    with pytest.raises(_InvalidPayloadError):
        client._send_once({"calls": [{"args": {"v": object()}}]}, client.get_headers())
    session.post.assert_not_called()


def test_decode_response_json_plain_text_invalid_signature_is_auth_error():
    from hw_genie.core.client import HWAuthError

    response = MagicMock(status_code=200)
    response.text = "Invalid signature"
    response.json.side_effect = ValueError("not json")

    with pytest.raises(HWAuthError):
        HWClient._decode_response_json(response)


def test_exchange_stones_unparseable_detail_logs_warning_and_zero(mock_client, mock_sleep, caplog):
    """換金詳細のパース失敗は握りつぶさず警告ログを残し、stones=0 として扱う。"""
    client, mock_call = mock_client

    res = MagicMock()
    res.is_success = True
    res.detail = {"response": {"cost": {"fragmentHero": {"3": "not-a-number"}}}}
    mock_call.return_value = res

    with caplog.at_level(logging.WARNING):
        result = client.exchange_stones()

    assert result.exchange_info.stones == 0
    assert "exchange_stones" in caplog.text


def test_exchange_stones_unexpected_parse_error_propagates(mock_client, mock_sleep):
    """dict サブクラスの .get から出る想定外例外は握りつぶさずに伝播させる。

    exchange_stones は detail を ``isinstance(detail, dict)`` で受理するため、
    RaisingDict は正規の dict detail として .get が呼ばれ、想定外の
    RuntimeError は except 対象外のまま呼び出し側へ伝播する。
    """
    client, mock_call = mock_client

    class RaisingDict(dict):
        def get(self, key, default=None):
            raise RuntimeError("bug")

    res = MagicMock()
    res.is_success = True
    res.detail = RaisingDict()
    mock_call.return_value = res

    with pytest.raises(RuntimeError, match="bug"):
        client.exchange_stones()


def test_call_other_request_exception_returns_unexpected_without_retry(default_headers, mock_sleep):
    """Timeout/Connection/HTTP 以外の RequestException はリトライせず UNEXPECTED を返す。"""
    from hw_genie.core.client import ResponseStatus

    session = MagicMock()
    session.post.side_effect = requests.exceptions.InvalidURL("bad url")
    client = HWClient(default_headers, session=session)

    res = client.call({"calls": []})

    assert res.status == ResponseStatus.UNEXPECTED
    assert res.error_name == "network_or_parse_error"
    assert session.post.call_count == 1


def test_call_malformed_response_shape_returns_unexpected(default_headers, mock_sleep):
    """results が数値のような想定外の形でも TypeError を UNEXPECTED に変換する。"""
    from hw_genie.core.client import ResponseStatus

    session = MagicMock()
    response = MagicMock(status_code=200)
    response.raise_for_status.return_value = None
    response.json.return_value = {"results": 123}
    session.post.return_value = response
    client = HWClient(default_headers, session=session)

    res = client.call({"calls": []})

    assert res.status == ResponseStatus.UNEXPECTED
    assert res.error_name == "network_or_parse_error"


def test_call_recursion_error_from_response_json_returns_unexpected(default_headers, mock_sleep):
    """深すぎるレスポンス JSON の RecursionError は UNEXPECTED として返す。"""
    from hw_genie.core.client import ResponseStatus

    session = MagicMock()
    response = MagicMock(status_code=200)
    response.raise_for_status.return_value = None
    response.json.side_effect = RecursionError("maximum recursion depth exceeded")
    session.post.return_value = response
    client = HWClient(default_headers, session=session)

    res = client.call({"calls": []})

    assert res.status == ResponseStatus.UNEXPECTED
    assert res.error_name == "network_or_parse_error"


def test_send_once_recursion_error_becomes_invalid_payload(default_headers):
    """深すぎる payload の RecursionError も直列化失敗として invalid_payload 経路に入れる。"""
    from hw_genie.core.client import _InvalidPayloadError

    session = MagicMock()
    client = HWClient(default_headers, session=session)

    with patch(
        "hw_genie.core.client.serialize_body",
        side_effect=RecursionError("maximum recursion depth exceeded"),
    ):
        with pytest.raises(_InvalidPayloadError):
            client._send_once({"calls": []}, client.get_headers())
    session.post.assert_not_called()


def test_exchange_stones_empty_list_cost_treats_as_zero_without_warning(
    mock_client, mock_sleep, caplog
):
    """cost が空配列でも警告・例外にせず stones=0 とする。"""
    client, mock_call = mock_client
    res = MagicMock()
    res.is_success = True
    res.detail = {"response": {"cost": [], "reward": {"coin": {"5": 0}}}}
    mock_call.return_value = res
    with caplog.at_level(logging.WARNING):
        result = client.exchange_stones()
    assert result.exchange_info.stones == 0
    assert "exchange_stones" not in caplog.text


def test_exchange_stones_list_cost_sums_fragment_hero_entries(
    mock_client, mock_sleep, caplog
):
    """cost が配列で各要素に fragmentHero がある場合も合算する。"""
    client, mock_call = mock_client
    res = MagicMock()
    res.is_success = True
    res.detail = {
        "response": {
            "cost": [
                {"fragmentHero": {"3": 5}},
                {"fragmentHero": {"12": 4}},
            ]
        }
    }
    mock_call.return_value = res
    with caplog.at_level(logging.WARNING):
        result = client.exchange_stones()
    assert result.exchange_info.stones == 9
    assert "exchange_stones" not in caplog.text


@pytest.mark.parametrize(
    "detail",
    [
        {"user": ["not-a-dict"], "arena": {"result": {"response": ["not-a-dict"]}}},
        {"user": {"result": {"response": []}}, "arena": "bad"},
        {"user": {"result": "bad"}, "arena": []},
        {"user": {"result": {"response": {"name": None}}}, "arena": {}},
        {"user": {"result": {"response": {"name": []}}}, "arena": {}},
        {"user": {"result": {"response": {"name": "   "}}}, "arena": {}},
        "not-a-dict",
        None,
    ],
)
def test_fetch_player_status_handles_unexpected_response_shapes(detail):
    """fetch_player_status は想定外の detail 構造でも例外にせず既定値を返す。"""
    client = HWClient(headers={"x-auth-token": "test"})
    res = MagicMock()
    res.is_success = True
    res.detail = detail
    client.call = MagicMock(return_value=res)

    status = client.fetch_player_status()

    assert status.name == PlayerStatus.UNKNOWN_NAME
    assert status.level == 0
    assert status.energy == 0


def test_fetch_player_status_ignores_non_list_refillable():
    """refillable が list 以外でも落ちず energy=0 になる。"""
    client = HWClient(headers={"x-auth-token": "test"})
    res = MagicMock()
    res.is_success = True
    res.detail = {
        "user": {
            "result": {
                "response": {
                    "name": "Alice",
                    "level": "130",
                    "gold": "100",
                    "starMoney": 10,
                    "refillable": {"id": 1, "amount": 50},
                }
            }
        },
        "arena": {"result": {"response": {"arenaPlace": 5, "grandPlace": 7}}},
    }
    client.call = MagicMock(return_value=res)

    status = client.fetch_player_status()

    assert isinstance(status, PlayerStatus)
    assert status.name == "Alice"
    assert status.level == 130
    assert status.energy == 0
    assert status.arena_rank == 5
    assert status.grand_rank == 7


def test_exchange_stones_list_cost_sums_duplicate_hero_ids(
    mock_client, mock_sleep, caplog
):
    """cost 配列で同じヒーローIDが複数出ても上書きせず合算する。"""
    client, mock_call = mock_client
    res = MagicMock()
    res.is_success = True
    res.detail = {
        "response": {
            "cost": [
                {"fragmentHero": {"3": 5}},
                {"fragmentHero": {"3": 4}},
            ]
        }
    }
    mock_call.return_value = res
    with caplog.at_level(logging.WARNING):
        result = client.exchange_stones()
    assert result.exchange_info.stones == 9
    assert "exchange_stones" not in caplog.text


@pytest.mark.parametrize(
    "cost",
    [
        ["bad"],
        [{"fragmentHero": []}],
        {"fragmentHero": []},
        {"fragmentHero": "bad"},
        {"fragmentHero": {"3": True}},
        {"fragmentHero": {"3": 2.5}},
        123,
    ],
)
def test_exchange_stones_malformed_cost_warns_and_zero(
    mock_client, mock_sleep, caplog, cost
):
    """cost 配列内の非 dict 要素・非 dict fragmentHero・想定外型も警告して 0。"""
    client, mock_call = mock_client
    res = MagicMock()
    res.is_success = True
    res.detail = {"response": {"cost": cost}}
    mock_call.return_value = res
    with caplog.at_level(logging.WARNING):
        result = client.exchange_stones()
    assert result.exchange_info.stones == 0
    assert "exchange_stones" in caplog.text


def test_fetch_player_status_strips_valid_name():
    """有効な name は前後空白を除去して返す。"""
    client = HWClient(headers={"x-auth-token": "test"})
    res = MagicMock()
    res.is_success = True
    res.detail = {
        "user": {"result": {"response": {"name": "  Alice  ", "level": 1}}},
        "arena": {"result": {"response": {}}},
    }
    client.call = MagicMock(return_value=res)
    assert client.fetch_player_status().name == "Alice"


def test_fetch_player_status_refillable_list_skips_malformed_and_reads_energy():
    """refillable list の非 dict / bool id を飛ばし、正常な id=1 から energy を読む。"""
    client = HWClient(headers={"x-auth-token": "test"})
    res = MagicMock()
    res.is_success = True
    res.detail = {
        "user": {
            "result": {
                "response": {
                    "name": "Alice",
                    "level": 130,
                    "refillable": [
                        "bad",
                        None,
                        {"id": True, "amount": 50},
                        {"id": 1, "amount": 42},
                    ],
                }
            }
        },
        "arena": {"result": {"response": {}}},
    }
    client.call = MagicMock(return_value=res)
    status = client.fetch_player_status()
    assert status.energy == 42


@pytest.mark.parametrize(
    "detail",
    [
        {"response": ["bad"]},
        {"response": None},
        ["bad"],
        [],
        "",
        0,
    ],
)
def test_exchange_stones_non_dict_response_warns_and_zero(
    mock_client, mock_sleep, caplog, detail
):
    """exchange_stones の response / detail が非 dict でも警告して stones=0。"""
    client, mock_call = mock_client
    res = MagicMock()
    res.is_success = True
    res.detail = detail
    mock_call.return_value = res
    with caplog.at_level(logging.WARNING):
        result = client.exchange_stones()
    assert result.exchange_info.stones == 0
    assert "exchange_stones" in caplog.text


@pytest.mark.parametrize(
    "raw,expected_name,expected_id",
    [
        ({"name": None, "level": 130, "id": None}, "Unknown", "Unknown"),
        ({"name": [], "level": 130, "id": []}, "Unknown", "Unknown"),
        ({"name": "   ", "level": 130, "id": "   "}, "Unknown", "Unknown"),
        ({"name": " Alice ", "id": " p1 "}, "Alice", "p1"),
        ({"name": "Alice", "id": 123}, "Alice", "123"),
        ({"name": "Alice", "id": True}, "Alice", "Unknown"),
    ],
)
def test_player_status_from_dict_normalizes_name_and_id(
    raw, expected_name, expected_id
):
    """from_dict も name/id の非文字列・空白を正規化する。"""
    status = PlayerStatus.from_dict(raw)
    assert status.name == expected_name
    assert status.id == expected_id


def test_exchange_stones_none_detail_is_zero_without_warning(mock_client, mock_sleep, caplog):
    """detail=None は未取得相当として警告せず stones=0 を返す。"""
    client, mock_call = mock_client
    res = MagicMock()
    res.is_success = True
    res.detail = None
    mock_call.return_value = res
    with caplog.at_level(logging.WARNING):
        result = client.exchange_stones()
    assert result.exchange_info.stones == 0
    assert "exchange_stones" not in caplog.text


def test_exchange_stones_non_dict_magicmock_detail_warns_and_zero(
    mock_client, mock_sleep, caplog
):
    """dict でない MagicMock detail は .get を呼ばず TypeError で警告+0 にする。"""
    client, mock_call = mock_client
    res = MagicMock()
    res.is_success = True
    res.detail = MagicMock()
    res.detail.get.side_effect = AssertionError(".get must not be called")
    mock_call.return_value = res
    with caplog.at_level(logging.WARNING):
        result = client.exchange_stones()
    assert result.exchange_info.stones == 0
    assert "exchange_stones" in caplog.text
    res.detail.get.assert_not_called()


def test_fetch_player_status_uses_from_dict_normalization_for_id():
    """fetch_player_status も id を from_dict 経由で正規化して返す。"""
    client = HWClient(headers={"x-auth-token": "test"})
    res = MagicMock()
    res.is_success = True
    res.detail = {
        "user": {"result": {"response": {"id": 123, "name": "Alice", "level": "130"}}},
        "arena": {"result": {"response": {}}},
    }
    client.call = MagicMock(return_value=res)
    status = client.fetch_player_status()
    assert status.id == "123"
    assert status.level == 130
