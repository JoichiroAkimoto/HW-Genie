from types import SimpleNamespace

import pytest

from hw_genie.core.client import (
    ResponseStatus,
    raise_if_unexpected,
    response_error_name,
)


def test_response_error_name_extracts_name_and_defaults():
    assert response_error_name(SimpleNamespace(error_name="NotEnough")) == "NotEnough"
    assert response_error_name(SimpleNamespace(error_name=None)) == "unknown"
    assert response_error_name(SimpleNamespace(error_name="")) == "unknown"
    assert (
        response_error_name(SimpleNamespace(error_name=None), default="unexpected")
        == "unexpected"
    )


def test_raise_if_unexpected_raises_only_for_unexpected():
    class ReadError(Exception):
        pass

    res = SimpleNamespace(status=ResponseStatus.UNEXPECTED, error_name="parse_error")
    with pytest.raises(ReadError, match=r"action failed \(parse_error\)"):
        raise_if_unexpected(res, "action", ReadError)
    ok = SimpleNamespace(status=ResponseStatus.SUCCESS, error_name=None)
    raise_if_unexpected(ok, "action", ReadError)


def test_call_malformed_response(client_with_mock_session):
    """レスポンスが想定外の構造（キー不足など）の場合の挙動を検証"""
    client, mock_session = client_with_mock_session

    # 1. 'results'キーがない場合
    mock_session.post.return_value.status_code = 200
    mock_session.post.return_value.json.return_value = {"unexpected": "data"}
    
    res1 = client.call({"calls": [{"name": "test"}]})
    assert res1.status == ResponseStatus.UNEXPECTED
    assert res1.error_name == "empty_results"

    # 2. 'results'は空配列の場合
    mock_session.post.return_value.json.return_value = {"results": []}
    
    res2 = client.call({"calls": [{"name": "test"}]})
    assert res2.status == ResponseStatus.UNEXPECTED
    assert res2.error_name == "empty_results"

    # 3. 'results'はあるが'result'も'error'もない場合
    mock_session.post.return_value.json.return_value = {"results": [{}]}
    
    res3 = client.call({"calls": [{"name": "test"}]})
    assert res3.status == ResponseStatus.UNEXPECTED
    assert res3.error_name == "unknown_format"
