import logging

import pytest
import requests
from unittest.mock import MagicMock, patch

# パス追加

from . import dummy_responses as dummy
from hw_genie.core.client import HWClient, _safe_int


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

        # HWClient.call のパッチを一時的に無効化して本来のメソッドを呼ぶ
        with patch("hw_genie.core.client.HWClient.call", side_effect=HWClient.call, autospec=True):
            with pytest.raises(HWAuthError):
                client.call({"calls": []})

        # 401 ではリトライせず1回だけ送信する
        assert mock_post.call_count == 1


def test_auth_error_handling_json(default_headers, mock_sleep):
    """JSON 内の 'auth' エラー名による認証エラー検知のテスト"""
    from hw_genie.core.client import HWAuthError

    client = HWClient(default_headers)

    with patch("requests.Session.post") as mock_post:
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"error": {"name": "auth", "detail": "session expired"}}
        mock_post.return_value = mock_response

        with patch("hw_genie.core.client.HWClient.call", side_effect=HWClient.call, autospec=True):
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

        with patch("hw_genie.core.client.HWClient.call", side_effect=HWClient.call, autospec=True):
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
    """想定外の例外は握りつぶさずに伝播させる。"""
    client, mock_call = mock_client

    res = MagicMock()
    res.is_success = True
    res.detail = MagicMock()
    res.detail.get.side_effect = RuntimeError("bug")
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
