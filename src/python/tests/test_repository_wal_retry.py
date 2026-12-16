"""リポジトリ書き込み・読み取りの一時エラー再試行テスト。"""

import pytest

from hw_genie.core import repository as repo_module
from hw_genie.core.database import Account, get_session_local


def test_update_config_retries_wal_contention(monkeypatch, mock_sleep):
    """update_config は WAL 競合の commit 失敗を再試行して成功する。"""
    attempts = {"n": 0}
    real_sm = get_session_local()

    class FlakyFactory:
        def __call__(self, *args, **kwargs):
            session = real_sm()
            orig_commit = session.commit

            def commit():
                if attempts["n"] == 0:
                    attempts["n"] += 1
                    raise ValueError("wal_insert_begin failed")
                return orig_commit()

            session.commit = commit
            return session

    monkeypatch.setattr(repo_module, "get_write_session_local", lambda: FlakyFactory())

    repo_module.SessionRepository().update_config(
        "wal_retry_alias", {"player": {"id": "player-1", "name": "RetryTest"}}
    )

    assert attempts["n"] == 1
    with get_session_local()() as db:
        rec = db.query(Account).filter(Account.alias == "wal_retry_alias").first()
        assert rec is not None
        assert rec.player_name == "RetryTest"


def test_update_config_raises_when_wal_contention_persists(monkeypatch, mock_sleep):
    """WAL 競合が解消しなければ最後に例外を再送出する。"""
    real_sm = get_session_local()

    class FlakyFactory:
        def __call__(self, *args, **kwargs):
            session = real_sm()

            def commit():
                raise ValueError("wal_insert_begin failed")

            session.commit = commit
            return session

    monkeypatch.setattr(repo_module, "get_write_session_local", lambda: FlakyFactory())

    with pytest.raises(ValueError, match="wal_insert_begin failed"):
        repo_module.SessionRepository().update_config(
            "wal_retry_alias", {"player": {"id": "player-2", "name": "Fail"}}
        )
    # attempts=5 のうち 4 回バックオフ待ちする
    assert mock_sleep.call_count == 4


def test_update_config_retries_sync_transport_error(monkeypatch, mock_sleep):
    """Turso Sync の一時的なネットワークエラーでも再試行して成功する。"""
    attempts = {"n": 0}
    real_sm = get_session_local()

    class FlakyFactory:
        def __call__(self, *args, **kwargs):
            session = real_sm()
            orig_commit = session.commit

            def commit():
                if attempts["n"] == 0:
                    attempts["n"] += 1
                    raise RuntimeError(
                        "sync engine operation failed: database sync engine "
                        "error: network error: [Errno 61] Connection refused"
                    )
                return orig_commit()

            session.commit = commit
            return session

    monkeypatch.setattr(repo_module, "get_write_session_local", lambda: FlakyFactory())

    repo_module.SessionRepository().update_config(
        "sync_retry_alias", {"player": {"id": "player-3", "name": "SyncRetry"}}
    )

    assert attempts["n"] == 1
    with get_session_local()() as db:
        rec = db.query(Account).filter(Account.alias == "sync_retry_alias").first()
        assert rec is not None
        assert rec.player_name == "SyncRetry"


def test_update_config_does_not_retry_validation_error(monkeypatch, mock_sleep):
    """非一時的エラー（バリデーション失敗）は再試行しない。"""
    real_sm = get_session_local()

    class ValidationErrorFactory:
        def __call__(self, *args, **kwargs):
            session = real_sm()

            def commit():
                raise ValueError("player_id is required for new account alias")

            session.commit = commit
            return session

    monkeypatch.setattr(
        repo_module, "get_write_session_local", lambda: ValidationErrorFactory()
    )

    with pytest.raises(ValueError, match="player_id is required"):
        repo_module.SessionRepository().update_config(
            "no_retry_alias", {"player": {"name": "NoId"}}
        )
    assert mock_sleep.call_count == 0


def test_list_accounts_retries_sync_transport_error(monkeypatch, mock_sleep):
    """READ パスも一時的な Sync 通信エラーで再試行して成功する。"""
    attempts = {"n": 0}
    real_sm = get_session_local()

    class FlakyFactory:
        def __call__(self, *args, **kwargs):
            session = real_sm()
            orig_execute = session.execute

            def execute(*a, **kw):
                if attempts["n"] == 0:
                    attempts["n"] += 1
                    raise RuntimeError("network error: timed out")
                return orig_execute(*a, **kw)

            session.execute = execute
            return session

    monkeypatch.setattr(repo_module, "get_session_local", lambda: FlakyFactory())

    result = repo_module.SessionRepository().list_accounts()

    assert attempts["n"] == 1
    assert isinstance(result, list)


def test_get_data_retries_wal_contention(monkeypatch, mock_sleep):
    """READ パス（get_data）も WAL 競合で再試行して成功する。"""
    attempts = {"n": 0}
    real_sm = get_session_local()

    class FlakyFactory:
        def __call__(self, *args, **kwargs):
            session = real_sm()
            orig_execute = session.execute

            def execute(*a, **kw):
                if attempts["n"] == 0:
                    attempts["n"] += 1
                    raise ValueError("database is locked")
                return orig_execute(*a, **kw)

            session.execute = execute
            return session

    monkeypatch.setattr(repo_module, "get_session_local", lambda: FlakyFactory())

    repo_module.SessionRepository().get_data("some_alias")

    assert attempts["n"] == 1


def test_list_accounts_does_not_retry_non_transient_error(monkeypatch, mock_sleep):
    """非一時的な読み取りエラーは再試行せずそのまま送出する。"""
    real_sm = get_session_local()

    class FlakyFactory:
        def __call__(self, *args, **kwargs):
            session = real_sm()

            def execute(*a, **kw):
                raise ValueError("no such table: accounts")

            session.execute = execute
            return session

    monkeypatch.setattr(repo_module, "get_session_local", lambda: FlakyFactory())

    with pytest.raises(ValueError, match="no such table: accounts"):
        repo_module.SessionRepository().list_accounts()
    assert mock_sleep.call_count == 0
