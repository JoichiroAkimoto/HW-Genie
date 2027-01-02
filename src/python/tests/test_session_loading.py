from types import SimpleNamespace

import pytest
from hw_genie.core.client import load_session_headers
from hw_genie.core.session_manager import SessionManager

def test_load_session_headers_no_arg_single_account():
    """アカウント指定なしで、DBに単一アカウントのみの場合は自動選択されること"""
    data = {"headers": {"x-auth-token": "your-db-token"}, "player": {"id": "default_id", "name": "Default"}}
    SessionManager.repo.save_data("Default", data)

    headers = load_session_headers()
    assert headers["x-auth-token"] == "your-db-token"

def test_load_session_headers_no_arg_multiple_accounts_raises():
    """アカウント指定なしで複数アカウントが登録されている場合はエラーになること"""
    from hw_genie.core.client import AccountAmbiguityError

    SessionManager.repo.save_data("Alice", {"headers": {"x-auth-token": "alice-token"}, "player": {"id": "a1", "name": "Alice"}})
    SessionManager.repo.save_data("Bob", {"headers": {"x-auth-token": "bob-token"}, "player": {"id": "b1", "name": "Bob"}})

    with pytest.raises(AccountAmbiguityError):
        load_session_headers()

def test_load_session_headers_unknown_account_returns_none():
    """指定したアカウントが DB にない場合は None を返すこと"""
    headers = load_session_headers("Unknown")
    assert headers is None

def test_load_session_headers_from_db():
    """DBにデータがある場合、読み込めること"""
    data = {"headers": {"x-auth-token": "your-db-token"}, "player": {"id": "dbuser_id", "name": "dbuser"}}
    SessionManager.repo.save_data("dbuser", data)

    headers = load_session_headers("dbuser")
    assert headers["x-auth-token"] == "your-db-token"

def test_list_accounts_registration_order():
    """list_accounts は登録順（id 順）を返し、アルファベット順にソートしない。"""
    for alias in ("zulu", "alpha", "mike"):
        SessionManager.repo.save_data(alias, {"headers": {"x-auth-token": "t"}, "player": {"id": f"{alias}_id", "name": alias}})
    assert SessionManager.list_accounts() == ["zulu", "alpha", "mike"]


def test_resolve_account_no_accounts_raises_not_found():
    """DB空の場合は AccountNotFoundError になる。"""
    from hw_genie.core.client import resolve_account, AccountNotFoundError

    with pytest.raises(AccountNotFoundError):
        resolve_account(None)


def test_ensure_session_raises_session_not_found(monkeypatch):
    """ヘッダーが無い場合は SessionNotFoundError になる（終了処理は main() 側）。"""
    from hw_genie.core.client import SessionNotFoundError
    from hw_genie.main import _ensure_session

    monkeypatch.setattr("hw_genie.main._load_session_headers", lambda account: None)

    with pytest.raises(SessionNotFoundError, match="Session not found for account 'Alice'"):
        _ensure_session(SimpleNamespace(account=None), account="Alice")


def test_session_not_found_helpers_cover_distinct_recovery_paths():
    from hw_genie.core.client import (
        session_not_found_curl_message,
        session_not_found_message,
    )

    assert session_not_found_message("Alice") == (
        "Session not found for account 'Alice'. "
        "Re-sync via auth-server/curl, then retry."
    )
    assert session_not_found_curl_message("Alice") == (
        "Session not found for account 'Alice'. "
        "Please provide a valid curl with --curl."
    )


def test_main_missing_session_exits_1_to_stderr(capsys):
    """main() は SessionNotFoundError を終了コード1+stderrへ変換する（stdoutを汚染しない）。"""
    from hw_genie.main import main

    SessionManager.repo.save_data("Alice", {"player": {"id": "a1", "name": "Alice"}})

    with pytest.raises(SystemExit) as exc:
        main(["arena", "-a", "Alice", "status"])
    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert "Session not found for account 'Alice'" in captured.err
    assert "Unexpected Error" not in captured.err
    assert "Session not found" not in captured.out


def test_challenge_client_raises_session_not_found(monkeypatch):
    """ヘッダーが無い場合は SessionNotFoundError になる（終了処理は main() 側）。"""
    from hw_genie.core.client import SessionNotFoundError
    from hw_genie.main import _challenge_client

    monkeypatch.setattr("hw_genie.main._load_session_headers", lambda account: None)

    with pytest.raises(SessionNotFoundError, match="Session not found for account 'Alice'"):
        _challenge_client("Alice")


def test_cmd_chat_missing_session_raises_session_not_found():
    """cmd_chat はセッション欠落時に SessionNotFoundError を送出する。"""
    from hw_genie.core.client import SessionNotFoundError
    from hw_genie.main import cmd_chat

    SessionManager.repo.save_data("Alice", {"player": {"id": "a1", "name": "Alice"}})

    with pytest.raises(SessionNotFoundError, match="Session not found for account 'Alice'"):
        cmd_chat(SimpleNamespace(account="Alice"))


def test_require_registered_account_raises_when_unregistered(monkeypatch):
    """DB行が無い場合は AccountNotFoundError になる（終了処理は main() 側）。"""
    from hw_genie.core.client import AccountNotFoundError
    from hw_genie.main import _require_registered_account

    monkeypatch.setattr(
        SessionManager, "load", classmethod(lambda cls, account: None)
    )

    with pytest.raises(AccountNotFoundError, match="not registered in the database"):
        _require_registered_account("Ghost")
