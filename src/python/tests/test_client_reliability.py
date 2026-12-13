import pytest
import requests
from unittest.mock import MagicMock, patch
from hw_genie.core.client import ResponseStatus, HWAuthError


@pytest.fixture(autouse=True)
def mock_sleep():
    with patch("time.sleep"):
        yield


def test_retry_on_timeout(client_with_mock_session):
    """タイムアウト発生時にリトライされることを検証"""
    client, mock_session = client_with_mock_session

    # 2回タイムアウトし、3回目に成功する
    mock_session.post.side_effect = [
        requests.exceptions.Timeout("Timeout!"),
        requests.exceptions.Timeout("Timeout!"),
        MagicMock(status_code=200, json=lambda: {"results": [{"result": {"status": "ok"}}]}),
    ]

    res = client.call({"calls": []})
    assert res.is_success
    assert mock_session.post.call_count == 3


def test_retry_on_429_rate_limit(client_with_mock_session):
    """HTTP 429 (Too Many Requests) 発生時にリトライされることを検証"""
    client, mock_session = client_with_mock_session

    # 1回 429、2回目に成功
    resp_429 = MagicMock(status_code=429)
    # HTTPError に response を紐付ける
    error_429 = requests.exceptions.HTTPError("429 Client Error", response=resp_429)
    resp_429.raise_for_status.side_effect = error_429

    resp_200 = MagicMock(status_code=200)
    resp_200.json.return_value = {"results": [{"result": {"status": "ok"}}]}

    mock_session.post.side_effect = [resp_429, resp_200]

    res = client.call({"calls": []})
    assert res.is_success
    assert mock_session.post.call_count == 2


def test_no_retry_on_401_auth_error(client_with_mock_session):
    """HTTP 401 (Unauthorized) 発生時はリトライせず即座に HWAuthError を投げることを検証"""
    client, mock_session = client_with_mock_session
    mock_session.post.return_value = MagicMock(status_code=401)

    with pytest.raises(HWAuthError):
        client.call({"calls": []})

    assert mock_session.post.call_count == 1


def test_max_retries_exceeded(client_with_mock_session):
    """最大リトライ回数を超えた場合に最終的なエラーが返ることを検証"""
    client, mock_session = client_with_mock_session
    mock_session.post.side_effect = requests.exceptions.ConnectionError("Connection failed")

    res = client.call({"calls": []})
    assert res.status == ResponseStatus.UNEXPECTED
    assert "Connection failed" in res.detail
    # Assuming MAX_RETRIES = 3, so 1 initial + 3 retries = 4 calls
    assert mock_session.post.call_count > 1


def test_retry_on_500_server_error(client_with_mock_session):
    """HTTP 500 系のサーバーエラー時にリトライされることを検証"""
    client, mock_session = client_with_mock_session

    resp_500 = MagicMock(status_code=500)
    # HTTPError に response を紐付ける
    error_500 = requests.exceptions.HTTPError("500 Server Error", response=resp_500)
    resp_500.raise_for_status.side_effect = error_500

    resp_200 = MagicMock(status_code=200)
    resp_200.json.return_value = {"results": [{"result": {"status": "ok"}}]}

    mock_session.post.side_effect = [resp_500, resp_200]

    res = client.call({"calls": []})
    assert res.is_success
    assert mock_session.post.call_count == 2


def test_unexpected_error_propagates_instead_of_unexpected_response(client_with_mock_session):
    """想定外の RuntimeError は network_or_parse_error に化けさせず伝播させる。"""
    client, mock_session = client_with_mock_session
    mock_session.post.side_effect = RuntimeError("bug in transport")

    with pytest.raises(RuntimeError, match="bug in transport"):
        client.call({"calls": []})


def test_repeated_calls_reuse_injected_session_and_increment_request_id(client_with_mock_session):
    """注入された同一セッションへの複数回呼び出しで request-id が毎回増える。"""
    client, mock_session = client_with_mock_session
    ok = MagicMock(status_code=200)
    ok.json.return_value = {"results": [{"result": {"status": "ok"}}]}
    mock_session.post.return_value = ok

    for _ in range(3):
        assert client.call({"calls": []}).is_success

    assert mock_session.post.call_count == 3
    posted_ids = [c.kwargs["headers"]["x-request-id"] for c in mock_session.post.call_args_list]
    assert posted_ids == ["101", "102", "103"]
