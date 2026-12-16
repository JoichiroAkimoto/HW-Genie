import logging
from unittest.mock import MagicMock, patch
import pytest
from datetime import datetime
import json
from requests.exceptions import HTTPError
from hw_genie.core.session_manager import SessionManager


# スクリプトのディレクトリをパスに追加

from . import dummy_responses as dummy
from hw_genie.core.auth import (
    AUTH_EXPIRED_MESSAGE,
    get_user_info,
    load_session,
    save_session,
    extract_headers_from_curl,
    extract_payload_from_curl,
)
from hw_genie.core.client import PlayerStatus


def test_extract_headers_from_curl():
    """curl コマンドから x-auth-* ヘッダーを正しく抽出できることを検証"""
    curl_cmd = (
        "curl 'https://api.example.com/' "
        "-H 'Accept: */*' "
        "-H 'X-Auth-Token: ps-abc-123' "
        "-H 'x-auth-player-id: 61405392' "
        "-H 'X-Auth-Session-Key;'"
    )
    headers = extract_headers_from_curl(curl_cmd)

    assert headers["x-auth-token"] == "ps-abc-123"
    assert headers["x-auth-player-id"] == "61405392"
    assert headers["x-auth-session-key"] == ""
    assert "accept" not in headers


def test_extract_payload_from_curl_multiple_valid():
    """ノイズ(stashClient)は除去し、複数の有効な命令は維持することを検証"""
    curl_cmd = (
        "curl '...' --data-raw '{\"calls\":["
        "{\"name\":\"stashClient\",\"args\":{}},"
        "{\"name\":\"missionRaid\",\"args\":{\"id\":123}},"
        "{\"name\":\"userGetInfo\",\"args\":{}}"
        "]}'"
    )
    payload = extract_payload_from_curl(curl_cmd)

    assert payload is not None
    assert len(payload["calls"]) == 2
    names = [c["name"] for c in payload["calls"]]
    assert "missionRaid" in names
    assert "userGetInfo" in names
    assert "stashClient" not in names


def test_extract_payload_from_curl_invalid_json_returns_none_and_logs(caplog):
    """壊れた JSON は None を返しつつ、失敗を debug ログに残す。"""
    curl_cmd = "curl '...' --data-raw '{not json}'"

    with caplog.at_level(logging.DEBUG, logger="hw_genie.core.auth"):
        payload = extract_payload_from_curl(curl_cmd)

    assert payload is None
    assert "extract_payload_from_curl" in caplog.text


def test_extract_payload_from_curl_unexpected_error_propagates(monkeypatch):
    """JSONDecodeError 等の想定内エラー以外は握りつぶさず伝播させる。"""
    import hw_genie.core.auth as auth_module

    def boom(_payload_str):
        raise RuntimeError("bug")

    monkeypatch.setattr(auth_module.json, "loads", boom)
    curl_cmd = "curl '...' --data-raw '{\"calls\": []}'"

    with pytest.raises(RuntimeError, match="bug"):
        extract_payload_from_curl(curl_cmd)


@patch("requests.post")
def test_get_user_info_malformed_result_returns_error(mock_post):
    """ident の無い結果は KeyError として捕捉し、エラーを返す (従来挙動の維持)。"""
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {"results": [{"result": {"response": {}}}]}
    mock_post.return_value = mock_response

    info = get_user_info({"x-request-id": "100"})

    assert info["status"] == "error"
    assert "ident" in info["message"]


@patch("requests.post")
def test_get_user_info_unexpected_error_propagates(mock_post):
    """想定外の例外はエラーレスポンスに化けさせず伝播させる。"""
    mock_post.side_effect = RuntimeError("bug")

    with pytest.raises(RuntimeError, match="bug"):
        get_user_info({"x-request-id": "100"})


def test_extract_payload_from_curl_recursion_error_returns_none_and_logs(monkeypatch, caplog):
    """深すぎる JSON の RecursionError も None + debug ログとして扱う。"""
    import hw_genie.core.auth as auth_module

    def boom(_payload_str):
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(auth_module.json, "loads", boom)
    curl_cmd = "curl '...' --data-raw '{\"calls\": []}'"

    with caplog.at_level(logging.DEBUG, logger="hw_genie.core.auth"):
        payload = extract_payload_from_curl(curl_cmd)

    assert payload is None
    assert "extract_payload_from_curl" in caplog.text


@patch("requests.post")
def test_get_user_info_recursion_error_returns_error(mock_post):
    """深すぎるレスポンス JSON の RecursionError はエラーレスポンスとして返す。"""
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.side_effect = RecursionError("maximum recursion depth exceeded")
    mock_post.return_value = mock_response

    info = get_user_info({"x-request-id": "100"})

    assert info["status"] == "error"
    assert info["message"] == "maximum recursion depth exceeded"


@patch("requests.post")
def test_get_user_info_success(mock_post):
    """API レスポンスからユーザー情報を正しく抽出できることを検証"""
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = dummy.USER_INFO_SUCCESS
    mock_post.return_value = mock_response

    headers = {"x-request-id": "100"}
    info = get_user_info(headers)

    assert info["status"] == "success"
    assert info["player"].name == "TestPlayer"
    assert info["player"].level == 120
    assert info["player"].energy == 150
    assert info["player"].arena_rank == 42
    assert info["player"].grand_rank == 15
    assert "last_updated" in info
    try:
        datetime.fromisoformat(info["last_updated"])
    except ValueError:
        pytest.fail("last_updated is not a valid ISO format")


@patch("requests.post")
def test_get_user_info_invalid_signature_body(mock_post):
    """非 JSON の "Invalid signature" 応答はセッション失効として分類される（回帰防止）"""
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.text = "Invalid signature"
    mock_response.json.side_effect = json.JSONDecodeError("Expecting value: line 1 column 1 (char 0)", "", 0)
    mock_post.return_value = mock_response

    info = get_user_info({"x-request-id": "100"})

    assert info["status"] == "error"
    assert info["message"] == AUTH_EXPIRED_MESSAGE


@patch("requests.post")
def test_get_user_info_non_json_body_shows_text(mock_post):
    """JSON でないその他の応答は本文の一部をメッセージに含める"""
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.text = "Internal Server Error"
    mock_response.json.side_effect = ValueError("not json")
    mock_post.return_value = mock_response

    info = get_user_info({"x-request-id": "100"})

    assert info["status"] == "error"
    assert "Internal Server Error" in info["message"]


@patch("requests.post")
def test_get_user_info_empty_body(mock_post):
    """空ボディの応答は "Empty response" として報告される"""
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.text = ""
    mock_response.json.side_effect = json.JSONDecodeError("Expecting value: line 1 column 1 (char 0)", "", 0)
    mock_post.return_value = mock_response

    info = get_user_info({"x-request-id": "100"})

    assert info["status"] == "error"
    assert info["message"] == "Empty response from API"


@patch("requests.post")
def test_get_user_info_http_401(mock_post):
    """HTTP 401 はセッション失効として報告される"""
    mock_response = MagicMock()
    mock_response.status_code = 401
    mock_post.return_value = mock_response

    info = get_user_info({"x-request-id": "100"})

    assert info["status"] == "error"
    assert info["message"] == AUTH_EXPIRED_MESSAGE


@patch("requests.post")
def test_get_user_info_http_403_invalid_signature(mock_post):
    """HTTP 403 + text/plain の "Invalid signature" もセッション失効として報告される"""
    mock_response = MagicMock()
    mock_response.status_code = 403
    mock_response.text = "Invalid signature"
    mock_response.raise_for_status.side_effect = HTTPError(response=mock_response)
    mock_post.return_value = mock_response

    info = get_user_info({"x-request-id": "100"})

    assert info["status"] == "error"
    assert info["message"] == AUTH_EXPIRED_MESSAGE


@patch("requests.post")
def test_get_user_info_http_error_without_signature_keeps_generic_message(mock_post):
    """署名以外の理由の HTTP エラーは従来どおり例外メッセージ（失効と誤分類しない）"""
    mock_response = MagicMock()
    mock_response.status_code = 502
    mock_response.text = "Bad Gateway"
    mock_response.raise_for_status.side_effect = HTTPError(
        "502 Server Error: Bad Gateway", response=mock_response
    )
    mock_post.return_value = mock_response

    info = get_user_info({"x-request-id": "100"})

    assert info["status"] == "error"
    assert info["message"] != AUTH_EXPIRED_MESSAGE
    assert "Bad Gateway" in info["message"]


@patch("requests.post")
@pytest.mark.parametrize(
    "error_body",
    [
        dummy.INVALID_SESSION_RESPONSE,
        dummy.AUTH_ERROR_RESPONSE,
    ],
)
def test_get_user_info_json_auth_error_shape(mock_post, error_body):
    """JSON の認証エラー形状（InvalidSession / "auth"）はセッション失効として報告される"""
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = error_body
    mock_post.return_value = mock_response

    info = get_user_info({"x-request-id": "100"})

    assert info["status"] == "error"
    assert info["message"] == AUTH_EXPIRED_MESSAGE


@patch("requests.post")
def test_get_user_info_non_auth_error_shape_falls_through(mock_post):
    """認証以外のエラー形状（例: notEnoughStamina）は認証失効と誤分類しない"""
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {"error": {"name": "notEnoughStamina"}}
    mock_post.return_value = mock_response

    info = get_user_info({"x-request-id": "100"})

    assert info["status"] == "error"
    assert info["message"] == "API error"


def test_session_save_load():
    """セッションが DB 経由で保存・取得でき、署名ヘッダーは保存対象から外れる。"""
    test_data = {
        "headers": {"token": "test", "x-auth-signature": "test-signature"},
        "player": {"id": "test_id", "name": "test"},
    }

    save_session(test_data, account="test_acc")

    # 保存境界で署名が除外されていること（load 側の除外に依存しない）
    stored = SessionManager.repo.get_data("test_acc")
    assert stored["headers"] == {"token": "test"}

    loaded = load_session(account="test_acc")
    assert loaded["headers"] == {"token": "test"}
    assert loaded["player"] == PlayerStatus(name="test")


@patch("requests.post")
def test_get_user_info_normalizes_string_fields_and_bad_refillable(mock_post):
    """level 文字列・name None/空白・不正 refillable でも安全に PlayerStatus 化する。"""
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {
        "results": [
            {
                "ident": "body",
                "result": {
                    "response": {
                        "id": " 123 ",
                        "name": "  TestPlayer  ",
                        "level": "130",
                        "gold": "1000",
                        "starMoney": "50",
                        "gems": "999",
                        "timeZone": "3",
                        "nextDayTs": "1700000000",
                        "refillable": [
                            "bad",
                            None,
                            {"id": True, "amount": 999},
                            {"id": 1, "amount": "42"},
                        ],
                    }
                },
            },
            {
                "ident": "arena",
                "result": {"response": {"arenaPlace": "42", "grandPlace": "15"}},
            },
        ]
    }
    mock_post.return_value = mock_response

    info = get_user_info({"x-request-id": "100"})

    assert info["status"] == "success"
    player = info["player"]
    assert player.id == "123"
    assert player.name == "TestPlayer"
    assert player.level == 130
    assert player.gold == 1000
    assert player.gems == 50
    assert player.energy == 42
    assert player.arena_rank == 42
    assert player.grand_rank == 15
    assert player.timezone == 3
    assert player.next_day_ts == 1700000000
    assert player.is_valid is True


@pytest.mark.parametrize("raw_name", [None, "", "   ", [], 123])
@patch("requests.post")
def test_get_user_info_invalid_name_falls_back_to_unknown(mock_post, raw_name):
    """name が非文字列・空白のみでも UNKNOWN_NAME に正規化される。"""
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {
        "results": [
            {
                "ident": "body",
                "result": {
                    "response": {
                        "id": ["bad"],
                        "name": raw_name,
                        "level": "130",
                        "refillable": {"id": 1, "amount": 10},
                    }
                },
            }
        ]
    }
    mock_post.return_value = mock_response

    info = get_user_info({"x-request-id": "100"})

    assert info["status"] == "success"
    assert info["player"].name == PlayerStatus.UNKNOWN_NAME
    assert info["player"].id == "Unknown"
    assert info["player"].energy == 0
    assert info["player"].level == 130


@pytest.mark.parametrize(
    "res_data",
    [
        {"results": "bad"},
        {"results": ["bad"]},
        {"results": [{"ident": "body", "result": "bad"}]},
        {"results": [{"ident": "body", "result": {"response": "bad"}}]},
    ],
)
@patch("requests.post")
def test_get_user_info_malformed_results_shapes_return_error(mock_post, res_data):
    """results/result/response の不正形状は例外漏れせず error を返す。"""
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = res_data
    mock_post.return_value = mock_response

    info = get_user_info({"x-request-id": "100"})

    assert info["status"] == "error"
    assert "message" in info
