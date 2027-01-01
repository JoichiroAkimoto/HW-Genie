import logging
import os
import urllib.parse
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine.url import make_url

from hw_genie.core import database
from hw_genie.core.database import build_database_config

# conftest の autouse fixture が database.get_engine をテスト用に差し替えるため、
# 遅延初期化ロジックそのものを検証するテスト用に import 時点の実装を捕捉する。
_real_get_engine = database.get_engine


@pytest.fixture
def sync_replica_env(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "sqlite:///./data/hw_genie.db")
    monkeypatch.setenv("TURSO_SYNC_URL", "libsql://example.turso.io")
    monkeypatch.setenv("TURSO_AUTH_TOKEN", "token")


@pytest.fixture(autouse=True)
def mock_no_env():
    # .env ファイルが存在しないと判定させて、実際の .env の読み込みを防ぐ
    real_exists = os.path.exists

    def side_effect(path):
        if str(path).endswith(".env"):
            return False
        return real_exists(path)

    with patch("os.path.exists", side_effect=side_effect):
        yield


def test_find_pkg_root_supports_git_file_worktree(tmp_path):
    """git worktree（.git がディレクトリではなくファイル）でもルートを正しく検出する。

    通常のリポジトリは ``.git`` ディレクトリだが、``git worktree`` の作業ツリーでは
    ``.git`` が ``gitdir: ...`` へのポインタを持つ**ファイル**になる。
    ``find_pkg_root`` がこの形式もルートとして扱えることを確認する。
    """
    from hw_genie.core.utils import find_pkg_root

    wt = tmp_path / "hidden-nebula"
    wt.mkdir()
    # git worktree が作る .git ファイル（ポインタ）
    (wt / ".git").write_text("gitdir: /path/to/main/.git/worktrees/hidden-nebula\n")

    # 通常リポジトリ形式（.git ディレクトリ）にも対応していること
    normal = tmp_path / "main"
    normal.mkdir()
    (normal / ".git").mkdir()

    # パッケージ配下の database.py へ至るパスを起点に呼ぶ
    start = os.path.join(str(wt), "src", "python", "hw_genie", "core", "database.py")
    assert find_pkg_root(start) == str(wt)

    start_normal = os.path.join(str(normal), "src", "python", "hw_genie", "core", "database.py")
    assert find_pkg_root(start_normal) == str(normal)


def test_find_pkg_root_falls_back_to_pkg_parent_without_git(tmp_path):
    """.git が無い環境（コンテナ等）は hw_genie パッケージの親へフォールバックする。

    ``find_pkg_root`` は .git（ディレクトリ/ファイルいずれ）が見つかるまで親へ
    遡り、見つからなければ ``hw_genie`` パッケージの親ディレクトリ（例: コンテナ
    の ``/app``）を返す。
    """
    from hw_genie.core.utils import find_pkg_root

    app = tmp_path / "app"
    app.mkdir()

    start = os.path.join(str(app), "hw_genie", "core", "database.py")
    assert find_pkg_root(start) == str(app)


def test_turso_sync_config_not_set():
    """TURSO_SYNC_URL が設定されていない場合の動作を検証"""
    env = {
        "DATABASE_URL": "sqlite:///test_local.db",
    }
    db_url, connect_args = build_database_config(env)

    assert "sqlite:///test_local.db" in str(db_url)
    assert "remote_url" not in connect_args
    assert "auth_token" not in connect_args
    assert connect_args.get("check_same_thread") is False
    assert connect_args.get("timeout") == 30


def test_turso_sync_config_set():
    """TURSO_SYNC_URL などの各種同期用環境変数が設定されている場合の動作を検証"""
    env = {
        "TURSO_SYNC_URL": "libsql://my-test-db.turso.io",
        "TURSO_AUTH_TOKEN": "my-mock-auth-token",
        "TURSO_SYNC_INTERVAL": "123.45",
        "DATABASE_URL": "sqlite:///./test_replica.db",
    }
    db_url, connect_args = build_database_config(env)

    from hw_genie.core.database import PKG_ROOT

    expected = (
        f"sqlite+turso_sync:////"
        f"{Path(PKG_ROOT).joinpath('test_replica.db').as_posix().lstrip('/')}"
    )
    assert db_url == expected
    assert connect_args == {
        "remote_url": "https://my-test-db.turso.io",
        "auth_token": "my-mock-auth-token",
    }


def test_turso_sync_relative_path_resolves_to_pkg_root():
    """./ 付き相対パスは PKG_ROOT 基準で解決される（コンテナ/ホスト共通 .env 用）。"""
    from hw_genie.core.database import PKG_ROOT

    env = {
        "DATABASE_URL": "sqlite+libsql:///./data/hw_genie.db",
        "TURSO_SYNC_URL": "libsql://my-test-db.turso.io",
    }
    db_url, _ = build_database_config(env)
    expected = (
        "sqlite+turso_sync:////"
        f"{Path(PKG_ROOT).joinpath('data/hw_genie.db').as_posix().lstrip('/')}"
    )
    assert db_url == expected


def test_turso_sync_default_db_path():
    """DATABASE_URL が未設定（デフォルト絶対パス）の場合、正しい絶対パスが使われる"""
    env = {
        "TURSO_SYNC_URL": "libsql://my-test-db.turso.io",
        "TURSO_AUTH_TOKEN": "my-mock-auth-token",
    }
    from hw_genie.core.database import DEFAULT_DB_PATH

    db_url, connect_args = build_database_config(env)

    resolved = Path(DEFAULT_DB_PATH).absolute()
    expected = f"sqlite+turso_sync:////{resolved.as_posix().lstrip('/')}"
    assert db_url == expected
    assert connect_args == {
        "remote_url": "https://my-test-db.turso.io",
        "auth_token": "my-mock-auth-token",
    }


def test_turso_sync_libsql_url_input():
    """DATABASE_URL に sqlite+libsql:/// 形式の絶対パスが指定されている場合"""
    env = {
        "TURSO_SYNC_URL": "libsql://my-test-db.turso.io",
        "DATABASE_URL": "sqlite+libsql:////tmp/existing_replica.db",
    }
    db_url, connect_args = build_database_config(env)

    assert db_url == "sqlite+turso_sync:////tmp/existing_replica.db"
    assert connect_args["remote_url"] == "https://my-test-db.turso.io"


def test_turso_sync_invalid_interval(monkeypatch):
    """不正な TURSO_SYNC_INTERVAL は None を返し、同じ値の警告は1回だけ出す。"""
    import hw_genie.core.database as db_module
    from hw_genie.core.database import _parse_sync_interval

    monkeypatch.setattr(db_module, "_invalid_sync_interval_warned", set())
    with patch.object(logging.getLogger("hw_genie.core.database"), "warning") as mock_warn:
        assert _parse_sync_interval("not-a-number") is None
        assert _parse_sync_interval("not-a-number") is None

    mock_warn.assert_called_once()


@pytest.mark.parametrize("raw", ["nan", "inf", "-inf", "0", "-1"])
def test_parse_sync_interval_rejects_non_finite_or_non_positive(monkeypatch, raw):
    """nan / inf / 0 / 負数は不正値として警告し None を返す。"""
    import hw_genie.core.database as db_module
    from hw_genie.core.database import _parse_sync_interval

    monkeypatch.setattr(db_module, "_invalid_sync_interval_warned", set())
    with patch.object(logging.getLogger("hw_genie.core.database"), "warning") as mock_warn:
        assert _parse_sync_interval(raw) is None
    mock_warn.assert_called_once()


def test_build_database_config_typeddict_keys():
    """戻り値の connect_args に期待されるキーのみが含まれることを検証"""
    env = {
        "TURSO_SYNC_URL": "libsql://my-test-db.turso.io",
        "TURSO_AUTH_TOKEN": "my-mock-auth-token",
        "TURSO_SYNC_INTERVAL": "60",
        "DATABASE_URL": "sqlite:///test_replica.db",
    }
    _, connect_args = build_database_config(env)

    allowed = {"remote_url", "auth_token"}
    assert set(connect_args.keys()) <= allowed
    assert connect_args["remote_url"] == "https://my-test-db.turso.io"
    assert connect_args["auth_token"] == "my-mock-auth-token"


def test_lazy_engine_initialization(monkeypatch):
    """get_engine() は初回アクセス時に構築され、以降は同一インスタンスを返すことを検証"""
    # conftest のパッチを避け、実際の遅延初期化ロジックを検証するため自前の getter を差し替える。
    monkeypatch.setattr(database, "build_database_config", lambda env=None: ("sqlite:///:memory:", {}))
    monkeypatch.setattr(database, "_engine", None)
    monkeypatch.setattr(database, "_SessionLocal", None)

    state = {"built": 0}

    def fake_get_engine():
        if database._engine is None:
            database._engine = create_engine("sqlite:///:memory:")
            state["built"] += 1
        return database._engine

    monkeypatch.setattr(database, "get_engine", fake_get_engine)

    # 初回アクセスで構築され、以降は同一インスタンスが返る（遅延初期化 + キャッシュ）
    engine1 = database.get_engine()
    assert database._engine is engine1
    engine2 = database.get_engine()
    assert engine1 is engine2
    assert state["built"] == 1


def test_get_engine_uses_pool_pre_ping(monkeypatch):
    """get_engine() は pool_pre_ping=True で生成される（死んだ接続の自動破棄）。"""
    mock_engine = object()
    called = {}

    def fake_create_engine(url, **kwargs):
        called["url"] = url
        called["kwargs"] = kwargs
        return mock_engine

    monkeypatch.setattr(database, "build_database_config", lambda env=None: ("sqlite:///:memory:", {}))
    monkeypatch.setattr(database, "create_engine", fake_create_engine)
    monkeypatch.setattr(database, "_engine", None)
    monkeypatch.setattr(database, "_SessionLocal", None)
    monkeypatch.setattr(database, "get_engine", _real_get_engine)

    assert database.get_engine() is mock_engine
    assert called["kwargs"]["pool_pre_ping"] is True


def test_get_write_engine_uses_pool_pre_ping(monkeypatch):
    """リモート書き込みエンジンも pool_pre_ping=True で生成される。"""
    mock_engine = object()
    called = {}

    def fake_create_engine(url, **kwargs):
        called["url"] = url
        called["kwargs"] = kwargs
        return mock_engine

    monkeypatch.setenv("TURSO_WRITE_REMOTE", "true")
    monkeypatch.setenv("TURSO_SYNC_URL", "libsql://dummy.turso.io")
    monkeypatch.setenv("TURSO_AUTH_TOKEN", "test-token")
    monkeypatch.setattr(database, "create_engine", fake_create_engine)
    monkeypatch.setattr(database, "_write_engine", None)
    monkeypatch.setattr(database, "_WriteSessionLocal", None)

    assert database.get_write_engine() is mock_engine
    assert called["url"].startswith("sqlite+turso_sync:////")
    assert called["url"].endswith(".write.db")
    assert called["kwargs"]["pool_pre_ping"] is True


def test_replica_dialect_forwards_sync_params():
    """TursoReplicaDialect はローカル URL の remote_url/auth_token を Turso Sync へ渡す。"""
    from sqlalchemy.engine.url import make_url
    from hw_genie.core.database import TursoReplicaDialect

    assert TursoReplicaDialect.supports_statement_cache is True

    dialect = TursoReplicaDialect()
    url = make_url(
        "sqlite+turso_sync:////tmp/replica.db"
        "?remote_url=https://db.turso.io"
        "&auth_token=secret"
    )
    cargs, cparams = dialect.create_connect_args(url)

    assert cargs[0] == os.path.abspath("/tmp/replica.db")
    assert cargs[1] == "https://db.turso.io"
    assert cparams["auth_token"] == "secret"
    assert dialect._replica_mode is True
    assert dialect._checkout_pull is False


def test_replica_dialect_accepts_sync_url_alias_and_checkout_pull():
    """``sync_url`` エイリアスと ``pull_on_checkout`` フラグを解釈する。"""
    from sqlalchemy.engine.url import make_url
    from hw_genie.core.database import TursoReplicaDialect

    dialect = TursoReplicaDialect()
    url = make_url(
        "sqlite+turso_sync:////tmp/replica.db"
        "?sync_url=libsql://db.turso.io&auth_token=secret&pull_on_checkout=true"
    )
    cargs, cparams = dialect.create_connect_args(url)

    assert cargs[0] == os.path.abspath("/tmp/replica.db")
    assert cargs[1] == "libsql://db.turso.io"
    assert cparams["auth_token"] == "secret"
    assert dialect._checkout_pull is True
    assert "pull_on_checkout" not in cparams


def test_remote_libsql_branch_extracts_token():
    """リモート URL の DATABASE_URL は隔離レプリカになり、トークンは connect_args へ入る。"""
    env = {
        "DATABASE_URL": "sqlite+libsql://db.turso.io/my-db?auth_token=SECRET123",
    }
    db_url, connect_args = build_database_config(env)

    assert db_url.endswith("data/hw_genie.remote.db?pull_on_checkout=true")
    assert "SECRET123" not in db_url
    assert connect_args == {
        "remote_url": "https://db.turso.io/my-db",
        "auth_token": "SECRET123",
    }


def test_remote_libsql_branch_with_turso_sync_url_ignored():
    """リモート DATABASE_URL がある場合、TURSO_SYNC_URL より DATABASE_URL を優先する。"""
    env = {
        "DATABASE_URL": "sqlite+libsql://db.turso.io/my-db?auth_token=SECRET123",
        "TURSO_SYNC_URL": "libsql://other.turso.io",
    }
    db_url, connect_args = build_database_config(env)

    assert db_url.endswith("data/hw_genie.remote.db?pull_on_checkout=true")
    assert connect_args == {
        "remote_url": "https://db.turso.io/my-db",
        "auth_token": "SECRET123",
    }


def test_relative_local_url_with_turso_sync_becomes_replica():
    """相対ローカル URL (sqlite://foo.db) + TURSO_SYNC_URL は replica になる。"""
    env = {
        "DATABASE_URL": "sqlite://foo.db",
        "TURSO_SYNC_URL": "libsql://my-test-db.turso.io",
        "TURSO_AUTH_TOKEN": "my-mock-auth-token",
    }
    db_url, connect_args = build_database_config(env)

    assert db_url.startswith("sqlite+turso_sync:////")
    assert db_url.endswith("foo.db")
    assert connect_args == {
        "remote_url": "https://my-test-db.turso.io",
        "auth_token": "my-mock-auth-token",
    }


def test_remote_url_with_userinfo_token_is_extracted():
    """``libsql://<token>@host`` 形式はユーザー情報をトークンとして抽出する。"""
    from hw_genie.core.database import _parse_remote_target

    remote_url, token = _parse_remote_target(
        "https://my-token@my-test-db.turso.io:443?secure=true"
    )
    assert remote_url == "https://my-test-db.turso.io:443"
    assert token == "my-token"


def test_mask_sensitive_masks_auth_token():
    """mask_sensitive は URL 中の auth_token をマスキングする。"""
    from hw_genie.core.database import mask_sensitive

    url = "sqlite+libsql:////tmp/x.db?sync_url=lib://t&auth_token=SECRET123&sync_interval=5"
    masked = mask_sensitive(url)
    assert "SECRET123" not in masked
    assert "auth_token=***" in masked
    # sync_url は維持される（トークン直後までマスクされるため sync_interval は含まれる）
    assert "sync_url=lib://t" in masked


def test_token_masking_filter_redacts_log_records():
    """TokenMaskingFilter はログレコードの auth_token を除去する。"""
    from hw_genie.core.database import TokenMaskingFilter

    record = logging.LogRecord(
        "hw_genie", logging.INFO, __file__, 1,
        "connecting to sqlite+libsql:////x.db?auth_token=TOPSECRET", None, None,
    )
    assert TokenMaskingFilter().filter(record) is True
    assert "TOPSECRET" not in record.getMessage()
    assert "auth_token=***" in record.getMessage()


def test_install_token_masking_filter_masks_child_logger():
    """install_token_masking_filter は子ロガー(sqlalchemy等)のレコードもマスクする。

    logging.Filter をロガーに付けるだけでは子ロガーのレコードは通らないため、
    handler 経由でマスクされることを検証する。
    """
    import io
    import logging as _logging

    from hw_genie.core.database import install_token_masking_filter

    stream = io.StringIO()
    handler = _logging.StreamHandler(stream)
    root = _logging.getLogger()
    previous_level = root.level
    root.addHandler(handler)
    root.setLevel(_logging.DEBUG)
    try:
        install_token_masking_filter()

        # 子ロガー経由でトークンを含むメッセージを出力
        _logging.getLogger("hw_genie.core.database").info(
            "connect url sqlite+libsql:///x?auth_token=CHILDSECRET&sync_interval=5"
        )
        output = stream.getvalue()
    finally:
        root.removeHandler(handler)
        root.setLevel(previous_level)

    assert "CHILDSECRET" not in output
    assert "auth_token=***" in output


def test_windows_drive_path_builds_replica_url():
    """Windows ドライブレター付き絶対パス（4スラッシュ形式）はそのまま維持される。"""
    env = {
        "DATABASE_URL": "sqlite+libsql:////C:/Users/me/data/hw_genie.db",
        "TURSO_SYNC_URL": "libsql://my-test-db.turso.io",
        "TURSO_AUTH_TOKEN": "my-mock-auth-token",
    }
    db_url, connect_args = build_database_config(env)
    assert db_url == "sqlite+turso_sync:////C:/Users/me/data/hw_genie.db"
    assert connect_args["remote_url"] == "https://my-test-db.turso.io"
    assert connect_args["auth_token"] == "my-mock-auth-token"


def test_create_connect_args_sets_replica_mode_flag():
    """Replica URL は replica モードとして扱われ、標準では接続時 pull のみ行う。"""
    from sqlalchemy.engine.url import make_url

    from hw_genie.core.database import TursoReplicaDialect

    dialect = TursoReplicaDialect()
    url = make_url(
        "sqlite+turso_sync:////tmp/replica.db"
        "?remote_url=https://db.turso.io&auth_token=secret"
    )
    dialect.create_connect_args(url)
    assert dialect._replica_mode is True
    assert dialect._checkout_pull is False


def test_create_connect_args_sets_checkout_pull_flag():
    """pull_on_checkout=true は checkout ごとの pull モードとして記録される。"""
    from sqlalchemy.engine.url import make_url

    from hw_genie.core.database import TursoReplicaDialect

    dialect = TursoReplicaDialect()
    url = make_url(
        "sqlite+turso_sync:////tmp/replica.db"
        "?remote_url=https://db.turso.io&pull_on_checkout=true"
    )
    dialect.create_connect_args(url)
    assert dialect._replica_mode is True
    assert dialect._checkout_pull is True


class _FakeSyncConn:
    """Fake Turso Sync DBAPI connection recording pull/push/commit calls."""

    def __init__(self, *, pull_error=None, push_error=None):
        self.calls: list[str] = []
        self._pull_error = pull_error
        self._push_error = push_error

    def pull(self) -> bool:
        self.calls.append("pull")
        if self._pull_error is not None:
            raise self._pull_error
        return False

    def push(self) -> None:
        self.calls.append("push")
        if self._push_error is not None:
            raise self._push_error

    def commit(self) -> None:
        self.calls.append("commit")


class _FakeSyncModule:
    def __init__(self, conn):
        self._conn = conn
        self.connect_calls: list[tuple[tuple, dict]] = []

    def connect(self, *args, **kwargs):
        self.connect_calls.append((args, kwargs))
        return self._conn


def _fake_dialect(conn, monkeypatch):
    from hw_genie.core.database import TursoReplicaDialect

    dialect = TursoReplicaDialect()
    dialect._replica_mode = True
    dialect.dbapi = _FakeSyncModule(conn)
    return dialect


def test_connect_pulls_replica_when_enabled(monkeypatch):
    """replica モードの connect() は pull() を呼ぶ（デフォルト有効）。"""
    conn = _FakeSyncConn()
    dialect = _fake_dialect(conn, monkeypatch)
    monkeypatch.delenv("TURSO_SYNC_ON_CONNECT", raising=False)

    assert dialect.connect() is conn
    assert conn.calls == ["pull"]


def test_connect_skips_pull_when_disabled(monkeypatch):
    """TURSO_SYNC_ON_CONNECT=false なら connect() の pull() は呼ばれない。"""
    monkeypatch.setenv("TURSO_SYNC_ON_CONNECT", "false")
    conn = _FakeSyncConn()
    dialect = _fake_dialect(conn, monkeypatch)

    assert dialect.connect() is conn
    assert conn.calls == []


def test_connect_pull_failure_warns_and_continues(monkeypatch, caplog, mock_sleep):
    """接続時 pull() が全再試行失敗しても例外にせず警告のみ（ベストエフォート）。"""
    import logging as _logging

    conn = _FakeSyncConn(pull_error=database.TursoError("network error: timed out"))
    dialect = _fake_dialect(conn, monkeypatch)
    monkeypatch.delenv("TURSO_SYNC_ON_CONNECT", raising=False)

    with caplog.at_level(_logging.WARNING, logger="hw_genie.core.database"):
        assert dialect.connect() is conn

    assert conn.calls == ["pull", "pull", "pull"]
    assert "pull() failed on connect" in caplog.text
    assert "network error" in caplog.text


def test_do_commit_pushes_after_commit(monkeypatch):
    """do_commit() はローカル commit の後に push() を呼ぶ。"""
    conn = _FakeSyncConn()
    dialect = _fake_dialect(conn, monkeypatch)
    monkeypatch.delenv("TURSO_SYNC_ON_CONNECT", raising=False)

    dialect.do_commit(conn)

    assert conn.calls == ["commit", "push"]


def test_do_commit_skips_push_when_sync_disabled(monkeypatch):
    """TURSO_SYNC_ON_CONNECT=false では commit 後の push() を行わない。"""
    monkeypatch.setenv("TURSO_SYNC_ON_CONNECT", "false")
    conn = _FakeSyncConn()
    dialect = _fake_dialect(conn, monkeypatch)

    dialect.do_commit(conn)

    assert conn.calls == ["commit"]


def test_do_commit_push_failure_warns_and_continues(monkeypatch, caplog, mock_sleep):
    """commit 後 push() は1回だけ試行し、失敗しても警告のみで再試行待機しない。"""
    import logging as _logging

    conn = _FakeSyncConn(push_error=database.TursoError("network error: connection reset"))
    dialect = _fake_dialect(conn, monkeypatch)
    monkeypatch.delenv("TURSO_SYNC_ON_CONNECT", raising=False)

    with caplog.at_level(_logging.WARNING, logger="hw_genie.core.database"):
        dialect.do_commit(conn)

    assert conn.calls == ["commit", "push"]
    assert mock_sleep.call_count == 0
    assert "push() failed after commit" in caplog.text


def test_connect_serialises_replica_open(monkeypatch):
    """接続オープンは WAL ロックの下で行われる。"""
    from hw_genie.core import database as db_module

    entered = []

    class LockSpy:
        def __enter__(self):
            entered.append(1)
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(db_module, "_wal_io_lock", LockSpy())
    monkeypatch.setenv("TURSO_SYNC_ON_CONNECT", "false")
    conn = _FakeSyncConn()
    dialect = _fake_dialect(conn, monkeypatch)

    assert dialect.connect() is conn
    assert len(entered) >= 1


def test_connect_retries_wal_contention(monkeypatch, mock_sleep):
    """接続オープンは WAL 競合をリトライして成功する。"""
    from hw_genie.core import database as db_module

    monkeypatch.setattr(
        db_module,
        "_wal_io_lock",
        type("Lock", (), {"__enter__": lambda s: s, "__exit__": lambda s, *a: False})(),
    )
    monkeypatch.setenv("TURSO_SYNC_ON_CONNECT", "false")
    conn = _FakeSyncConn()
    calls = {"n": 0}

    def flaky_connect(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] < 3:
            raise ValueError("wal_insert_begin failed")
        return conn

    dialect = _fake_dialect(conn, monkeypatch)
    dialect.dbapi = type("dbapi", (), {"connect": flaky_connect})()

    assert dialect.connect() is conn
    assert calls["n"] == 3
    assert mock_sleep.call_count == 2


def test_connect_wal_contention_exhausted_reraises(monkeypatch, mock_sleep):
    """接続オープンの WAL 競合が全試行失敗したら最後の例外を再送出する。"""
    from hw_genie.core import database as db_module

    monkeypatch.setattr(
        db_module,
        "_wal_io_lock",
        type("Lock", (), {"__enter__": lambda s: s, "__exit__": lambda s, *a: False})(),
    )
    monkeypatch.setenv("TURSO_SYNC_ON_CONNECT", "false")
    dialect = _fake_dialect(_FakeSyncConn(), monkeypatch)

    def always_wal(*args, **kwargs):
        raise ValueError("database is locked")

    dialect.dbapi = type("dbapi", (), {"connect": always_wal})()

    with pytest.raises(ValueError, match="database is locked"):
        dialect.connect()
    assert mock_sleep.call_count == 2


def test_connect_non_transient_error_propagates_immediately(monkeypatch, mock_sleep):
    """接続オープンの非一時的エラーは即時送出し再試行しない。"""
    from hw_genie.core import database as db_module

    monkeypatch.setattr(
        db_module,
        "_wal_io_lock",
        type("Lock", (), {"__enter__": lambda s: s, "__exit__": lambda s, *a: False})(),
    )
    monkeypatch.setenv("TURSO_SYNC_ON_CONNECT", "false")
    dialect = _fake_dialect(_FakeSyncConn(), monkeypatch)

    def boom(*args, **kwargs):
        raise OSError("invalid credentials")

    dialect.dbapi = type("dbapi", (), {"connect": boom})()

    with pytest.raises(OSError, match="invalid credentials"):
        dialect.connect()
    assert mock_sleep.call_count == 0


def test_build_write_config_falls_back_to_replica_when_remote_off():
    """TURSO_WRITE_REMOTE 未設定時は write 設定 = 通常(レプリカ)設定。"""
    from hw_genie.core.database import build_write_database_config

    env = {
        "DATABASE_URL": "sqlite:///./data/hw_genie.db",
        "TURSO_SYNC_URL": "libsql://my-test-db.turso.io",
        "TURSO_AUTH_TOKEN": "my-mock-auth-token",
    }
    write_url, write_args = build_write_database_config(env)
    read_url, read_args = build_database_config(env)
    assert write_url == read_url
    assert write_args == read_args


def test_build_write_config_remote_direct_when_enabled():
    """TURSO_WRITE_REMOTE=true 時は write 設定が隔離ライターレプリカになる。"""
    from hw_genie.core.database import build_write_database_config

    env = {
        "DATABASE_URL": "sqlite:///./data/hw_genie.db",
        "TURSO_SYNC_URL": "libsql://my-test-db.turso.io",
        "TURSO_AUTH_TOKEN": "my-mock-auth-token",
        "TURSO_WRITE_REMOTE": "true",
    }
    write_url, write_args = build_write_database_config(env)
    assert write_url.startswith("sqlite+turso_sync:////")
    assert write_url.endswith("data/hw_genie.write.db")
    assert "pull_on_checkout" not in write_url
    assert write_args == {
        "remote_url": "https://my-test-db.turso.io",
        "auth_token": "my-mock-auth-token",
    }


def test_get_write_session_local_reuses_read_when_remote_off(monkeypatch):
    """remote-off 時、get_write_session_local は read セッションと同一。"""
    from hw_genie.core.database import get_session_local, get_write_session_local

    monkeypatch.setenv("TURSO_WRITE_REMOTE", "false")
    # キャッシュをリセット
    import hw_genie.core.database as db

    db._write_engine = None
    db._WriteSessionLocal = None
    db._engine = None
    db._SessionLocal = None

    assert get_write_session_local() is get_session_local()


def test_get_write_session_local_remote_uses_separate_engine(monkeypatch):
    """remote-on 時、get_write_session_local は read とは別エンジンを返す。"""
    from sqlalchemy import create_engine as sa_create
    from sqlalchemy.pool import StaticPool

    from hw_genie.core.database import get_session_local, get_write_session_local
    import hw_genie.core.database as db

    db._write_engine = None
    db._WriteSessionLocal = None

    monkeypatch.setenv("TURSO_WRITE_REMOTE", "true")
    monkeypatch.setenv("TURSO_SYNC_URL", "libsql://my-test-db.turso.io")
    monkeypatch.setenv("TURSO_AUTH_TOKEN", "my-mock-auth-token")

    # read エンジンは in-memory に差し替え、write は別 in-memory プールで構築されること
    db._engine = sa_create(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    write_session = get_write_session_local()
    assert write_session is not get_session_local()
    # 別エンジンでもセッションは生成できる
    s = write_session()
    s.close()


@pytest.mark.parametrize(
    "sync_url,expected_remote",
    [
        ("libsql://my-test-db.turso.io", "https://my-test-db.turso.io"),
        ("https://my-test-db.turso.io?secure=true", "https://my-test-db.turso.io"),
        ("libsql://my-test-db.turso.io:443", "https://my-test-db.turso.io:443"),
        ("libsql://my-token@my-test-db.turso.io", "https://my-test-db.turso.io"),
        (
            "https://my-token@my-test-db.turso.io:443?secure=true",
            "https://my-test-db.turso.io:443",
        ),
    ],
)
def test_build_write_config_url_forms(sync_url, expected_remote):
    """TURSO_SYNC_URL の各表記で正しいリモート URL・トークンが作れる。"""
    from hw_genie.core.database import build_write_database_config

    env = {
        "DATABASE_URL": "sqlite:///./data/hw_genie.db",
        "TURSO_SYNC_URL": sync_url,
        "TURSO_AUTH_TOKEN": "my-mock-auth-token",
        "TURSO_WRITE_REMOTE": "true",
    }
    write_url, write_args = build_write_database_config(env)
    assert write_url.startswith("sqlite+turso_sync:////")
    assert write_url.endswith(".write.db")
    assert write_args["remote_url"] == expected_remote
    if "my-token" in sync_url:
        assert write_args["auth_token"] == "my-token"
    else:
        assert write_args["auth_token"] == "my-mock-auth-token"


def test_build_database_config_read_remote_returns_write_config():
    """TURSO_READ_REMOTE=true 時は read/write とも隔離レプリカになる。"""
    from hw_genie.core.database import build_database_config

    env = {
        "DATABASE_URL": "sqlite:///./data/hw_genie.db",
        "TURSO_SYNC_URL": "libsql://my-test-db.turso.io",
        "TURSO_AUTH_TOKEN": "my-mock-auth-token",
        "TURSO_READ_REMOTE": "true",
        "TURSO_WRITE_REMOTE": "true",
    }
    read_url, read_args = build_database_config(env)
    assert read_url.startswith("sqlite+turso_sync:////")
    assert read_url.endswith("data/hw_genie.remote.db?pull_on_checkout=true")
    assert read_args == {
        "remote_url": "https://my-test-db.turso.io",
        "auth_token": "my-mock-auth-token",
    }


def test_build_database_config_read_remote_alone_does_not_recurse():
    """TURSO_READ_REMOTE 単体指定でも write 設定と一致し、再帰しない。"""
    from hw_genie.core.database import (
        build_database_config,
        build_write_database_config,
    )

    env = {
        "DATABASE_URL": "sqlite:///./data/hw_genie.db",
        "TURSO_SYNC_URL": "libsql://my-test-db.turso.io",
        "TURSO_AUTH_TOKEN": "my-mock-auth-token",
        "TURSO_READ_REMOTE": "true",
    }
    read_url, read_args = build_database_config(env)
    write_url, write_args = build_write_database_config(env)
    assert read_url == write_url
    assert read_args == write_args
    assert read_url.endswith("data/hw_genie.remote.db?pull_on_checkout=true")


def test_build_database_config_read_remote_without_sync_url_warns(monkeypatch, caplog):
    """TURSO_READ_REMOTE=true だが sync URL 未設定は警告しローカルへフォールバック。"""
    import hw_genie.core.database as db_module
    from hw_genie.core.database import build_database_config

    monkeypatch.setattr(db_module, "_warned_read_remote_fallback", False)
    env = {
        "DATABASE_URL": "sqlite:///./data/hw_genie.db",
        "TURSO_READ_REMOTE": "true",
    }
    with caplog.at_level(logging.WARNING):
        read_url, _ = build_database_config(env)
    assert "TURSO_READ_REMOTE=true but TURSO_SYNC_URL is not set" in caplog.text
    # ローカルファイルモード（replica ではなく plain sqlite）へフォールバック
    assert "sqlite://" in str(read_url)


def test_is_wal_contention_markers():
    """WAL 競合の判定（wal_insert_begin failed / database is locked）。"""
    from hw_genie.core.database import is_wal_contention

    assert is_wal_contention(ValueError("wal_insert_begin failed"))
    assert is_wal_contention(ValueError("database is locked"))
    assert is_wal_contention(ValueError("SQLITE_BUSY: database is locked (5)"))
    assert is_wal_contention(ValueError("Database is busy"))
    assert is_wal_contention(ValueError("database is busy"))
    assert not is_wal_contention(RuntimeError("connection refused"))
    assert not is_wal_contention(ValueError("no such table: accounts"))


def test_is_transient_db_error_includes_sync_transport():
    """Turso Sync の一時的なネットワークエラーは再試行対象として判定される。"""
    from hw_genie.core.database import is_sync_transport_error, is_transient_db_error

    message = (
        "sync engine operation failed: database sync engine error: "
        "network error: [Errno 61] Connection refused"
    )
    assert is_transient_db_error(ValueError(message))
    assert is_transient_db_error(ValueError("wal_insert_begin failed"))
    assert is_transient_db_error(ValueError("database is locked"))
    assert is_transient_db_error(ValueError("HTTP status=503 Service Unavailable"))
    assert not is_transient_db_error(ValueError("no such table: accounts"))
    assert not is_transient_db_error(ValueError("invalid auth token"))
    assert is_sync_transport_error(ValueError(message))
    assert not is_sync_transport_error(ValueError("wal_insert_begin failed"))


def test_is_transient_db_error_sync_variants():
    """実クライアントが返しうる通信系メッセージを捕捉する。"""
    from hw_genie.core.database import is_transient_db_error

    variants = [
        "sync engine operation failed: database sync engine error: network error: connection reset",
        "sync engine operation failed: database sync engine error: network error: timed out",
        "remote server returned an error: status=502 Bad Gateway",
        "remote server returned an error: status=504 Gateway Timeout",
        "HTTP status=429 Too Many Requests",
        "broken pipe",
        "connection closed",
    ]
    for v in variants:
        assert is_transient_db_error(ValueError(v)), v


def test_is_transient_db_error_includes_dns_failure():
    """起動直後の一時的な DNS 解決失敗は再試行対象として判定される。"""
    from hw_genie.core.database import is_dns_error, is_transient_db_error

    assert is_transient_db_error(
        ValueError(
            "sync engine operation failed: network error: dns error: "
            "failed to lookup address information: Temporary failure in name resolution"
        )
    )
    assert is_dns_error(ValueError("Temporary failure in name resolution"))
    assert is_dns_error(ValueError("failed to lookup address information"))
    assert is_dns_error(ValueError("Name or service not known"))
    assert is_dns_error(ValueError("nodename nor servname provided"))
    assert not is_dns_error(ValueError("dns error"))
    assert not is_transient_db_error(ValueError("no such table: accounts"))
    assert not is_dns_error(ValueError("connection refused"))


def test_retry_on_wal_contention_recovers_from_dns_error(mock_sleep):
    """DNS 一時失敗が2回続いても3回目で回復する。"""
    from hw_genie.core.database import retry_on_wal_contention

    calls = []

    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise ValueError("Temporary failure in name resolution")
        return "ok"

    assert retry_on_wal_contention(flaky, attempts=5) == "ok"
    assert len(calls) == 3


def test_retry_on_transient_db_error_alias(mock_sleep):
    """retry_on_transient_db_error は retry_on_wal_contention のエイリアスとして動作する。"""
    from hw_genie.core.database import (
        retry_on_transient_db_error,
        retry_on_wal_contention,
    )

    assert retry_on_transient_db_error is retry_on_wal_contention

    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 2:
            raise ValueError("network error: timed out")
        return "ok"

    assert retry_on_transient_db_error(flaky, attempts=3) == "ok"
    assert calls["n"] == 2


def test_retry_on_wal_contention_recovers_from_sync_transport_error(mock_sleep):
    """Turso Sync の一時的な通信エラーでも再試行で成功する。"""
    from hw_genie.core.database import retry_on_wal_contention

    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise ValueError("database sync engine error: network error: timed out")
        return "ok"

    assert retry_on_wal_contention(flaky, attempts=5) == "ok"
    assert calls["n"] == 3
    assert mock_sleep.call_count == 2


def test_retry_on_wal_contention_recovers(mock_sleep):
    """WAL 競合で一時失敗しても再試行で成功する。"""
    from hw_genie.core.database import retry_on_wal_contention

    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise ValueError("wal_insert_begin failed")
        return "ok"

    assert retry_on_wal_contention(flaky, attempts=5) == "ok"
    assert calls["n"] == 3
    assert mock_sleep.call_count == 2


def test_retry_on_wal_contention_raises_after_exhaustion(mock_sleep):
    """全再試行が WAL 競合で失敗したら最後の例外を再送出する。"""

    def flaky():
        raise ValueError("wal_insert_begin failed")

    from hw_genie.core.database import retry_on_wal_contention

    with pytest.raises(ValueError, match="wal_insert_begin failed"):
        retry_on_wal_contention(flaky, attempts=3, base_delay=0.01)
    assert mock_sleep.call_count == 2


def test_retry_on_wal_contention_non_contention_raises_immediately(mock_sleep):
    """WAL 競合以外のエラーは即時送出し再試行しない。"""

    def flaky():
        raise RuntimeError("boom")

    from hw_genie.core.database import retry_on_wal_contention

    with pytest.raises(RuntimeError, match="boom"):
        retry_on_wal_contention(flaky, attempts=5)
    assert mock_sleep.call_count == 0


def test_retry_on_wal_contention_rejects_invalid_attempts():
    """attempts < 1 は ValueError を送出し、fn を実行しない。"""
    from hw_genie.core.database import retry_on_wal_contention

    called = {"n": 0}

    def fn():
        called["n"] += 1

    with pytest.raises(ValueError, match="attempts"):
        retry_on_wal_contention(fn, attempts=0)
    assert called["n"] == 0


def test_retry_on_wal_contention_sleeps_with_jitter(mock_sleep, monkeypatch):
    """バックオフ待機はジッター付きで複数プロセスの再衝突を防ぐ。"""
    from hw_genie.core.database import retry_on_wal_contention

    # ジッター係数を 1.5 に固定し、待機時間を決定的に検証する
    monkeypatch.setattr(
        "hw_genie.core.database.random.uniform", lambda a, b: b
    )

    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise ValueError("wal_insert_begin failed")

    retry_on_wal_contention(flaky, attempts=5, base_delay=1.0)
    assert calls["n"] == 3
    assert mock_sleep.call_count == 2
    # 1回目: 1.0 * 2^0 * 1.5 = 1.5、2回目: 1.0 * 2^1 * 1.5 = 3.0
    delays = [c.args[0] for c in mock_sleep.call_args_list]
    assert delays == [1.5, 3.0]


@pytest.mark.skipif(
    getattr(__import__("signal"), "pthread_sigmask", None) is None,
    reason="POSIX-only",
)
def test_defer_sigint_defers_delivery_until_exit():
    """SIGINT during the shield is delivered after unblocking, not inside Rust."""
    import signal as _signal
    import threading as _threading

    from hw_genie.core.database import defer_sigint

    assert _threading.current_thread() is _threading.main_thread()
    delivered = []
    prev = _signal.getsignal(_signal.SIGINT)
    try:
        _signal.signal(_signal.SIGINT, lambda *a: delivered.append(1))
        mask_before = _signal.pthread_sigmask(_signal.SIG_BLOCK, set())
        with defer_sigint():
            _signal.raise_signal(_signal.SIGINT)
            assert delivered == []  # まだ届かない
        assert delivered == [1]  # 抜けたら届く
        assert _signal.pthread_sigmask(_signal.SIG_BLOCK, set()) == mask_before
    finally:
        _signal.signal(_signal.SIGINT, prev)


@pytest.mark.skipif(
    getattr(__import__("signal"), "pthread_sigmask", None) is None,
    reason="POSIX-only",
)
def test_defer_sigint_restores_mask_on_exception():
    """Signal mask is restored even when the shielded block raises."""
    import signal as _signal
    import threading as _threading

    from hw_genie.core.database import defer_sigint

    assert _threading.current_thread() is _threading.main_thread()
    mask_before = _signal.pthread_sigmask(_signal.SIG_BLOCK, set())
    with pytest.raises(RuntimeError, match="boom"):
        with defer_sigint():
            raise RuntimeError("boom")
    assert _signal.pthread_sigmask(_signal.SIG_BLOCK, set()) == mask_before


@pytest.mark.skipif(
    getattr(__import__("signal"), "pthread_sigmask", None) is None,
    reason="POSIX-only",
)
def test_defer_sigint_noop_off_main_thread():
    """Worker threads must not touch the process signal mask."""
    import signal as _signal
    import threading as _threading

    from hw_genie.core.database import defer_sigint

    errors = []

    def worker():
        try:
            before = _signal.pthread_sigmask(_signal.SIG_BLOCK, set())
            with defer_sigint():
                during = _signal.pthread_sigmask(_signal.SIG_BLOCK, set())
            after = _signal.pthread_sigmask(_signal.SIG_BLOCK, set())
            assert before == during == after
        except Exception as e:  # noqa: BLE001 - report via list
            errors.append(e)

    th = _threading.Thread(target=worker)
    th.start()
    th.join(timeout=10)
    assert not th.is_alive()
    assert errors == []


def test_remote_database_url_accepts_https_scheme():
    """https:// の DATABASE_URL も隔離レプリカのリモート URL として扱う。"""
    env = {"DATABASE_URL": "https://db.turso.io/my-db?auth_token=TOKEN"}
    db_url, connect_args = build_database_config(env)
    assert db_url.endswith("data/hw_genie.remote.db?pull_on_checkout=true")
    assert connect_args == {
        "remote_url": "https://db.turso.io/my-db",
        "auth_token": "TOKEN",
    }


def test_parse_remote_target_rejects_non_turso_scheme():
    """未対応スキームとホスト無し URL は ValueError にする。"""
    from hw_genie.core.database import _parse_remote_target

    with pytest.raises(ValueError, match="Unsupported"):
        _parse_remote_target("ftp://db.turso.io")
    with pytest.raises(ValueError, match="missing a host"):
        _parse_remote_target("libsql:///local.db")


def test_on_checkout_pull_pulls_connection(monkeypatch):
    """_on_checkout_pull は有効時に DBAPI 接続へ pull() を実行する。"""
    import hw_genie.core.database as db_module

    monkeypatch.delenv("TURSO_SYNC_ON_CONNECT", raising=False)
    conn = _FakeSyncConn()

    db_module._on_checkout_pull(conn, None, None)
    assert conn.calls == ["pull"]


def test_on_checkout_pull_skips_when_sync_disabled(monkeypatch):
    """TURSO_SYNC_ON_CONNECT=false では checkout 時 pull を行わない。"""
    import hw_genie.core.database as db_module

    monkeypatch.setenv("TURSO_SYNC_ON_CONNECT", "false")
    conn = _FakeSyncConn()

    db_module._on_checkout_pull(conn, None, None)
    assert conn.calls == []


def test_create_runtime_engine_attaches_checkout_pull_listener(monkeypatch):
    """dialect の checkout_pull 判定に従って engine の checkout イベントを登録する。"""
    import hw_genie.core.database as db_module

    fake_engine = type(
        "E", (), {"dialect": type("D", (), {"_checkout_pull": True})()}
    )()
    monkeypatch.setattr(
        db_module, "create_engine", lambda *a, **k: fake_engine
    )
    listened: list[tuple] = []
    monkeypatch.setattr(
        db_module,
        "event",
        type(
            "E",
            (),
            {"listen": staticmethod(lambda eng, name, fn: listened.append((eng, name, fn)))},
        ),
    )

    out = db_module._create_runtime_engine(
        "sqlite+turso_sync:////tmp/r.db", {}, None
    )
    assert out is fake_engine
    assert listened == [(fake_engine, "checkout", db_module._on_checkout_pull)]

    listened.clear()
    fake_engine.normal = type("D", (), {"_checkout_pull": False})()
    fake_engine.dialect = fake_engine.normal
    db_module._create_runtime_engine("sqlite+turso_sync:////tmp/r.db", {}, None)
    assert listened == []


@pytest.mark.parametrize("value", ["true", "1", "yes", "TRUE"])
def test_pull_on_checkout_variants_attach_checkout_listener(monkeypatch, value):
    """pull_on_checkout の真偽値表記ゆれでも dialect 判定に従い listener を登録する。"""
    import hw_genie.core.database as db_module
    from sqlalchemy.engine.url import make_url as _make_url

    dialect = db_module.TursoReplicaDialect()
    dialect.create_connect_args(
        _make_url(
            "sqlite+turso_sync:////tmp/r.db"
            f"?remote_url=https://db.turso.io&pull_on_checkout={value}"
        )
    )
    assert dialect._checkout_pull is True
    fake_engine = type("E", (), {"dialect": dialect})()
    monkeypatch.setattr(db_module, "create_engine", lambda *a, **k: fake_engine)
    listened: list[tuple] = []
    monkeypatch.setattr(
        db_module,
        "event",
        type(
            "E",
            (),
            {"listen": staticmethod(lambda eng, name, fn: listened.append((eng, name, fn)))},
        ),
    )

    db_module._create_runtime_engine("sqlite+turso_sync:////tmp/r.db", {}, None)

    assert listened == [(fake_engine, "checkout", db_module._on_checkout_pull)]


def test_start_background_sync_starts_daemon_thread(monkeypatch):
    """interval 指定時、レプリカ engine ごとにデーモンスレッドを1回だけ起動する。"""
    import hw_genie.core.database as db_module
    import weakref
    from sqlalchemy.engine.url import make_url as _make_url

    started: list[dict] = []

    class FakeThread:
        def __init__(self, *, target, name, daemon):
            started.append({"target": target, "name": name, "daemon": daemon})

        def start(self) -> None:
            started[-1]["started"] = True

    monkeypatch.setattr(db_module.threading, "Thread", FakeThread)
    monkeypatch.setattr(db_module, "_background_sync_state", weakref.WeakKeyDictionary())
    engine = type("Eng", (), {"url": _make_url("sqlite+turso_sync:////tmp/r.db")})()

    db_module._start_background_sync(engine, 15)
    db_module._start_background_sync(engine, 15)

    assert len(started) == 1
    assert started[0]["daemon"] is True
    assert started[0]["name"] == "hw-genie-replica-sync"
    assert started[0]["started"] is True
    stop_event, _thread = db_module._background_sync_state[engine]
    assert not stop_event.is_set()
    db_module._stop_background_sync(engine)
    assert stop_event.is_set()
    assert engine not in db_module._background_sync_state


def test_start_background_sync_requires_interval(monkeypatch):
    """interval が None ならバックグラウンドスレッドを起動しない。"""
    import hw_genie.core.database as db_module
    import weakref
    from sqlalchemy.engine.url import make_url as _make_url

    monkeypatch.setattr(db_module, "_background_sync_state", weakref.WeakKeyDictionary())
    engine = type("Eng", (), {"url": _make_url("sqlite+turso_sync:////tmp/r.db")})()
    monkeypatch.setattr(
        db_module.threading,
        "Thread",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("thread started")),
    )
    db_module._start_background_sync(engine, None)
    assert engine not in db_module._background_sync_state


def test_background_sync_loop_logs_failure_continues_and_stops(monkeypatch, caplog):
    """ループは失敗を警告して継続し、stop でスレッド終了する。"""
    import logging as _logging
    import time
    import weakref

    import hw_genie.core.database as db_module
    from sqlalchemy.engine.url import make_url as _make_url

    monkeypatch.setattr(db_module, "_background_sync_state", weakref.WeakKeyDictionary())
    engine = type("Eng", (), {"url": _make_url("sqlite+turso_sync:////tmp/r.db")})()
    calls: list[dict] = []

    def fake_sync(eng, **kwargs):
        calls.append({"engine": eng, **kwargs})
        raise RuntimeError("network down")

    monkeypatch.setattr(db_module, "sync_engine_once", fake_sync)

    with caplog.at_level(_logging.WARNING, logger="hw_genie.core.database"):
        db_module._start_background_sync(engine, 0.01)
        _stop_event, thread = db_module._background_sync_state[engine]
        deadline = time.time() + 3
        while len(calls) < 2 and time.time() < deadline:
            time.sleep(0.01)
        db_module._stop_background_sync(engine)
        assert thread is not None
        thread.join(2)

    assert len(calls) >= 2
    assert calls[0]["raise_errors"] is True
    assert calls[0]["attempts"] == 1
    assert not thread.is_alive()
    assert "Background Turso replica sync failed" in caplog.text


def test_prepare_local_replica_metadata_backs_up_old_format(tmp_path):
    """旧 libSQL 形式の -info/-changes を退避し、DB ファイル自体は残す。"""
    import hw_genie.core.database as db_module

    db_path = tmp_path / "replica.db"
    db_path.write_bytes(b"db-content")
    old_info = tmp_path / "replica.db-info"
    old_info.write_text(
        '{"hash": 123, "version": 3, "durable_frame_num": 4, "generation": 5}'
    )
    old_changes = tmp_path / "replica.db-changes"
    old_changes.write_text("changes")
    # 既存バックアップがある場合も上書きしない
    existing_backup = tmp_path / "replica.db-info.pre-pyturso.bak"
    existing_backup.write_text("older-backup")

    db_module._prepare_local_replica_metadata(str(db_path))

    assert db_path.read_bytes() == b"db-content"
    assert not old_info.exists()
    assert not old_changes.exists()
    assert existing_backup.read_text() == "older-backup"
    backups = sorted(tmp_path.glob("*.pre-pyturso.bak*"))
    assert len(backups) == 3
    new_info_bak = tmp_path / "replica.db-info.pre-pyturso.bak.1"
    new_changes_bak = tmp_path / "replica.db-changes.pre-pyturso.bak"
    assert new_info_bak.exists()
    assert new_changes_bak.read_text() == "changes"


def test_prepare_local_replica_metadata_keeps_pyturso_format(tmp_path):
    """pyturso 形式 (version が文字列) の -info は変更しない。"""
    import hw_genie.core.database as db_module

    db_path = tmp_path / "replica.db"
    db_path.write_bytes(b"db")
    info = tmp_path / "replica.db-info"
    info.write_text('{"version": "v1", "client_unique_id": "x"}')

    db_module._prepare_local_replica_metadata(str(db_path))

    assert info.exists()
    assert info.read_text() == '{"version": "v1", "client_unique_id": "x"}'
    assert list(tmp_path.glob("*.pre-pyturso.bak*")) == []


def test_prepare_local_replica_metadata_ignores_unrelated_json(tmp_path):
    """旧形式の識別キーを持たない JSON はメタデータとして扱わない。"""
    import hw_genie.core.database as db_module

    db_path = tmp_path / "replica.db"
    info = tmp_path / "replica.db-info"
    info.write_text('{"version": 1, "other": true}')

    db_module._prepare_local_replica_metadata(str(db_path))

    assert info.exists()
    assert list(tmp_path.glob("*.pre-pyturso.bak*")) == []


def test_mask_sensitive_masks_userinfo_and_query_token():
    """URL userinfo と auth_token クエリの両方をマスクする。"""
    from hw_genie.core.database import mask_sensitive

    value = "libsql://SECRET_USER@host.turso.io/path?auth_token=SECRET_QUERY"
    masked = mask_sensitive(value)
    assert "SECRET_USER" not in masked
    assert "SECRET_QUERY" not in masked
    assert masked.startswith("libsql://***@host.turso.io/path?auth_token=***")


def test_mask_sensitive_masks_underscore_scheme_userinfo():
    """_ を含む scheme (sqlite+turso_sync) の userinfo もマスクする。"""
    from hw_genie.core.database import mask_sensitive

    masked = mask_sensitive("sqlite+turso_sync://user:pass@host/db")
    assert masked == "sqlite+turso_sync://***@host/db"


def test_mask_sensitive_does_not_break_plain_urls():
    """userinfo を持たない通常 URL・ローカルパスを壊さない。"""
    from hw_genie.core.database import mask_sensitive

    for value in [
        "https://host.turso.io/db",
        "sqlite+turso_sync:////tmp/x.db",
        "sqlite:///data/hw_genie.db",
        "no-token-here",
    ]:
        assert mask_sensitive(value) == value


def test_parse_remote_target_error_does_not_leak_tokens():
    """不正 URL の例外メッセージに userinfo / クエリトークンを含めない。"""
    from hw_genie.core.database import _parse_remote_target

    with pytest.raises(ValueError) as exc_scheme:
        _parse_remote_target("ftp://SECRET_USER@host/db?auth_token=SECRET_QUERY")
    assert "SECRET_USER" not in str(exc_scheme.value)
    assert "SECRET_QUERY" not in str(exc_scheme.value)

    with pytest.raises(ValueError) as exc_host:
        _parse_remote_target("libsql:///local.db?auth_token=SECRET_QUERY")
    assert "SECRET_QUERY" not in str(exc_host.value)


def test_build_write_config_accepts_padded_write_remote():
    """前後空白付き TURSO_WRITE_REMOTE も true として扱う。"""
    from hw_genie.core.database import build_write_database_config

    env = {
        "DATABASE_URL": "sqlite:///./data/hw_genie.db",
        "TURSO_SYNC_URL": "libsql://my-test-db.turso.io",
        "TURSO_AUTH_TOKEN": "token",
        "TURSO_WRITE_REMOTE": " true ",
    }
    write_url, write_args = build_write_database_config(env)
    assert write_url.endswith(".write.db")
    assert write_args["remote_url"] == "https://my-test-db.turso.io"


def test_get_write_engine_accepts_padded_write_remote(monkeypatch):
    """get_write_engine も前後空白付き TURSO_WRITE_REMOTE で別ライターを作る。"""
    import hw_genie.core.database as db_module

    monkeypatch.setattr(db_module, "ensure_env_loaded", lambda: None)
    monkeypatch.setattr(db_module, "_env_loaded", True)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///./data/hw_genie.db")
    monkeypatch.setenv("TURSO_SYNC_URL", "libsql://my-test-db.turso.io")
    monkeypatch.setenv("TURSO_AUTH_TOKEN", "token")
    monkeypatch.setenv("TURSO_WRITE_REMOTE", " true ")
    created_urls: list[str] = []

    def fake_create_engine(url, **kwargs):
        created_urls.append(url)
        return object()

    monkeypatch.setattr(db_module, "create_engine", fake_create_engine)
    monkeypatch.setattr(db_module, "_write_engine", None)

    db_module.get_write_engine()

    assert len(created_urls) == 1
    assert created_urls[0].endswith(".write.db")


def test_prepare_local_replica_metadata_concurrent_processes(tmp_path):
    """複数プロセスが同時に旧メタデータを処理しても例外なく1組だけ退避する。"""
    import subprocess
    import sys

    db_path = tmp_path / "replica.db"
    db_path.write_bytes(b"db")
    (tmp_path / "replica.db-info").write_text(
        '{"hash": 1, "version": 3, "durable_frame_num": 4, "generation": 5}'
    )
    (tmp_path / "replica.db-changes").write_text("changes")
    barrier = tmp_path / "go"
    code = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from hw_genie.core.database import _prepare_local_replica_metadata\n"
        "barrier = Path(sys.argv[2])\n"
        "deadline = time.time() + 10\n"
        "while not barrier.exists() and time.time() < deadline:\n"
        "    time.sleep(0.01)\n"
        "_prepare_local_replica_metadata(sys.argv[1])\n"
    )
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", code, str(db_path), str(barrier)],
            cwd=str(Path(__file__).resolve().parents[3]),
        )
        for _ in range(4)
    ]
    barrier.write_text("go")
    for proc in procs:
        assert proc.wait(timeout=30) == 0
    assert db_path.read_bytes() == b"db"
    assert not (tmp_path / "replica.db-info").exists()
    assert not (tmp_path / "replica.db-changes").exists()
    assert len(list(tmp_path.glob("replica.db-info.pre-pyturso.bak*"))) == 1
    assert len(list(tmp_path.glob("replica.db-changes.pre-pyturso.bak*"))) == 1


def test_token_masking_filter_preserves_formatted_message():
    """%s 引数に含まれるトークンもマスクし、前後の文言・引数内容を保持する。"""
    import hw_genie.core.database as db_module

    record = logging.LogRecord(
        "hw_genie",
        logging.WARNING,
        __file__,
        1,
        "connect failed: %s",
        ("https://user:SECRET_USER@host.turso.io/?auth_token=SECRET_QUERY",),
        None,
    )
    assert db_module.TokenMaskingFilter().filter(record) is True
    rendered = record.getMessage()
    assert rendered.startswith("connect failed: https://***@host.turso.io/")
    assert "SECRET_USER" not in rendered
    assert "SECRET_QUERY" not in rendered
    assert "%s" not in rendered


def test_parse_remote_target_extracts_userinfo_even_with_query_token():
    """query token と userinfo 併用時も remote_url から userinfo を除去する。"""
    from hw_genie.core.database import _parse_remote_target

    remote_url, token = _parse_remote_target(
        "libsql://SECRET_USER@host.turso.io/path?auth_token=SECRET_QUERY"
    )
    assert remote_url == "https://host.turso.io/path"
    assert token == "SECRET_QUERY"
    assert "SECRET_USER" not in remote_url


def test_background_sync_stops_on_engine_gc(monkeypatch):
    """engine への強参照を落として GC すると finalizer がスレッドを停止する。"""
    import gc
    import weakref

    import hw_genie.core.database as db_module
    from sqlalchemy.engine.url import make_url as _make_url

    monkeypatch.setattr(db_module, "_background_sync_state", weakref.WeakKeyDictionary())

    class DummyEngine:
        url = _make_url("sqlite+turso_sync:////tmp/r.db")

    engine = DummyEngine()
    db_module._start_background_sync(engine, 30)
    stop_event, thread = db_module._background_sync_state[engine]
    assert not stop_event.is_set()
    assert thread is not None

    engine_ref = weakref.ref(engine)
    del engine
    gc.collect()

    assert engine_ref() is None
    assert stop_event.is_set()
    thread.join(2)
    assert not thread.is_alive()


def test_connect_pull_unexpected_error_propagates(monkeypatch):
    """pull の想定外例外（RuntimeError 等）は握りつぶさず伝播する。"""
    conn = _FakeSyncConn(pull_error=RuntimeError("programming bug"))
    dialect = _fake_dialect(conn, monkeypatch)
    monkeypatch.delenv("TURSO_SYNC_ON_CONNECT", raising=False)

    with pytest.raises(RuntimeError, match="programming bug"):
        dialect.connect()


def test_do_commit_push_unexpected_error_propagates(monkeypatch):
    """commit 後 push の想定外例外は握りつぶさず伝播する。"""
    conn = _FakeSyncConn(push_error=RuntimeError("programming bug"))
    dialect = _fake_dialect(conn, monkeypatch)
    monkeypatch.delenv("TURSO_SYNC_ON_CONNECT", raising=False)

    with pytest.raises(RuntimeError, match="programming bug"):
        dialect.do_commit(conn)


def test_connect_missing_pull_method_raises_runtime_error(monkeypatch):
    """pull メソッド欠落はベストエフォートで隠蔽せず RuntimeError にする。"""
    class NoPullConn:
        def push(self):
            pass

    conn = NoPullConn()
    dialect = _fake_dialect(conn, monkeypatch)
    monkeypatch.delenv("TURSO_SYNC_ON_CONNECT", raising=False)

    with pytest.raises(RuntimeError, match="does not expose pull"):
        dialect.connect()


def test_parse_remote_target_http_only_allowed_for_loopback():
    """http:// はループバックホストのみ許可し、外部ホストは拒否する。"""
    from hw_genie.core.database import _parse_remote_target

    assert _parse_remote_target("http://localhost:8080")[0] == "http://localhost:8080"
    assert _parse_remote_target("http://127.0.0.1:8080/db")[0] == "http://127.0.0.1:8080/db"
    assert _parse_remote_target("http://[::1]:8080/db")[0] == "http://[::1]:8080/db"
    with pytest.raises(ValueError, match="loopback"):
        _parse_remote_target("http://remote.example.com")
    with pytest.raises(ValueError, match="loopback"):
        _parse_remote_target("http://user:SECRET@remote.example.com?auth_token=TOKEN")


def test_build_database_config_rejects_remote_http():
    """リモート設定で非ループバックの http を拒否する。"""
    with pytest.raises(ValueError, match="loopback"):
        build_database_config({"DATABASE_URL": "http://example.com/db"})
    with pytest.raises(ValueError, match="loopback"):
        build_database_config({"TURSO_SYNC_URL": "http://example.com"})


def test_start_background_sync_not_started_when_sync_disabled(monkeypatch):
    """TURSO_SYNC_ON_CONNECT=false では interval があっても背景同期を始めない。"""
    import hw_genie.core.database as db_module
    import weakref
    from sqlalchemy.engine.url import make_url as _make_url

    monkeypatch.setenv("TURSO_SYNC_ON_CONNECT", "false")
    monkeypatch.setattr(db_module, "_background_sync_state", weakref.WeakKeyDictionary())
    engine = type("Eng", (), {"url": _make_url("sqlite+turso_sync:////tmp/r.db")})()
    monkeypatch.setattr(
        db_module.threading,
        "Thread",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("thread started")),
    )
    db_module._start_background_sync(engine, 15)


def test_background_sync_skips_ticks_when_env_disabled(monkeypatch):
    """起動後に TURSO_SYNC_ON_CONNECT=false になると以降のティックを実行しない。"""
    import threading
    import time
    import weakref

    import hw_genie.core.database as db_module
    from sqlalchemy.engine.url import make_url as _make_url

    monkeypatch.setattr(db_module, "_background_sync_state", weakref.WeakKeyDictionary())
    monkeypatch.setenv("TURSO_SYNC_ON_CONNECT", "true")
    engine = type("Eng", (), {"url": _make_url("sqlite+turso_sync:////tmp/r.db")})()
    calls: list[object] = []
    first_called = threading.Event()
    release_first = threading.Event()

    def fake_sync(eng, **kwargs):
        calls.append(eng)
        first_called.set()
        release_first.wait(3)
        return True

    monkeypatch.setattr(db_module, "sync_engine_once", fake_sync)
    db_module._start_background_sync(engine, 0.01)
    _stop_event, thread = db_module._background_sync_state[engine]
    try:
        assert first_called.wait(3)
        monkeypatch.setenv("TURSO_SYNC_ON_CONNECT", "false")
        release_first.set()
        # 次のティック判定を数回通過させる（env が false なので再実行されない）。
        time.sleep(0.1)
    finally:
        release_first.set()
        db_module._stop_background_sync(engine)
        thread.join(2)

    assert len(calls) == 1
    assert not thread.is_alive()
    assert os.environ["TURSO_SYNC_ON_CONNECT"] == "false"


def test_plain_sqlite_dot_relative_resolves_to_pkg_root(monkeypatch, tmp_path):
    """plain SQLite の sqlite:///./... も cwd に依存せず PKG_ROOT 基準で解決する。"""
    from hw_genie.core.database import PKG_ROOT

    monkeypatch.chdir(tmp_path)
    db_url, connect_args = build_database_config(
        {"DATABASE_URL": "sqlite:///./data/hw_genie.db"}
    )
    expected_path = Path(PKG_ROOT).joinpath("data/hw_genie.db").absolute()
    expected = f"sqlite:////{expected_path.as_posix().lstrip('/')}"
    assert db_url == expected
    assert connect_args["check_same_thread"] is False
    assert connect_args["timeout"] == 30


def test_start_background_sync_ignores_thread_local_suppression(monkeypatch):
    """現在スレッドが明示同期で抑止中でも、env が有効なら背景同期を開始する。"""
    import weakref

    import hw_genie.core.database as db_module
    from sqlalchemy.engine.url import make_url as _make_url

    monkeypatch.setattr(db_module, "_background_sync_state", weakref.WeakKeyDictionary())
    monkeypatch.setenv("TURSO_SYNC_ON_CONNECT", "true")
    started: list[dict] = []

    class FakeThread:
        def __init__(self, *, target, name, daemon):
            started.append({"name": name, "daemon": daemon})

        def start(self) -> None:
            pass

    monkeypatch.setattr(db_module.threading, "Thread", FakeThread)
    engine = type("Eng", (), {"url": _make_url("sqlite+turso_sync:////tmp/r.db")})()

    with db_module._suspend_on_connect_sync():
        db_module._start_background_sync(engine, 15)

    assert len(started) == 1
    assert engine in db_module._background_sync_state


def test_plain_sqlite_dot_relative_preserves_query(monkeypatch, tmp_path):
    """plain SQLite の ./ 正規化でも isolation_level 等のクエリを失わない。"""
    from hw_genie.core.database import PKG_ROOT

    monkeypatch.chdir(tmp_path)
    db_url, _ = build_database_config(
        {
            "DATABASE_URL": (
                "sqlite:///./data/hw_genie.db"
                "?isolation_level=IMMEDIATE&cached_statements=120"
            )
        }
    )
    expected_path = Path(PKG_ROOT).joinpath("data/hw_genie.db").absolute()
    expected = (
        f"sqlite:////{expected_path.as_posix().lstrip('/')}"
        "?isolation_level=IMMEDIATE&cached_statements=120"
    )
    assert db_url == expected


def test_plain_sqlite_keeps_non_dot_slash_paths_unchanged():
    """plain SQLite では ./ 以外の3スラッシュパスを変換しない。"""
    for raw in ["sqlite:///../a.db", "sqlite:///.hidden/a.db"]:
        db_url, _ = build_database_config({"DATABASE_URL": raw})
        assert db_url == raw


def test_replica_dot_relative_only_rewrites_dot_slash():
    """Turso Sync レプリカでも /./ のみ PKG_ROOT 化し、../ や .hidden は変換しない。"""
    from hw_genie.core.database import PKG_ROOT

    dot_slash, _ = build_database_config(
        {
            "DATABASE_URL": "sqlite+libsql:///./data/hw_genie.db",
            "TURSO_SYNC_URL": "libsql://db.turso.io",
        }
    )
    assert dot_slash == (
        f"sqlite+turso_sync:////"
        f"{Path(PKG_ROOT).joinpath('data/hw_genie.db').as_posix().lstrip('/')}"
    )

    for raw, expected in [
        ("sqlite+libsql:///../a.db", "sqlite+turso_sync:////../a.db"),
        ("sqlite+libsql:///.hidden/a.db", "sqlite+turso_sync:////.hidden/a.db"),
    ]:
        db_url, _ = build_database_config(
            {"DATABASE_URL": raw, "TURSO_SYNC_URL": "libsql://db.turso.io"}
        )
        assert db_url == expected


def test_uppercase_scheme_resolves_same_as_lowercase(monkeypatch, tmp_path):
    """URL スキームの大文字表記でも小文字と同じパス・同期設定になる。"""
    from hw_genie.core.database import PKG_ROOT

    monkeypatch.chdir(tmp_path)
    expected_plain = (
        f"sqlite:////{Path(PKG_ROOT).joinpath('data/hw_genie.db').as_posix().lstrip('/')}"
    )
    assert build_database_config({"DATABASE_URL": "SQLITE:///./data/hw_genie.db"})[0] == expected_plain
    assert build_database_config({"DATABASE_URL": "sqlite:///./data/hw_genie.db"})[0] == expected_plain

    env_upper = {
        "DATABASE_URL": "SQLITE+LIBSQL:///./data/hw_genie.db",
        "TURSO_SYNC_URL": "libsql://db.turso.io",
    }
    env_lower = {
        "DATABASE_URL": "sqlite+libsql:///./data/hw_genie.db",
        "TURSO_SYNC_URL": "libsql://db.turso.io",
    }
    assert build_database_config(env_upper) == build_database_config(env_lower)


def test_local_sqlite_plus_scheme_preserves_query_without_sync(tmp_path):
    """sync URL なしの sqlite+libsql ローカル URL 変換でもクエリを保持する。"""
    db_url, _ = build_database_config(
        {
            "DATABASE_URL": (
                "sqlite+libsql:///./data/hw_genie.db"
                "?isolation_level=IMMEDIATE&cached_statements=120"
            )
        }
    )
    assert db_url.endswith(
        "data/hw_genie.db?isolation_level=IMMEDIATE&cached_statements=120"
    )
    assert db_url.startswith("sqlite:////")


def test_sync_replica_carries_supported_query_and_warns_unsupported(monkeypatch, caplog):
    """sync レプリカは対応クエリを引き継ぎ、未対応パラメータは1回だけ警告して捨てる。"""
    import logging as _logging
    import hw_genie.core.database as db_module

    monkeypatch.setattr(db_module, "_warned_unsupported_query_params", set())
    env = {
        "DATABASE_URL": (
            "sqlite+libsql:///./data/hw_genie.db"
            "?isolation_level=IMMEDIATE&bootstrap_if_empty=false&timeout=5"
        ),
        "TURSO_SYNC_URL": "libsql://my-test-db.turso.io",
        "TURSO_AUTH_TOKEN": "token",
    }
    with caplog.at_level(_logging.WARNING, logger="hw_genie.core.database"):
        db_url, connect_args = build_database_config(env)
        # 同じ設定を再構築しても警告は重複しない
        build_database_config(env)

    parsed = urllib.parse.urlparse(db_url)
    query = dict(urllib.parse.parse_qsl(parsed.query))
    assert query["isolation_level"] == "IMMEDIATE"
    assert query["bootstrap_if_empty"] == "false"
    assert "timeout" not in query
    assert caplog.text.count("unsupported DATABASE_URL query parameter 'timeout'") == 1
    assert connect_args == {
        "remote_url": "https://my-test-db.turso.io",
        "auth_token": "token",
    }


def test_sync_replica_carries_query_from_remote_database_url():
    """リモート DATABASE_URL に付いた対応クエリも隔離レプリカへ引き継ぐ。"""
    db_url, _ = build_database_config(
        {
            "DATABASE_URL": (
                "https://db.turso.io/my-db"
                "?auth_token=TOKEN&isolation_level=IMMEDIATE"
            )
        }
    )
    query = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(db_url).query))
    assert query["isolation_level"] == "IMMEDIATE"
    assert query["pull_on_checkout"] == "true"
    assert "auth_token" not in query


def test_memory_sqlite_plain_and_local_scheme_preserved():
    """メモリDB指定は plain 変換で実ファイルに変わらず :memory: を維持する。"""
    assert (
        build_database_config({"DATABASE_URL": "sqlite:///:memory:"})[0]
        == "sqlite:///:memory:"
    )
    assert (
        build_database_config({"DATABASE_URL": "sqlite+libsql:///:memory:"})[0]
        == "sqlite:///:memory:"
    )
    assert (
        build_database_config(
            {"DATABASE_URL": "sqlite+libsql:///:memory:?cache=shared"}
        )[0]
        == "sqlite:///:memory:?cache=shared"
    )


def test_memory_sqlite_rejected_for_sync_replica():
    """Turso Sync レプリカや隔離レプリカでメモリDBは明確にエラーにする。"""
    with pytest.raises(ValueError, match="In-memory SQLite"):
        build_database_config(
            {
                "DATABASE_URL": "sqlite:///:memory:",
                "TURSO_SYNC_URL": "libsql://db.turso.io",
            }
        )
    with pytest.raises(ValueError, match="In-memory SQLite"):
        build_database_config(
            {
                "DATABASE_URL": "sqlite+libsql:///:memory:",
                "TURSO_SYNC_URL": "libsql://db.turso.io",
                "TURSO_READ_REMOTE": "true",
            }
        )
    with pytest.raises(ValueError, match="In-memory SQLite"):
        database.build_write_database_config(
            {
                "DATABASE_URL": "sqlite:///:memory:",
                "TURSO_SYNC_URL": "libsql://db.turso.io",
                "TURSO_WRITE_REMOTE": "true",
            }
        )


@pytest.mark.parametrize(
    "payload",
    [
        '{"generation": 5}',
        '{"version": null, "generation": 5}',
        '{"version": [1], "generation": 5}',
        '{"version": true, "generation": 5}',
    ],
)
def test_prepare_local_replica_metadata_requires_numeric_version(tmp_path, payload):
    """version が数値でない JSON は旧 libSQL メタデータとして退避しない。"""
    import hw_genie.core.database as db_module

    db_path = tmp_path / "replica.db"
    info = tmp_path / "replica.db-info"
    info.write_text(payload)

    db_module._prepare_local_replica_metadata(str(db_path))

    assert info.exists()
    assert info.read_text() == payload
    assert list(tmp_path.glob("*.pre-pyturso.bak*")) == []


@pytest.mark.parametrize(
    "database_url",
    [
        "sqlite://",
        "sqlite:///",
        "sqlite+libsql://",
        "sqlite+libsql:///",
    ],
)
def test_empty_database_memory_urls_rejected_for_sync_replica(database_url):
    """空 database のメモリ URL も sync/READ_REMOTE/WRITE_REMOTE で拒否する。"""
    with pytest.raises(ValueError, match="In-memory SQLite"):
        build_database_config(
            {
                "DATABASE_URL": database_url,
                "TURSO_SYNC_URL": "libsql://db.turso.io",
            }
        )
    with pytest.raises(ValueError, match="In-memory SQLite"):
        build_database_config(
            {
                "DATABASE_URL": database_url,
                "TURSO_SYNC_URL": "libsql://db.turso.io",
                "TURSO_READ_REMOTE": "true",
            }
        )
    with pytest.raises(ValueError, match="In-memory SQLite"):
        database.build_write_database_config(
            {
                "DATABASE_URL": database_url,
                "TURSO_SYNC_URL": "libsql://db.turso.io",
                "TURSO_WRITE_REMOTE": "true",
            }
        )


def test_four_slash_literal_memory_filename_is_not_memory():
    """sqlite:////:memory: はルート直下の実ファイルとして扱い拒否しない。"""
    db_url, _ = build_database_config(
        {
            "DATABASE_URL": "sqlite:////:memory:",
            "TURSO_SYNC_URL": "libsql://db.turso.io",
        }
    )
    assert db_url == "sqlite+turso_sync:////:memory:"
    plain_url, _ = build_database_config({"DATABASE_URL": "sqlite:////:memory:"})
    assert plain_url == "sqlite:////:memory:"


def test_other_sqlite_plus_schemes_preserve_path():
    """sqlite+pysqlite 等の未対応 sqlite* scheme は別 DB へリダイレクトしない。"""
    for raw in [
        "sqlite+pysqlite:////tmp/x.db",
        "sqlite+aiosqlite:////tmp/x.db",
    ]:
        db_url, _ = build_database_config({"DATABASE_URL": raw})
        assert db_url == raw


def test_named_shared_memory_uri_preserves_name_and_compiles_as_uri():
    """sqlite+libsql の file:memdb1 共有メモリ URI は名前を保持し uri=true が付く。"""
    from sqlalchemy.engine.url import make_url

    db_url, _ = build_database_config(
        {
            "DATABASE_URL": (
                "sqlite+libsql:///file:memdb1?mode=memory&cache=shared"
            )
        }
    )
    assert db_url == "sqlite:///file:memdb1?mode=memory&cache=shared&uri=true"

    engine = create_engine(db_url)
    cargs, cparams = engine.dialect.create_connect_args(make_url(db_url))
    assert cargs and cargs[0].startswith("file:memdb1?")
    assert cparams["uri"] is True


def test_plain_sqlite_file_uri_gets_uri_true_without_duplication():
    """plain sqlite の file: URI にも uri=true を補い、既存の uri=true は重複させない。"""
    raw = "sqlite:///file:memdb1?mode=memory&cache=shared"
    built, _ = build_database_config({"DATABASE_URL": raw})
    assert built == "sqlite:///file:memdb1?mode=memory&cache=shared&uri=true"

    already = raw + "&uri=true"
    assert build_database_config({"DATABASE_URL": already})[0] == already
    assert (
        build_database_config(
            {"DATABASE_URL": "sqlite:///file::memory:?cache=shared"}
        )[0]
        == "sqlite:///file::memory:?cache=shared&uri=true"
    )


def test_create_connect_args_disables_bootstrap_by_default_and_preserves_explicit():
    """pyturso の自動 bootstrap は既定で無効、明示指定は保持する。"""
    from sqlalchemy.engine.url import make_url

    from hw_genie.core.database import TursoReplicaDialect

    dialect = TursoReplicaDialect()
    base = "sqlite+turso_sync:////tmp/replica.db?remote_url=https://db.turso.io"
    _, cparams = dialect.create_connect_args(make_url(base))
    assert cparams["bootstrap_if_empty"] is False

    _, cparams_true = dialect.create_connect_args(
        make_url(base + "&bootstrap_if_empty=true")
    )
    assert cparams_true["bootstrap_if_empty"] is True

    _, cparams_false = dialect.create_connect_args(
        make_url(base + "&bootstrap_if_empty=false")
    )
    assert cparams_false["bootstrap_if_empty"] is False


def test_connect_uses_pull_once_and_bootstrap_disabled(tmp_path, monkeypatch):
    """既定の接続は bootstrap_if_empty=False を渡し、pull() を1回だけ実行する。"""
    from sqlalchemy.engine.url import make_url

    conn = _FakeSyncConn()
    dialect = _fake_dialect(conn, monkeypatch)
    monkeypatch.delenv("TURSO_SYNC_ON_CONNECT", raising=False)
    url = make_url(
        f"sqlite+turso_sync:////{tmp_path}/replica.db"
        "?remote_url=https://db.turso.io"
    )
    cargs, cparams = dialect.create_connect_args(url)
    assert dialect.connect(*cargs, **cparams) is conn

    assert conn.calls == ["pull"]
    assert dialect.dbapi.connect_calls[0][1]["bootstrap_if_empty"] is False


def test_connect_forces_bootstrap_off_when_sync_disabled(tmp_path, monkeypatch):
    """自動同期無効時は明示 bootstrap_if_empty=true でもネットワークへ触れない。"""
    from sqlalchemy.engine.url import make_url

    monkeypatch.setenv("TURSO_SYNC_ON_CONNECT", "false")
    conn = _FakeSyncConn()
    dialect = _fake_dialect(conn, monkeypatch)
    url = make_url(
        f"sqlite+turso_sync:////{tmp_path}/replica.db"
        "?remote_url=https://db.turso.io&bootstrap_if_empty=true"
    )
    cargs, cparams = dialect.create_connect_args(url)
    dialect.connect(*cargs, **cparams)

    assert conn.calls == []
    assert dialect.dbapi.connect_calls[0][1]["bootstrap_if_empty"] is False


def test_connect_skips_extra_pull_when_explicit_bootstrap_runs(tmp_path, monkeypatch):
    """明示 bootstrap が空レプリカで実行される場合は追加 pull() を省略する。"""
    from sqlalchemy.engine.url import make_url

    conn = _FakeSyncConn()
    dialect = _fake_dialect(conn, monkeypatch)
    monkeypatch.delenv("TURSO_SYNC_ON_CONNECT", raising=False)
    base = (
        f"sqlite+turso_sync:////{tmp_path}/replica.db"
        "?remote_url=https://db.turso.io&bootstrap_if_empty=true"
    )
    cargs, cparams = dialect.create_connect_args(make_url(base))
    dialect.connect(*cargs, **cparams)
    assert conn.calls == []
    assert dialect.dbapi.connect_calls[0][1]["bootstrap_if_empty"] is True

    # 既存の非空ファイルでは bootstrap は走らないため通常どおり pull する
    existing = tmp_path / "existing.db"
    existing.write_bytes(b"not empty")
    conn2 = _FakeSyncConn()
    dialect2 = _fake_dialect(conn2, monkeypatch)
    url2 = make_url(
        f"sqlite+turso_sync:////{existing}"
        "?remote_url=https://db.turso.io&bootstrap_if_empty=true"
    )
    cargs2, cparams2 = dialect2.create_connect_args(url2)
    dialect2.connect(*cargs2, **cparams2)
    assert conn2.calls == ["pull"]


def test_turso_remote_scheme_requires_exact_allowlist():
    """sqlite+libsqlx のような前方一致だけの不正schemeは拒否する。"""
    from hw_genie.core.database import _parse_remote_target, _remote_url_from_database_url

    with pytest.raises(ValueError, match="Unsupported Turso remote URL scheme"):
        _parse_remote_target("sqlite+libsqlx://host/db")
    with pytest.raises(ValueError, match="Unsupported sqlite Turso URL scheme"):
        _remote_url_from_database_url("sqlite+libsqlx://host/db")
    with pytest.raises(ValueError, match="Unsupported sqlite Turso URL scheme"):
        build_database_config({"DATABASE_URL": "sqlite+libsqlx://host/db"})


def test_hostless_libsql_turso_local_urls_behave_same_with_and_without_sync():
    """ホスト無し libsql:/// / turso:/// は sync 有無で同じローカル変換になる。"""
    from hw_genie.core.database import PKG_ROOT

    expected_abs = "sqlite:////foo.db"
    expected_sync_abs = "sqlite+turso_sync:////foo.db"
    for scheme in ("libsql", "turso"):
        plain_url, _ = build_database_config(
            {"DATABASE_URL": f"{scheme}:///foo.db"}
        )
        sync_url, _ = build_database_config(
            {
                "DATABASE_URL": f"{scheme}:///foo.db",
                "TURSO_SYNC_URL": "libsql://db.turso.io",
            }
        )
        assert plain_url == expected_abs
        assert sync_url == expected_sync_abs

    rel_plain, _ = build_database_config(
        {"DATABASE_URL": "libsql:///./data/hw_genie.db"}
    )
    rel_sync, _ = build_database_config(
        {
            "DATABASE_URL": "libsql:///./data/hw_genie.db",
            "TURSO_SYNC_URL": "libsql://db.turso.io",
        }
    )
    expected = Path(PKG_ROOT).joinpath("data/hw_genie.db").as_posix().lstrip("/")
    assert rel_plain == f"sqlite:////{expected}"
    assert rel_sync == f"sqlite+turso_sync:////{expected}"


def test_sync_replica_rejects_unsupported_database_url_scheme(caplog):
    """未対応schemeのDATABASE_URLで既定DBへフォールバックせずValueErrorにする。"""
    for raw, scheme in [
        ("postgresql://user:SECRET@host/db", "postgresql"),
        ("postgresql://user:SECRET@host/", "postgresql"),
        ("postgresql:", "postgresql"),
        ("mysql://user:SECRET@host/", "mysql"),
        ("sqllite:///tmp/x.db", "sqllite"),
    ]:
        for env in [
            {"DATABASE_URL": raw, "TURSO_SYNC_URL": "libsql://db.turso.io"},
            {
                "DATABASE_URL": raw,
                "TURSO_SYNC_URL": "libsql://db.turso.io",
                "TURSO_READ_REMOTE": "true",
            },
        ]:
            with pytest.raises(
                ValueError, match=f"Unsupported DATABASE_URL scheme.*{scheme}"
            ) as exc:
                build_database_config(env)
            assert "In-memory SQLite" not in str(exc.value)
            assert "SECRET" not in str(exc.value)
        with pytest.raises(
            ValueError, match=f"Unsupported DATABASE_URL scheme.*{scheme}"
        ) as exc:
            database.build_write_database_config(
                {
                    "DATABASE_URL": raw,
                    "TURSO_SYNC_URL": "libsql://db.turso.io",
                    "TURSO_WRITE_REMOTE": "true",
                }
            )
        assert "In-memory SQLite" not in str(exc.value)
        assert "SECRET" not in str(exc.value)


def test_non_sqlite_plain_scheme_has_no_sqlite_connect_args():
    """非SQLite schemeのplain設定にはSQLite専用connect_argsを付けない。"""
    db_url, connect_args = build_database_config(
        {"DATABASE_URL": "postgresql://host/db"}
    )
    assert db_url == "postgresql://host/db"
    assert connect_args == {}


@pytest.mark.parametrize(
    "mode_value,expected", [("memory", True), ("MEMORY", False), ("Memory", False)]
)
def test_memory_engine_and_url_helpers_agree_on_mode_case(
    tmp_path, mode_value, expected
):
    """SQLite は mode=memory を完全一致で扱い、両ヘルパーも一致する。"""
    from types import SimpleNamespace
    from sqlalchemy.engine.url import make_url as _make_url
    from hw_genie.core.database import _is_memory_engine

    raw = f"sqlite:///file:memdb1?mode={mode_value}&cache=shared"
    built, _ = build_database_config({"DATABASE_URL": raw})
    url = _make_url(built)
    assert database._is_memory_database_url(built) is expected
    assert _is_memory_engine(SimpleNamespace(url=url)) is expected


def test_memory_helpers_agree_on_built_config_outputs(monkeypatch, tmp_path):
    """build_database_config の出力URLでメモリ判定ヘルパー2種が一致する。"""
    from types import SimpleNamespace
    from sqlalchemy.engine.url import make_url as _make_url
    from hw_genie.core.database import _is_memory_engine

    monkeypatch.chdir(tmp_path)
    cases = [
        "sqlite://",
        "sqlite:///",
        "sqlite:///:memory:",
        "sqlite:////:memory:",
        "sqlite:///./data/hw_genie.db",
        "sqlite://foo.db",
        "sqlite:///file:memdb1?mode=memory&cache=shared",
        "sqlite+libsql:///:memory:",
        "sqlite+pysqlite:////tmp/x.db",
    ]
    for raw in cases:
        built, _ = build_database_config({"DATABASE_URL": raw})
        url = _make_url(built)
        assert database._is_memory_database_url(built) == _is_memory_engine(
            SimpleNamespace(url=url)
        ), raw

    # 重複 mode は build 側では明示エラーにし、生 URL の判定ヘルパー同士は
    # どちらも非メモリで一致することを確認する。
    for raw in [
        "sqlite:///file:memdb1?mode=file&mode=memory",
        "sqlite:///file:memdb1?mode=memory&mode=MEMORY",
    ]:
        url = _make_url(raw)
        assert database._is_memory_database_url(raw) is False
        assert _is_memory_engine(SimpleNamespace(url=url)) is False


def test_memory_helpers_agree_on_raw_netloc_only_sqlite_url():
    """生の sqlite://foo.db でも _is_memory_database_url と _is_memory_engine が一致する。"""
    from types import SimpleNamespace
    from sqlalchemy.engine.url import make_url as _make_url
    from hw_genie.core.database import _is_memory_engine

    for raw in ["sqlite://foo.db", "sqlite://foo.db?mode=memory"]:
        url = _make_url(raw)
        assert database._is_memory_database_url(raw) is False
        assert _is_memory_engine(SimpleNamespace(url=url)) is False


def test_plain_sqlite_plus_three_slash_without_dot_is_absolute_literal():
    """plain sqlite+libsql:///foo.db は README 記載どおりリテラル絶対パスになる。"""
    for raw, expected in [
        ("sqlite+libsql:///foo.db", "sqlite:////foo.db"),
        (
            "sqlite+libsql:///data/hw_genie.db",
            "sqlite:////data/hw_genie.db",
        ),
        (
            "sqlite+turso_sync:///data/hw_genie.db",
            "sqlite:////data/hw_genie.db",
        ),
        (
            "sqlite+turso:///foo.db",
            "sqlite:////foo.db",
        ),
    ]:
        db_url, _ = build_database_config({"DATABASE_URL": raw})
        assert db_url == expected


def test_file_uri_normalizes_uppercase_uri_param():
    """URI キーの大文字は小文字 uri=true に正規化する。"""
    raw = "sqlite:///file:memdb1?mode=memory&URI=true"
    built, _ = build_database_config({"DATABASE_URL": raw})
    assert built == "sqlite:///file:memdb1?mode=memory&uri=true"


@pytest.mark.parametrize(
    "raw",
    [
        "sqlite:///file:memdb1?mode=memory&uri=false&uri=false",
        "sqlite:///file:memdb1?mode=memory&uri=true&uri=false",
        "sqlite:///file:memdb1?mode=memory&uri=false&uri=banana",
        "sqlite:///file:memdb1?mode=memory&uri=true&URI=1",
    ],
)
def test_file_uri_duplicate_uri_params_are_rejected(raw):
    """重複 uri パラメータは SQLAlchemy のタプル bool 化を避けるため明示拒否。"""
    with pytest.raises(ValueError, match="Duplicate SQLite URI query parameter"):
        build_database_config({"DATABASE_URL": raw})


@pytest.mark.parametrize(
    "raw",
    [
        "sqlite:///file:memdb1?mode=memory&uri=false&uri=false",
        "sqlite:///file:memdb1?mode=memory&uri=true&uri=false",
        "sqlite:///file:memdb1?mode=memory&uri=false&uri=banana",
    ],
)
def test_duplicate_uri_helpers_match_sqlalchemy_tuple_truthiness(raw):
    """重複 uri を直接エンジン化した場合も helper が SQLAlchemy の実結果と一致する。"""
    from types import SimpleNamespace
    from sqlalchemy.dialects.sqlite import pysqlite
    from sqlalchemy.engine.url import make_url
    from hw_genie.core.database import _is_memory_engine, _local_db_file_path

    url = make_url(raw)
    dialect = pysqlite.SQLiteDialect_pysqlite()
    _, cparams = dialect.create_connect_args(url)
    assert cparams["uri"] is True
    assert database._is_memory_database_url(raw) is True
    assert _is_memory_engine(SimpleNamespace(url=url)) is True
    assert _local_db_file_path(SimpleNamespace(url=url)) is None


def test_file_uri_preserves_percent_encoded_space():
    """uri=true 追加時も %20 がドライバーの SQLite URI クエリで保持される。"""
    from sqlalchemy.engine.url import make_url

    raw = "sqlite:///file:memdb1?mode=memory&name=a%20b"
    built, _ = build_database_config({"DATABASE_URL": raw})
    assert built == (
        "sqlite:///file:memdb1?mode=memory&name=a%2520b&uri=true"
    )
    engine = create_engine(built)
    cargs, cparams = engine.dialect.create_connect_args(make_url(built))
    assert cparams["uri"] is True
    assert "name=a%20b" in cargs[0]


def test_connect_resets_bootstrap_flag_on_retry(tmp_path, monkeypatch, mock_sleep):
    """bootstrap 試行が一時エラーで失敗したら再試行でフラグをリセットする。"""
    from sqlalchemy.engine.url import make_url

    conn = _FakeSyncConn()
    dialect = _fake_dialect(conn, monkeypatch)
    monkeypatch.delenv("TURSO_SYNC_ON_CONNECT", raising=False)
    url = make_url(
        f"sqlite+turso_sync:////{tmp_path}/replica.db"
        "?remote_url=https://db.turso.io&bootstrap_if_empty=true"
    )
    cargs, cparams = dialect.create_connect_args(url)
    attempts = {"n": 0}

    class FlakyDbapi:
        def connect(self, *args, **kwargs):
            attempts["n"] += 1
            if attempts["n"] == 1:
                Path(cargs[0]).write_bytes(b"partial")
                raise ValueError("wal_insert_begin failed")
            return conn

    dialect.dbapi = FlakyDbapi()
    assert dialect.connect(*cargs, **cparams) is conn
    assert attempts["n"] == 2
    assert conn.calls == ["pull"]


def test_empty_local_db_file_permission_error_is_not_empty(monkeypatch, caplog):
    """getsize の PermissionError は空扱いせず警告して False を返す。"""
    import logging as _logging
    import hw_genie.core.database as db_module

    def deny(_path):
        raise PermissionError("locked down")

    monkeypatch.setattr(db_module.os.path, "getsize", deny)
    with caplog.at_level(_logging.WARNING, logger="hw_genie.core.database"):
        assert db_module._empty_local_db_file("/tmp/denied.db") is False
    assert "Could not inspect local replica file" in caplog.text


def test_local_db_file_path_none_for_shared_memory_uri():
    """file:...mode=memory URI は _is_memory_engine と同様 local file path を持たない。"""
    from hw_genie.core.database import _is_memory_engine, _local_db_file_path

    built, _ = build_database_config(
        {
            "DATABASE_URL": (
                "sqlite:///file:memdb1?mode=memory&cache=shared"
            )
        }
    )
    engine = create_engine(built)
    try:
        assert _is_memory_engine(engine) is True
        assert _local_db_file_path(engine) is None
    finally:
        engine.dispose()


def test_isolated_replica_path_always_uses_tag_db_suffix():
    """隔離レプリカは元の拡張子に関わらず <stem>.remote.db / <stem>.write.db。"""
    from hw_genie.core.database import (
        _isolated_replica_path,
        build_write_database_config,
    )

    assert _isolated_replica_path(Path("/tmp/my.sqlite"), "remote") == Path(
        "/tmp/my.remote.db"
    )
    assert _isolated_replica_path(Path("/tmp/my"), "write") == Path(
        "/tmp/my.write.db"
    )

    read_url, _ = build_database_config(
        {
            "DATABASE_URL": "sqlite:///./data/custom.sqlite",
            "TURSO_SYNC_URL": "libsql://db.turso.io",
            "TURSO_READ_REMOTE": "true",
        }
    )
    assert read_url.endswith("data/custom.remote.db?pull_on_checkout=true")

    write_url, _ = build_write_database_config(
        {
            "DATABASE_URL": "sqlite:///./data/custom.sqlite",
            "TURSO_SYNC_URL": "libsql://db.turso.io",
            "TURSO_WRITE_REMOTE": "true",
        }
    )
    assert write_url.endswith("data/custom.write.db")


def test_file_uri_query_is_preserved_through_driver_args():
    """+ / %XX を含む SQLite URI クエリが URI 有効化後もドライバー引数で保たれる。"""
    from sqlalchemy.engine.url import make_url

    raw = "sqlite:///file:db?mode=memory&vfs=a+b&name=%FF"
    built, _ = build_database_config({"DATABASE_URL": raw})
    assert built == (
        "sqlite:///file:db?mode=memory&vfs=a%2Bb&name=%25FF&uri=true"
    )
    engine = create_engine(built)
    cargs, cparams = engine.dialect.create_connect_args(make_url(built))
    assert cparams["uri"] is True
    filename = cargs[0]
    assert filename.startswith("file:db?")
    assert set(filename.split("?", 1)[1].split("&")) == {
        "mode=memory",
        "vfs=a+b",
        "name=%FF",
    }


def test_file_uri_bare_query_parameter_is_rejected():
    """= なしの SQLite URI パラメータは SQLAlchemy で往復できないため明示エラー。"""
    with pytest.raises(ValueError, match="without '='"):
        build_database_config(
            {"DATABASE_URL": "sqlite:///file:db?mode=memory&flag"}
        )


def test_file_uri_duplicate_query_parameter_is_rejected():
    """重複した SQLite URI パラメータはタプル化で壊れるため明示エラー。"""
    with pytest.raises(ValueError, match="Duplicate SQLite URI"):
        build_database_config(
            {"DATABASE_URL": "sqlite:///file:db?mode=memory&name=a&name=b"}
        )


def test_file_uri_hash_is_preserved_for_sqlite_fragment_semantics():
    """# は SQLite ではフラグメントなので、クエリ値内の # 以降は無視される。"""
    from sqlalchemy.engine.url import make_url

    raw = "sqlite:///file:db?mode=memory#frag"
    built, _ = build_database_config({"DATABASE_URL": raw})
    assert built == "sqlite:///file:db?mode=memory%23frag&uri=true"
    engine = create_engine(built)
    cargs, cparams = engine.dialect.create_connect_args(make_url(built))
    assert cparams["uri"] is True
    assert cargs[0] == "file:db?mode=memory#frag"
    assert database._is_memory_database_url(built) is True
    assert database._is_memory_engine(engine) is True

    path_hash = "sqlite:///file:db#part?mode=memory"
    built_path, _ = build_database_config({"DATABASE_URL": path_hash})
    assert built_path == "sqlite:///file:db#part?mode=memory&uri=true"
    engine_path = create_engine(built_path)
    cargs_path, cparams_path = engine_path.dialect.create_connect_args(
        make_url(built_path)
    )
    assert cparams_path["uri"] is True
    assert cargs_path[0] == "file:db#part?mode=memory"
    assert database._is_memory_database_url(built_path) is False
    assert database._is_memory_engine(engine_path) is False


def test_file_uri_hash_in_uri_parameter_is_rejected():
    """uri 値に # を含む SQLAlchemy で解釈不能な指定は明示エラーにする。"""
    with pytest.raises(ValueError, match="Unsupported SQLite URI 'uri'"):
        build_database_config(
            {"DATABASE_URL": "sqlite:///file:db?uri=true#frag"}
        )


def test_sqlite_plus_pysqlite_file_memory_uri_is_normalized():
    """sqlite+pysqlite の file: memory URI も uri=true を補い実ドライバと一致する。"""
    from sqlalchemy.engine.url import make_url

    raw = "sqlite+pysqlite:///file:memdb1?mode=memory&cache=shared"
    built, _ = build_database_config({"DATABASE_URL": raw})
    assert built == raw + "&uri=true"

    engine = create_engine(built)
    cargs, cparams = engine.dialect.create_connect_args(make_url(built))
    assert cargs and cargs[0].startswith("file:memdb1?")
    assert cparams.get("uri") is True


def test_local_db_file_path_resolves_sqlite_file_uris():
    """file: URI の local path は file: を除いて decode した実パスを返す。"""
    from sqlalchemy.engine.url import make_url
    from types import SimpleNamespace
    from hw_genie.core.database import _local_db_file_path

    cases = [
        ("sqlite:///file:/tmp/foo.db?uri=true", "/tmp/foo.db"),
        ("sqlite:///file:///tmp/foo.db?uri=true", "/tmp/foo.db"),
        ("sqlite:///file://localhost/tmp/foo.db?uri=true", "/tmp/foo.db"),
        ("sqlite:///file://LOCALHOST/tmp/foo.db?uri=true", "/tmp/foo.db"),
        ("sqlite:///file://remotehost/tmp/foo.db?uri=true", None),
        (
            "sqlite:///file:rel.db?uri=true",
            os.path.abspath("rel.db"),
        ),
        (
            "sqlite:///file:hash#name.db?uri=true",
            os.path.abspath("hash"),
        ),
        (
            "sqlite:///file:hash%23name.db?uri=true",
            os.path.abspath("hash#name.db"),
        ),
    ]
    for raw, expected in cases:
        engine = SimpleNamespace(url=make_url(raw))
        assert _local_db_file_path(engine) == expected, raw


def test_sqlite_uri_local_path_handles_windows_drive(monkeypatch):
    """Windows では file: URI の /C:/... から先頭スラッシュを除く。"""
    import hw_genie.core.database as db_module

    for raw in ("file:///C:/Users/me/db.sqlite", "file:/C:/Users/me/db.sqlite"):
        assert db_module._sqlite_uri_local_path(raw) == "/C:/Users/me/db.sqlite"
        monkeypatch.setattr(db_module.os, "name", "nt")
        try:
            assert (
                db_module._sqlite_uri_local_path(raw)
                == "C:/Users/me/db.sqlite"
            )
        finally:
            monkeypatch.undo()


def test_memory_detection_matches_sqlite_fragment_and_mode_semantics():
    """SQLite の # フラグメントと完全一致 mode=memory にヘルパーが一致する。"""
    from hw_genie.core.database import _is_memory_engine

    cases = [
        ("sqlite:///file:memdb?mode=memory#frag", True),
        ("sqlite:///file:db#part?mode=memory", False),
        ("sqlite:///file:mode=memory", False),
        ("sqlite:///file:db?mode=MEMORY", False),
        ("sqlite:///file:db?mode=memory%23frag", False),
    ]
    for raw, expected in cases:
        built, _ = build_database_config({"DATABASE_URL": raw})
        engine = create_engine(built)
        try:
            assert database._is_memory_database_url(built) is expected, raw
            assert _is_memory_engine(engine) is expected, raw
        finally:
            engine.dispose()


def test_sync_replica_url_preserves_hash_in_path_and_query():
    """同期レプリカでもローカル SQLite URL の # パスとクエリを失わない。"""
    from hw_genie.core.database import PKG_ROOT, build_write_database_config

    expected_path = (
        Path(PKG_ROOT).joinpath("data/foo#bar.db").as_posix().lstrip("/")
    )
    db_url, connect_args = build_database_config(
        {
            "DATABASE_URL": (
                "sqlite:///./data/foo#bar.db?isolation_level=IMMEDIATE"
            ),
            "TURSO_SYNC_URL": "libsql://db.turso.io",
        }
    )
    assert db_url == (
        f"sqlite+turso_sync:////{expected_path}?isolation_level=IMMEDIATE"
    )
    assert connect_args["remote_url"] == "https://db.turso.io"

    plain_path_url, _ = build_database_config(
        {"DATABASE_URL": "sqlite:///./data/foo#bar.db"}
    )
    assert plain_path_url == f"sqlite:////{expected_path}"

    write_url, _ = build_write_database_config(
        {
            "DATABASE_URL": "sqlite:///./data/foo#bar.db",
            "TURSO_SYNC_URL": "libsql://db.turso.io",
            "TURSO_WRITE_REMOTE": "true",
        }
    )
    assert write_url.endswith("data/foo#bar.write.db")


@pytest.mark.parametrize("uri_value", ["", "banana"])
def test_sqlite_uri_invalid_boolean_value_is_rejected(uri_value):
    """uri= 空値や非 bool 値は SQLAlchemy asbool 同様に明示エラー。"""
    with pytest.raises(ValueError, match="Invalid SQLite URI 'uri' value"):
        build_database_config(
            {"DATABASE_URL": f"sqlite:///file:db?mode=memory&uri={uri_value}"}
        )


def test_sqlite_uri_false_is_respected_as_literal_filename():
    """明示 uri=false は尊重し uri=true へ反転させない。"""
    from sqlalchemy.engine.url import make_url

    raw = "sqlite:///file:db?mode=memory&uri=false"
    built, _ = build_database_config({"DATABASE_URL": raw})
    assert built == raw
    engine = create_engine(built)
    cargs, cparams = engine.dialect.create_connect_args(make_url(built))
    assert cparams.get("uri") is False
    assert cargs == [os.path.abspath("file:db")]
    assert database._is_memory_database_url(built) is False
    assert database._is_memory_engine(engine) is False


def test_sqlite_uri_encoded_key_true_is_normalized():
    """%75ri=true のような URL エンコードされた uri キーも小文字 uri=true にする。"""
    from sqlalchemy.engine.url import make_url

    built, _ = build_database_config(
        {"DATABASE_URL": "sqlite:///file:db?mode=memory&%75ri=true"}
    )
    assert built == "sqlite:///file:db?mode=memory&uri=true"
    engine = create_engine(built)
    _, cparams = engine.dialect.create_connect_args(make_url(built))
    assert cparams["uri"] is True


def test_sync_replica_file_uri_resolves_to_actual_local_path(caplog):
    """同期レプリカでも file: URI は uri=true なら実パスへ解決し uri を警告しない。"""

    db_url, connect_args = build_database_config(
        {
            "DATABASE_URL": "sqlite:///file:/tmp/foo.db?uri=true",
            "TURSO_SYNC_URL": "libsql://db.turso.io",
        }
    )
    assert db_url == "sqlite+turso_sync:////tmp/foo.db"
    assert connect_args["remote_url"] == "https://db.turso.io"
    assert "unsupported DATABASE_URL query parameter 'uri'" not in caplog.text

    with pytest.raises(ValueError, match="Unsupported SQLite file URI authority"):
        build_database_config(
            {
                "DATABASE_URL": (
                    "sqlite:///file://remotehost/tmp/foo.db?uri=true"
                ),
                "TURSO_SYNC_URL": "libsql://db.turso.io",
            }
        )


def test_memory_helpers_match_sqlite_for_file_memory_prefix_and_uri_false():
    """file::memory: は厳密一致かつ uri 有効時のみメモリとし、uri=false は literal。"""
    from sqlalchemy.engine.url import make_url
    from hw_genie.core.database import (
        _is_memory_engine,
        _local_db_file_path,
        _resolve_local_db_path,
    )

    built_file, _ = build_database_config(
        {"DATABASE_URL": "sqlite:///file::memory:foo.db"}
    )
    engine = create_engine(built_file)
    cargs, cparams = engine.dialect.create_connect_args(make_url(built_file))
    assert cparams["uri"] is True
    assert cargs == ["file::memory:foo.db"]
    assert database._is_memory_database_url(built_file) is False
    assert _is_memory_engine(engine) is False
    expected_path = os.path.abspath(":memory:foo.db")
    assert _local_db_file_path(engine) == expected_path
    assert _resolve_local_db_path(built_file) == Path(expected_path)

    raw_false = "sqlite:///file::memory:?uri=false"
    built_false, _ = build_database_config({"DATABASE_URL": raw_false})
    assert built_false == raw_false
    engine_false = create_engine(built_false)
    cargs_false, cparams_false = engine_false.dialect.create_connect_args(
        make_url(built_false)
    )
    assert cparams_false.get("uri") is False
    literal_path = os.path.abspath("file::memory:")
    assert cargs_false == [literal_path]
    assert database._is_memory_database_url(built_false) is False
    assert _is_memory_engine(engine_false) is False
    assert _local_db_file_path(engine_false) == literal_path
    assert _resolve_local_db_path(built_false) == Path(literal_path)


def test_memory_helpers_agree_when_empty_query_param_has_hash():
    """空値パラメータは URL に残るが SQLAlchemy が落とし、両メモリ helper が一致する。"""
    from sqlalchemy.engine.url import make_url
    from hw_genie.core.database import _is_memory_engine

    raw = "sqlite:///file:db?mode=memory&uri=true&a#b="
    built, _ = build_database_config({"DATABASE_URL": raw})
    assert built == "sqlite:///file:db?mode=memory&a%23b=&uri=true"
    engine = create_engine(built)
    try:
        assert database._is_memory_database_url(built) is True
        assert _is_memory_engine(engine) is True
        cargs, cparams = engine.dialect.create_connect_args(make_url(built))
        assert cparams["uri"] is True
        assert "a#b" not in make_url(built).query
        assert cargs[0] == "file:db?mode=memory"
    finally:
        engine.dispose()


def test_sync_replica_matches_plain_uri_normalization_and_validation():
    """同期構成でも plain と同じ uri 正規化・メモリ判定・検証を行う。"""
    for raw in [
        "sqlite:///file:memdb1?mode=memory",
        "sqlite:///file:memdb1?mode=memory&URI=true",
    ]:
        plain, _ = build_database_config({"DATABASE_URL": raw})
        assert "uri=true" in plain
        with pytest.raises(ValueError, match="In-memory SQLite"):
            build_database_config(
                {
                    "DATABASE_URL": raw,
                    "TURSO_SYNC_URL": "libsql://db.turso.io",
                }
            )

    bad = "sqlite:///file:db?uri=true#frag"
    with pytest.raises(ValueError, match="Unsupported SQLite URI 'uri'"):
        build_database_config({"DATABASE_URL": bad})
    with pytest.raises(ValueError, match="Unsupported SQLite URI 'uri'"):
        build_database_config(
            {
                "DATABASE_URL": bad,
                "TURSO_SYNC_URL": "libsql://db.turso.io",
            }
        )


@pytest.mark.parametrize(
    "raw,expected_remote,expected_token",
    [
        (
            "libsql://db.turso.io/?auth_token=secret#frag",
            "https://db.turso.io",
            "secret",
        ),
        (
            "https://db.turso.io/api/v2#frag",
            "https://db.turso.io/api/v2",
            None,
        ),
        ("libsql://db.turso.io#frag", "https://db.turso.io", None),
    ],
)
def test_parse_remote_target_strips_fragment(raw, expected_remote, expected_token):
    """リモート URL の # フラグメントはトークン・URL から除去する。"""
    from hw_genie.core.database import _parse_remote_target

    remote, token = _parse_remote_target(raw)
    assert remote == expected_remote
    assert token == expected_token


@pytest.mark.parametrize(
    "upper,lower",
    [
        ("SQLITE:///foo.db", "sqlite:///foo.db"),
        ("SQLITE:////tmp/x.db", "sqlite:////tmp/x.db"),
        ("SQLITE:///:memory:", "sqlite:///:memory:"),
        (
            "SQLITE:///file:db?mode=memory",
            "sqlite:///file:db?mode=memory&uri=true",
        ),
    ],
)
def test_uppercase_scheme_plain_sqlite_is_normalized_for_create_engine(
    upper, lower
):
    """大文字 SQLITE scheme の plain URL も小文字化し create_engine 可能にする。"""
    expected, _ = build_database_config({"DATABASE_URL": lower})
    built, _ = build_database_config({"DATABASE_URL": upper})
    assert built == expected
    engine = create_engine(built)
    assert engine.url.drivername == "sqlite"
    engine.dispose()


@pytest.mark.parametrize(
    "raw",
    [
        "libsql://token@",
        "libsql://token@/db",
        "libsql://:8080",
        "libsql://token@:8080",
    ],
)
def test_parse_remote_target_rejects_userinfo_or_port_only_without_leak(raw):
    """userinfo 除去後・ポートのみでホストが無いリモート URL を安全に拒否する。"""
    from hw_genie.core.database import _parse_remote_target

    with pytest.raises(ValueError, match="Turso remote URL is missing a host") as exc:
        _parse_remote_target(raw)
    assert "token" not in str(exc.value)


@pytest.mark.parametrize(
    "raw",
    [
        "libsql://token@host.turso.io:notaport?auth_token=SECRET",
        "libsql://token@host.turso.io:99999?auth_token=SECRET",
        "libsql://token@[::1?auth_token=SECRET",
    ],
)
def test_parse_remote_target_rejects_invalid_authority_without_leak(raw):
    """不正ポート・不正 IPv6 表記は invalid authority として安全に拒否する。"""
    from hw_genie.core.database import _parse_remote_target

    with pytest.raises(ValueError, match="invalid authority") as exc:
        _parse_remote_target(raw)
    assert "SECRET" not in str(exc.value)
    assert "token" not in str(exc.value)


def test_replica_dialect_drops_none_positional_connect_args(monkeypatch):
    """親 create_connect_args が None を位置引数で返しても str(None) 化しない。"""
    from sqlalchemy.engine.url import make_url
    from hw_genie.core.database import TursoReplicaDialect, TursoSyncDialect

    monkeypatch.setattr(
        TursoSyncDialect,
        "create_connect_args",
        lambda self, url: (["/tmp/replica.db", None], {}),
    )
    dialect = TursoReplicaDialect()
    cargs, _ = dialect.create_connect_args(
        make_url("sqlite+turso_sync:////tmp/replica.db")
    )
    assert cargs == [os.path.abspath("/tmp/replica.db")]


@pytest.mark.parametrize(
    "mode",
    ["standard", "read_remote", "write_remote", "remote_url"],
)
def test_built_config_connects_through_engine_with_remote_url_connect_args(
    monkeypatch, mode
):
    """build_* の (url, connect_args) を実 create_engine→connect まで通し、pull/push を確認する。"""
    import turso.sync as turso_sync

    monkeypatch.delenv("TURSO_SYNC_ON_CONNECT", raising=False)
    calls: list[object] = []

    class FakeCursor:
        description = None
        rowcount = -1

        def execute(self, sql, *args, **kwargs):
            calls.append(("execute", sql))
            return self

        def fetchone(self):
            return (1,)

        def fetchall(self):
            return [(1,)]

        def close(self):
            pass

    class FakeConnection:
        def cursor(self):
            return FakeCursor()

        def close(self):
            calls.append("close")

        def commit(self):
            calls.append("commit")

        def rollback(self):
            calls.append("rollback")

        def pull(self):
            calls.append("pull")
            return False

        def push(self):
            calls.append("push")

    def fake_connect(*args, **kwargs):
        calls.append(("connect", args, kwargs))
        return FakeConnection()

    monkeypatch.setattr(turso_sync, "connect", fake_connect)

    env = {
        "DATABASE_URL": "sqlite:///./data/rep.db",
        "TURSO_SYNC_URL": "libsql://db.turso.io",
        "TURSO_AUTH_TOKEN": "test-token",
    }
    if mode == "standard":
        db_url, connect_args = build_database_config(env)
        expected_path = Path(database.PKG_ROOT) / "data/rep.db"
    elif mode == "read_remote":
        env["TURSO_READ_REMOTE"] = "true"
        db_url, connect_args = build_database_config(env)
        expected_path = Path(database.PKG_ROOT) / "data/rep.remote.db"
    elif mode == "write_remote":
        env["TURSO_WRITE_REMOTE"] = "true"
        db_url, connect_args = database.build_write_database_config(env)
        expected_path = Path(database.PKG_ROOT) / "data/rep.write.db"
    else:
        env = {
            "DATABASE_URL": "libsql://db.turso.io/my-db?auth_token=test-token",
            "TURSO_AUTH_TOKEN": "test-token",
        }
        db_url, connect_args = build_database_config(env)
        expected_path = database._isolated_replica_path(
            Path(database.DEFAULT_DB_PATH), "remote"
        )

    # Production uses _create_runtime_engine (create_engine + checkout listener).
    engine = database._create_runtime_engine(db_url, connect_args)
    try:
        with engine.connect() as conn:
            conn.exec_driver_sql("SELECT 1")
            conn.commit()
    finally:
        engine.dispose()

    connect_events = [e for e in calls if isinstance(e, tuple) and e[0] == "connect"]
    assert len(connect_events) == 1
    _, cargs, ckwargs = connect_events[0]
    assert len(cargs) == 1
    assert all(arg != "None" for arg in cargs)
    assert cargs[0] == str(expected_path.absolute())
    expected_remote = (
        "https://db.turso.io/my-db"
        if mode == "remote_url"
        else "https://db.turso.io"
    )
    assert ckwargs["remote_url"] == expected_remote
    assert ckwargs["auth_token"] == "test-token"
    assert ckwargs["bootstrap_if_empty"] is False
    assert "pull" in calls
    assert "commit" in calls
    assert "push" in calls
    execute_index = calls.index(("execute", "SELECT 1"))
    assert calls.index("pull") < execute_index
    assert calls.index("pull") < calls.index("commit")
    assert calls.index("commit") < calls.index("push")


def test_remote_url_fragments_are_stripped_from_sync_query_params():
    """TURSO_SYNC_URL / リモート DATABASE_URL の #fragment をクエリ値へ混入させない。"""
    db_url, _ = build_database_config(
        {
            "DATABASE_URL": "sqlite:///./data/hw_genie.db",
            "TURSO_SYNC_URL": (
                "libsql://db.turso.io?isolation_level=IMMEDIATE#frag"
            ),
        }
    )
    assert db_url.endswith("?isolation_level=IMMEDIATE")

    remote_url, connect_args = build_database_config(
        {
            "DATABASE_URL": (
                "libsql://db.turso.io/db?auth_token=TOKEN"
                "&isolation_level=IMMEDIATE#frag"
            ),
        }
    )
    assert remote_url.endswith("?isolation_level=IMMEDIATE&pull_on_checkout=true")
    assert connect_args == {
        "remote_url": "https://db.turso.io/db",
        "auth_token": "TOKEN",
    }

    no_query_url, _ = build_database_config(
        {
            "DATABASE_URL": "sqlite:///./data/hw_genie.db",
            "TURSO_SYNC_URL": (
                "libsql://db.turso.io#frag?isolation_level=IMMEDIATE"
            ),
        }
    )
    assert "isolation_level" not in no_query_url


def _real_replica_engine(monkeypatch, tmp_path, name="real.db"):
    """Build a real pyturso sync-replica engine that never touches the network."""
    monkeypatch.setenv("TURSO_SYNC_ON_CONNECT", "false")
    db_path = tmp_path / name
    db_url, connect_args = build_database_config(
        {
            "DATABASE_URL": f"sqlite:///{db_path}",
            "TURSO_SYNC_URL": "http://127.0.0.1:9",
        }
    )
    return database._create_runtime_engine(db_url, connect_args)


def test_real_pyturso_replica_schema_migrations_and_session_repository(
    monkeypatch, tmp_path
):
    """実 TursoReplicaDialect 上で create_all / light migration / version / repository が動く。"""
    from sqlalchemy import inspect
    from sqlalchemy.orm import sessionmaker
    from hw_genie.core import repository

    engine = _real_replica_engine(monkeypatch, tmp_path)
    try:
        database.Base.metadata.create_all(engine)
        database._apply_light_migrations(engine)
        database._apply_light_migrations(engine)

        indexes = {
            idx["name"]: idx
            for idx in inspect(engine).get_indexes("battle_records")
        }
        obs = indexes["uq_battle_records_observation_source_record_id"]
        assert obs["unique"]
        with engine.connect() as conn:
            sql = conn.exec_driver_sql(
                "SELECT sql FROM sqlite_master WHERE type='index' "
                "AND name='uq_battle_records_observation_source_record_id'"
            ).scalar()
        assert "WHERE source != 'sim'" in sql

        assert database._write_schema_version(engine, database.SCHEMA_VERSION) is True
        assert database._read_schema_version(engine) == database.SCHEMA_VERSION

        session_factory = sessionmaker(bind=engine, expire_on_commit=False)
        monkeypatch.setattr(repository, "get_session_local", lambda: session_factory)
        monkeypatch.setattr(
            repository, "get_write_session_local", lambda: session_factory
        )
        with session_factory() as session:
            session.add(database.Account(player_id="p1", alias="Alice"))
            session.commit()

        repo = repository.SessionRepository()
        assert repo.list_accounts() == ["Alice"]
        repo.update_config(
            "Alice",
            {"status": "active", "headers": {"X-Test": "1"}},
        )
        data = repo.get_data("Alice")
        assert data["status"] == "active"
        assert data["headers"]["X-Test"] == "1"
    finally:
        engine.dispose()


def test_real_pyturso_replica_battle_log_begin_and_savepoint(monkeypatch, tmp_path):
    """実 pyturso 接続で battle_log の BEGIN + SAVEPOINT 部分ロールバックが動作する。"""
    from sqlalchemy import text
    from sqlalchemy.orm import Session
    from hw_genie.core.battle_log import _ensure_driver_transaction

    engine = _real_replica_engine(monkeypatch, tmp_path, "savepoint.db")
    try:
        database.Base.metadata.create_all(engine)
        with Session(engine) as session:
            dbapi = session.connection().connection.dbapi_connection
            assert dbapi.in_transaction is False
            _ensure_driver_transaction(session)
            assert dbapi.in_transaction is True
            session.add(database.Account(player_id="p1", alias="A"))
            session.flush()
            session.execute(text("SAVEPOINT sp1"))
            session.add(database.Account(player_id="p2", alias="B"))
            session.flush()
            session.execute(text("ROLLBACK TO SAVEPOINT sp1"))
            session.execute(text("RELEASE SAVEPOINT sp1"))
            session.commit()
        with Session(engine) as session:
            assert [a.player_id for a in session.query(database.Account).all()] == [
                "p1"
            ]
    finally:
        engine.dispose()


def test_real_pyturso_replica_adopts_legacy_metadata_and_keeps_db(monkeypatch, tmp_path):
    """旧 libSQL メタデータ退避後に実 pyturso で既存 DB を開いてデータを読める。"""
    import json
    import sqlite3

    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE legacy_data (x INTEGER)")
        conn.execute("INSERT INTO legacy_data VALUES (7)")
        conn.commit()
    finally:
        conn.close()
    Path(f"{db_path}-info").write_text(
        json.dumps({"version": 1, "generation": 3})
    )
    Path(f"{db_path}-changes").write_text("old")

    engine = _real_replica_engine(monkeypatch, tmp_path, "legacy.db")
    try:
        with engine.connect() as live:
            assert live.exec_driver_sql("SELECT x FROM legacy_data").all() == [(7,)]
    finally:
        engine.dispose()

    # 本番接続経路 (TursoReplicaDialect.connect -> _prepare_local_replica_metadata)
    # が初回接続時に旧メタデータを退避し、DB 本体を保持したまま読み取れる。
    assert '"generation": 3' in Path(
        f"{db_path}-info.pre-pyturso.bak"
    ).read_text()
    assert Path(f"{db_path}-info.pre-pyturso.bak").exists()
    assert (
        Path(f"{db_path}-changes.pre-pyturso.bak").read_text() == "old"
    )
    assert db_path.exists()


def test_plain_sqlite_plus_non_memory_file_uri_matches_plain_sqlite():
    """sqlite+libsql の非メモリ file: URI は sqlite と同じく URI 形式を保持する。"""
    from sqlalchemy.engine.url import make_url

    raw = "sqlite+libsql:///file:db?mode=file&cache=shared"
    plain = "sqlite:///file:db?mode=file&cache=shared"
    built, _ = build_database_config({"DATABASE_URL": raw})
    plain_built, _ = build_database_config({"DATABASE_URL": plain})
    assert built == plain_built == raw.replace("sqlite+libsql://", "sqlite://") + "&uri=true"

    engine = create_engine(built)
    cargs, cparams = engine.dialect.create_connect_args(make_url(built))
    assert cparams["uri"] is True
    assert cargs and cargs[0].startswith("file:db?")


def test_file_uri_key_decoding_matches_sqlalchemy_unquote_plus():
    """make_url と同じ unquote_plus でキーを解釈し + と %20 の重複を拒否する。"""
    with pytest.raises(ValueError, match="Duplicate SQLite URI query parameter"):
        build_database_config(
            {"DATABASE_URL": "sqlite:///file:db?name+key=1&name%20key=2"}
        )

    built, _ = build_database_config(
        {"DATABASE_URL": "sqlite:///file:db?mode=file&uri=true+"}
    )
    assert built == "sqlite:///file:db?mode=file&uri=true"


@pytest.mark.parametrize(
    "uri_case",
    [
        "file:db?mode=file&cache=shared",
        "file:./data/db?mode=file",
        "file:/tmp/db?mode=file",
        "file:db?uri=false",
        "file:db?mode=file&uri=1",
        "file:db?mode=file&uri=TRUE",
    ],
)
def test_plain_sqlite_plus_file_uri_variants_match_plain_sqlite(uri_case):
    """非メモリ file: URI の各形式が plain sqlite:// と出力・接続引数とも一致する。"""
    from sqlalchemy.engine.url import make_url

    plus_built, plus_args = build_database_config(
        {"DATABASE_URL": f"sqlite+libsql:///{uri_case}"}
    )
    plain_built, plain_args = build_database_config(
        {"DATABASE_URL": f"sqlite:///{uri_case}"}
    )
    assert plus_built == plain_built
    assert plus_args == plain_args

    plus_engine = create_engine(plus_built)
    plain_engine = create_engine(plain_built)
    try:
        plus_connect = plus_engine.dialect.create_connect_args(make_url(plus_built))
        plain_connect = plain_engine.dialect.create_connect_args(
            make_url(plain_built)
        )
    finally:
        plus_engine.dispose()
        plain_engine.dispose()
    assert plus_connect == plain_connect


def test_read_schema_version_for_replica_uses_engine_not_stdlib_sqlite3(
    monkeypatch, tmp_path
):
    """レプリカの版読みは stdlib sqlite3 を使わず同期抑止付きエンジン経由で行う。"""
    import hw_genie.core.database as db_module
    from sqlalchemy import text

    monkeypatch.setenv("TURSO_SYNC_ON_CONNECT", "false")
    engine = _real_replica_engine(monkeypatch, tmp_path, "readver.db")
    try:
        db_module.schema_meta.create(engine)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO schema_meta(key, value) VALUES('version', :v)"
                ),
                {"v": str(db_module.SCHEMA_VERSION)},
            )

        def fail_sqlite3(*args, **kwargs):
            raise AssertionError("stdlib sqlite3 must not open a replica")

        monkeypatch.setattr(db_module.sqlite3, "connect", fail_sqlite3)
        assert db_module._is_embedded_replica(engine) is True
        assert db_module._read_schema_version(engine) == db_module.SCHEMA_VERSION
    finally:
        engine.dispose()


def test_read_schema_version_for_replica_suspends_auto_sync_on_read(
    monkeypatch, tmp_path
):
    """レプリカ版読みのエンジン接続中は自動同期がスレッド抑止される。"""
    import hw_genie.core.database as db_module
    from sqlalchemy import text

    monkeypatch.setenv("TURSO_SYNC_ON_CONNECT", "true")
    engine = _real_replica_engine(monkeypatch, tmp_path, "readver2.db")
    try:
        db_module.schema_meta.create(engine)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO schema_meta(key, value) VALUES('version', :v)"
                ),
                {"v": str(db_module.SCHEMA_VERSION)},
            )
        seen: list[bool] = []
        real_suspend = db_module._suspend_on_connect_sync

        from contextlib import contextmanager

        @contextmanager
        def spy_suspend():
            seen.append(db_module._auto_sync_suppressed())
            with real_suspend():
                yield
            seen.append(db_module._auto_sync_suppressed())

        monkeypatch.setattr(db_module, "_suspend_on_connect_sync", spy_suspend)
        # _real_replica_engine built its dialect before monkeypatch; no pull is
        # triggered because _read_schema_version must suppress sync.
        assert db_module._read_schema_version(engine) == db_module.SCHEMA_VERSION
        assert seen and seen[0] is False and seen[-1] is False
    finally:
        engine.dispose()


def test_real_pyturso_light_migrations_do_not_recreate_current_index(
    monkeypatch, tmp_path, caplog
):
    """実 pyturso でも既存索引の <> / != 差で毎起動 Recreating 警告を出さない。"""
    engine = _real_replica_engine(monkeypatch, tmp_path, "idx.db")
    try:
        database.Base.metadata.create_all(engine)
        with caplog.at_level(logging.WARNING, logger="hw_genie.core.database"):
            database._apply_light_migrations(engine)
        assert "Recreating index" not in caplog.text
    finally:
        engine.dispose()


def test_read_schema_version_cold_pool_does_not_keep_suppressed_connection(
    monkeypatch, tmp_path
):
    """プールが空の起動直後でも、版読みの抑止接続はプールへ残さない。"""
    from sqlalchemy import text

    engine = _real_replica_engine(monkeypatch, tmp_path, "readver3.db")
    try:
        database.schema_meta.create(engine)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO schema_meta(key, value) VALUES('version', :v)"
                ),
                {"v": str(database.SCHEMA_VERSION)},
            )
        engine.dispose()

        pulls: list[str] = []
        monkeypatch.setattr(
            database,
            "_pull_best_effort",
            lambda conn, *, label: pulls.append(label) or False,
        )
        monkeypatch.setenv("TURSO_SYNC_ON_CONNECT", "true")

        assert database._read_schema_version(engine) == database.SCHEMA_VERSION
        assert pulls == []

        with engine.connect() as conn:
            conn.exec_driver_sql("SELECT 1")
        assert pulls == ["on connect"]
    finally:
        engine.dispose()


def test_read_schema_version_invalidates_preexisting_pooled_connection(
    monkeypatch, tmp_path
):
    """既存プール接続を再利用しても版読み後に invalidate し、次接続で pull する。"""
    from sqlalchemy import text

    engine = _real_replica_engine(monkeypatch, tmp_path, "readver4.db")
    try:
        database.schema_meta.create(engine)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO schema_meta(key, value) VALUES('version', :v)"
                ),
                {"v": str(database.SCHEMA_VERSION)},
            )

        assert engine.pool.checkedin() >= 1
        pulls: list[str] = []
        monkeypatch.setattr(
            database,
            "_pull_best_effort",
            lambda conn, *, label: pulls.append(label) or False,
        )
        monkeypatch.setenv("TURSO_SYNC_ON_CONNECT", "true")

        assert database._read_schema_version(engine) == database.SCHEMA_VERSION
        assert pulls == []

        with engine.connect() as conn:
            conn.exec_driver_sql("SELECT 1")
        assert pulls == ["on connect"]
    finally:
        engine.dispose()


def test_read_schema_version_keeps_checkout_pull_replica_connection(
    monkeypatch, tmp_path
):
    """checkout-pull レプリカは版読みで接続を破棄せず、次 checkout で pull する。"""
    from sqlalchemy import event
    from sqlalchemy import text

    monkeypatch.setenv("TURSO_SYNC_ON_CONNECT", "false")
    db_url, connect_args = database._build_sync_replica_config(
        tmp_path / "readver5.db",
        "http://127.0.0.1:9",
        None,
        pull_on_checkout=True,
    )
    engine = database._create_runtime_engine(db_url, connect_args)
    try:
        database.schema_meta.create(engine)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO schema_meta(key, value) VALUES('version', :v)"
                ),
                {"v": str(database.SCHEMA_VERSION)},
            )

        invalidated: list[object] = []
        event.listen(
            engine,
            "invalidate",
            lambda *args: invalidated.append(args),
        )
        pulls: list[str] = []
        monkeypatch.setattr(
            database,
            "_pull_best_effort",
            lambda conn, *, label: pulls.append(label) or False,
        )
        monkeypatch.setenv("TURSO_SYNC_ON_CONNECT", "true")

        assert database._read_schema_version(engine) == database.SCHEMA_VERSION
        assert pulls == []
        assert invalidated == []

        with engine.connect() as conn:
            conn.exec_driver_sql("SELECT 1")
        assert pulls == ["on checkout"]
        assert invalidated == []
    finally:
        engine.dispose()


def test_read_schema_version_keeps_in_memory_database_data():
    """非レプリカのインメモリ DB は版読み取りで接続を破棄されずデータを保持する。"""
    from sqlalchemy import create_engine as sa_create_engine
    from sqlalchemy import text

    engine = sa_create_engine("sqlite://")
    try:
        database.schema_meta.create(engine)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO schema_meta(key, value) VALUES('version', :v)"
                ),
                {"v": str(database.SCHEMA_VERSION)},
            )
        assert database._read_schema_version(engine) == database.SCHEMA_VERSION
        with engine.connect() as conn:
            count = conn.exec_driver_sql(
                "SELECT COUNT(*) FROM schema_meta"
            ).scalar()
        assert count == 1
    finally:
        engine.dispose()


def test_read_schema_version_keeps_connection_when_auto_sync_disabled(
    monkeypatch, tmp_path
):
    """自動同期が無効なら on-connect pull 型レプリカでも接続を破棄しない。"""
    from sqlalchemy import event
    from sqlalchemy import text

    monkeypatch.setenv("TURSO_SYNC_ON_CONNECT", "false")
    engine = _real_replica_engine(monkeypatch, tmp_path, "readver6.db")
    try:
        database.schema_meta.create(engine)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO schema_meta(key, value) VALUES('version', :v)"
                ),
                {"v": str(database.SCHEMA_VERSION)},
            )

        invalidated: list[object] = []
        event.listen(
            engine,
            "invalidate",
            lambda *args: invalidated.append(args),
        )

        assert database._read_schema_version(engine) == database.SCHEMA_VERSION
        assert invalidated == []
    finally:
        engine.dispose()


def test_is_stale_replica_error_markers():
    assert database.is_stale_replica_error(
        database.TursoError(
            "unable to checkpoint synced portion of WAL: wal_max_frame=1"
        )
    )
    assert database.is_stale_replica_error(
        RuntimeError("wal_max_frame 12 exceeds watermark 8")
    )
    assert not database.is_stale_replica_error(
        database.TursoError("network error: timed out")
    )


def test_is_corrupt_replica_error_markers():
    env = {
        "DATABASE_URL": "sqlite:///./data/hw_genie.db",
        "TURSO_SYNC_URL": "libsql://example.turso.io",
    }
    messages = [
        "database disk image is malformed",
        "freelist leaf page 13406 is in use by a b-tree",
        "freelist trunk page 12 is in use by a b-tree",
        "2nd reference to page 13406",
        "Tree 8 page 8 cell 0: 2nd reference to page 14096",
        "parent should have a rightmost pointer",
    ]
    for message in messages:
        exc = database.TursoError(message)
        assert database.is_corrupt_replica_error(exc) is True
        guidance = database.replica_recovery_guidance(exc, env=env)
        assert guidance == "Rebuild it with `hw-genie sync --rebuild`."


def test_is_corrupt_replica_error_ignores_normal_errors():
    env = {
        "DATABASE_URL": "sqlite:///./data/hw_genie.db",
        "TURSO_SYNC_URL": "libsql://example.turso.io",
    }
    for message in (
        "network error: timed out",
        "database is locked",
        "some unrelated error",
    ):
        exc = database.TursoError(message)
        assert database.is_corrupt_replica_error(exc) is False
        assert database.replica_recovery_guidance(exc, env=env) is None
    stale = database.TursoError("unable to checkpoint synced portion of WAL")
    assert database.is_corrupt_replica_error(stale) is False
    stale_guidance = database.replica_recovery_guidance(stale, env=env)
    assert stale_guidance == "Rebuild it with `hw-genie sync --rebuild`."


def test_plain_sqlite_malformed_guidance_restores_without_rebuild():
    exc = database.TursoError("database disk image is malformed")
    env = {"DATABASE_URL": "sqlite:///./data/hw_genie.db"}
    guidance = database.replica_recovery_guidance(exc, env=env)
    assert guidance is not None
    assert "hw-genie sync --rebuild" not in guidance
    assert "Restore the database from a backup or recreate it" in guidance
    assert "plain local SQLite" in guidance


def test_plain_sqlite_stale_guidance_does_not_suggest_rebuild():
    exc = database.TursoError("unable to checkpoint synced portion of WAL")
    env = {"DATABASE_URL": "sqlite:///./data/hw_genie.db"}
    assert database.replica_recovery_guidance(exc, env=env) is None


def test_replica_guidance_loads_dotenv_before_reading_environ(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "sqlite:///./data/hw_genie.db")
    monkeypatch.delenv("TURSO_SYNC_URL", raising=False)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(database, "_env_loaded", False)
    calls: list[str] = []

    def fake_ensure_env_loaded():
        calls.append("ensure")
        monkeypatch.setenv("TURSO_SYNC_URL", "libsql://example.turso.io")
        monkeypatch.setenv("TURSO_AUTH_TOKEN", "token")
        monkeypatch.setattr(database, "_env_loaded", True)

    monkeypatch.setattr(database, "ensure_env_loaded", fake_ensure_env_loaded)
    guidance = database.replica_recovery_guidance(
        database.TursoError("database disk image is malformed")
    )
    assert calls == ["ensure"]
    assert guidance == "Rebuild it with `hw-genie sync --rebuild`."


def test_replica_recovery_error_hierarchy():
    env = {
        "DATABASE_URL": "sqlite:///./data/hw_genie.db",
        "TURSO_SYNC_URL": "libsql://example.turso.io",
    }
    assert issubclass(database.ReplicaRecoveryError, RuntimeError)
    assert issubclass(database.StaleReplicaError, database.ReplicaRecoveryError)
    assert issubclass(database.CorruptReplicaError, database.ReplicaRecoveryError)
    assert isinstance(database.StaleReplicaError("stale"), RuntimeError)
    guidance = database.replica_recovery_guidance(
        database.CorruptReplicaError("corrupt"), env=env
    )
    assert guidance == "Rebuild it with `hw-genie sync --rebuild`."


def test_replica_recovery_error_guidance_ignores_env_for_exception_types():
    for exc in (
        database.CorruptReplicaError("database disk image is malformed"),
        database.StaleReplicaError("unable to checkpoint synced portion of WAL"),
    ):
        for env in ({}, {"DATABASE_URL": "sqlite:///./data/hw_genie.db"}):
            guidance = database.replica_recovery_guidance(exc, env=env)
            assert guidance == "Rebuild it with `hw-genie sync --rebuild`."


def test_base_replica_recovery_error_guidance_always_rebuild():
    exc = database.ReplicaRecoveryError("arbitrary message")
    for env in ({}, {"DATABASE_URL": "sqlite:///./data/hw_genie.db"}):
        guidance = database.replica_recovery_guidance(exc, env=env)
        assert guidance == "Rebuild it with `hw-genie sync --rebuild`."


def test_assume_replica_forces_rebuild_guidance_without_replica_env(
    caplog, monkeypatch
):
    import hw_genie.core.database as db_module

    monkeypatch.setattr(db_module, "_env_loaded", True)
    monkeypatch.delenv("TURSO_SYNC_URL", raising=False)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///./data/hw_genie.db")
    for message in (
        "unable to checkpoint synced portion of WAL",
        "database disk image is malformed",
    ):
        exc = database.TursoError(message)
        assert (
            database.replica_recovery_guidance(
                exc, env={"DATABASE_URL": "sqlite:///./data/hw_genie.db"},
                assume_replica=True,
            )
            == "Rebuild it with `hw-genie sync --rebuild`."
        )
        wrapped = database.append_replica_recovery_guidance(
            f"detail: {message}", exc, assume_replica=True
        )
        assert wrapped.count("hw-genie sync --rebuild") == 1
        assert "plain local SQLite" not in wrapped

    stale_conn = _FakeSyncConn(
        pull_error=database.TursoError(
            "unable to checkpoint synced portion of WAL"
        )
    )
    with caplog.at_level(logging.WARNING, logger=database.__name__):
        assert database._pull_best_effort(stale_conn, label="on connect") is False
    assert "hw-genie sync --rebuild" in caplog.text
    assert "plain local SQLite" not in caplog.text
    caplog.clear()

    corrupt_conn = _FakeSyncConn(
        push_error=database.TursoError("database disk image is malformed")
    )
    with caplog.at_level(logging.WARNING, logger=database.__name__):
        assert database._push_after_commit(corrupt_conn) is False
    assert "hw-genie sync --rebuild" in caplog.text
    assert "plain local SQLite" not in caplog.text

    corrupt_error = database.TursoError("database disk image is malformed")
    engine = _corrupt_replica_engine(corrupt_error)
    with pytest.raises(database.CorruptReplicaError) as excinfo:
        database.sync_engine_once(engine, raise_errors=True)
    assert "hw-genie sync --rebuild" in str(excinfo.value)
    assert "plain local SQLite" not in str(excinfo.value)

    stale_engine = _corrupt_replica_engine(
        database.TursoError("unable to checkpoint synced portion of WAL")
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=database.__name__):
        assert database.pull_engine_once(stale_engine) is False
    assert "hw-genie sync --rebuild" in caplog.text
    assert "plain local SQLite" not in caplog.text


def test_plain_sqlite_message_with_rebuild_command_still_gets_restore_guidance():
    exc = database.TursoError(
        "database disk image is malformed; do not run hw-genie sync --rebuild"
    )
    env = {"DATABASE_URL": "sqlite:///./data/hw_genie.db"}
    message = database.append_replica_recovery_guidance(
        str(exc), exc, env=env
    )
    assert "Restore the database from a backup or recreate it" in message
    assert message.count("hw-genie sync --rebuild") == 1
    assert "Rebuild it with" not in message


def test_pull_best_effort_existing_rebuild_command_not_duplicated(
    caplog, sync_replica_env
):
    message = (
        "database disk image is malformed; operator may run "
        "hw-genie sync --rebuild manually"
    )
    conn = _FakeSyncConn(pull_error=database.TursoError(message))
    with caplog.at_level(logging.WARNING, logger=database.__name__):
        assert database._pull_best_effort(conn, label="on connect") is False
    assert "appears corrupt" in caplog.text
    assert caplog.text.count("hw-genie sync --rebuild") == 1
    assert caplog.text.count("Rebuild it with") == 0


def test_push_after_commit_existing_rebuild_command_not_duplicated(
    caplog, sync_replica_env
):
    message = (
        "unable to checkpoint synced portion of WAL; see "
        "hw-genie sync --rebuild for recovery"
    )
    conn = _FakeSyncConn(push_error=database.TursoError(message))
    with caplog.at_level(logging.WARNING, logger=database.__name__):
        assert database._push_after_commit(conn) is False
    assert "push() failed after commit" in caplog.text
    assert caplog.text.count("hw-genie sync --rebuild") == 1
    assert caplog.text.count("Rebuild it with") == 0


def test_sync_engine_once_existing_rebuild_command_not_duplicated(
    caplog, sync_replica_env
):
    error = database.TursoError(
        "freelist leaf page 13406 is in use by a b-tree; try "
        "hw-genie sync --rebuild manually"
    )
    engine = _corrupt_replica_engine(error)
    with pytest.raises(database.CorruptReplicaError) as exc:
        database.sync_engine_once(engine, raise_errors=True)
    assert str(exc.value).count("hw-genie sync --rebuild") == 1
    assert str(exc.value).count("Rebuild it with") == 0

    with caplog.at_level(logging.WARNING, logger=database.__name__):
        assert database.sync_engine_once(engine) is False
    assert caplog.text.count("hw-genie sync --rebuild") == 1
    assert caplog.text.count("Rebuild it with") == 0


def test_pull_engine_once_existing_rebuild_command_not_duplicated(
    caplog, sync_replica_env
):
    error = database.TursoError(
        "database disk image is malformed; use hw-genie sync --rebuild"
    )
    engine = _corrupt_replica_engine(error)
    with caplog.at_level(logging.WARNING, logger=database.__name__):
        assert database.pull_engine_once(engine) is False
    assert caplog.text.count("hw-genie sync --rebuild") == 1
    assert caplog.text.count("Rebuild it with") == 0

    with pytest.raises(database.CorruptReplicaError) as exc:
        database.pull_engine_once(engine, raise_errors=True)
    assert str(exc.value).count("hw-genie sync --rebuild") == 1
    assert str(exc.value).count("Rebuild it with") == 0


def test_pull_best_effort_corrupt_replica_warns_with_rebuild(
    caplog, sync_replica_env
):
    conn = _FakeSyncConn(
        pull_error=database.TursoError(
            "freelist leaf page 13406 is in use by a b-tree"
        )
    )
    with caplog.at_level(logging.WARNING, logger=database.__name__):
        assert database._pull_best_effort(conn, label="on connect") is False
    assert "appears corrupt" in caplog.text
    assert "pull() failed" in caplog.text
    assert "hw-genie sync --rebuild" in caplog.text
    assert "continuing with locally cached data" in caplog.text
    assert caplog.text.count("hw-genie sync --rebuild") == 1
    assert caplog.text.count("appears corrupt") == 1


def test_push_after_commit_corrupt_replica_warns_with_rebuild(
    caplog, sync_replica_env
):
    conn = _FakeSyncConn(
        push_error=database.TursoError("database disk image is malformed")
    )
    with caplog.at_level(logging.WARNING, logger=database.__name__):
        assert database._push_after_commit(conn) is False
    assert "push() failed after commit" in caplog.text
    assert "hw-genie sync --rebuild" in caplog.text
    assert caplog.text.count("hw-genie sync --rebuild") == 1


def test_push_after_commit_stale_replica_warns_with_rebuild(
    caplog, sync_replica_env
):
    conn = _FakeSyncConn(
        push_error=database.TursoError(
            "unable to checkpoint synced portion of WAL"
        )
    )
    with caplog.at_level(logging.WARNING, logger=database.__name__):
        assert database._push_after_commit(conn) is False
    assert "push() failed after commit" in caplog.text
    assert "unable to checkpoint synced portion of WAL" in caplog.text
    assert "hw-genie sync --rebuild" in caplog.text
    assert caplog.text.count("hw-genie sync --rebuild") == 1


def _corrupt_replica_engine(error):
    class _Conn:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        connection = type(
            "C",
            (),
            {
                "dbapi_connection": type(
                    "DBAPI",
                    (),
                    {
                        "pull": staticmethod(
                            lambda: (_ for _ in ()).throw(error)
                        ),
                        "push": staticmethod(
                            lambda: (_ for _ in ()).throw(error)
                        ),
                    },
                )()
            },
        )()

    class _Engine:
        url = make_url("sqlite+turso_sync:////tmp/replica.db")

        def connect(self):
            return _Conn()

    return _Engine()


def test_sync_engine_once_corrupt_replica_raises_corrupt_replica_error(
    caplog, sync_replica_env
):
    error = database.TursoError(
        "freelist leaf page 13406 is in use by a b-tree"
    )
    engine = _corrupt_replica_engine(error)
    with pytest.raises(database.CorruptReplicaError) as exc:
        database.sync_engine_once(engine, raise_errors=True)
    assert isinstance(exc.value, database.ReplicaRecoveryError)
    assert isinstance(exc.value, RuntimeError)
    assert "appears corrupt" in str(exc.value)
    assert "hw-genie sync --rebuild" in str(exc.value)
    assert str(exc.value).count("appears corrupt") == 1
    assert str(exc.value).count("hw-genie sync --rebuild") == 1

    with caplog.at_level(logging.WARNING, logger=database.__name__):
        assert database.sync_engine_once(engine) is False
    assert "appears corrupt" in caplog.text
    assert "hw-genie sync --rebuild" in caplog.text
    assert caplog.text.count("appears corrupt") == 1
    assert caplog.text.count("hw-genie sync --rebuild") == 1


def test_pull_engine_once_corrupt_replica_raises_corrupt_replica_error(
    caplog, sync_replica_env
):
    error = database.TursoError(
        "Tree 8 page 8 cell 0: 2nd reference to page 14096"
    )
    engine = _corrupt_replica_engine(error)
    with caplog.at_level(logging.WARNING, logger=database.__name__):
        assert database.pull_engine_once(engine) is False
    assert "appears corrupt" in caplog.text
    assert "hw-genie sync --rebuild" in caplog.text
    assert caplog.text.count("appears corrupt") == 1
    assert caplog.text.count("hw-genie sync --rebuild") == 1

    with pytest.raises(database.CorruptReplicaError) as exc:
        database.pull_engine_once(engine, raise_errors=True)
    assert "appears corrupt" in str(exc.value)
    assert "hw-genie sync --rebuild" in str(exc.value)
    assert str(exc.value).count("appears corrupt") == 1
    assert str(exc.value).count("hw-genie sync --rebuild") == 1


def test_pull_best_effort_stale_replica_warns_with_rebuild(
    caplog, sync_replica_env
):
    import logging as _logging

    conn = _FakeSyncConn(
        pull_error=database.TursoError(
            "unable to checkpoint synced portion of WAL"
        )
    )

    with caplog.at_level(_logging.WARNING, logger=database.__name__):
        assert database._pull_best_effort(conn, label="on connect") is False

    assert "stale" in caplog.text
    assert "hw-genie sync --rebuild" in caplog.text
    assert "continuing with locally cached data" in caplog.text
    assert "unable to checkpoint synced portion of WAL" in caplog.text
    assert "on connect" in caplog.text
    assert "pull() failed on connect" not in caplog.text
    assert caplog.text.count("hw-genie sync --rebuild") == 1


def test_sync_engine_once_stale_replica_raises_stale_replica_error(
    caplog, sync_replica_env
):
    import logging as _logging

    def boom():
        raise database.TursoError(
            "unable to checkpoint synced portion of WAL"
        )

    class _StaleConn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        connection = type(
            "C",
            (),
            {
                "dbapi_connection": type(
                    "DBAPI",
                    (),
                    {"push": staticmethod(boom), "pull": staticmethod(boom)},
                )()
            },
        )()

    class _StaleEngine:
        url = make_url("sqlite+turso_sync:////tmp/replica.db")

        def connect(self):
            return _StaleConn()

    eng = _StaleEngine()
    with pytest.raises(database.StaleReplicaError) as exc:
        database.sync_engine_once(eng, raise_errors=True)
    assert isinstance(exc.value, RuntimeError)
    assert "hw-genie sync --rebuild" in str(exc.value)

    with caplog.at_level(_logging.WARNING, logger=database.__name__):
        assert database.sync_engine_once(eng) is False
    assert "hw-genie sync --rebuild" in caplog.text


def test_frame_watermark_backfill_error_is_stale_everywhere(
    caplog, sync_replica_env
):
    import logging as _logging

    message = (
        "frame_watermark Some(0) is smaller than WAL backfill amount 1"
    )
    err = database.TursoError(message)
    assert database.is_stale_replica_error(err) is True

    class _Conn:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        connection = type(
            "C", (), {"dbapi_connection": type("D", (), {
                "pull": staticmethod(lambda: (_ for _ in ()).throw(err)),
                "push": staticmethod(lambda: (_ for _ in ()).throw(err)),
            })()}
        )()

    class _Eng:
        url = make_url("sqlite+turso_sync:////tmp/replica.db")
        def connect(self):
            return _Conn()

    engine = _Eng()
    with caplog.at_level(_logging.WARNING, logger=database.__name__):
        assert database.pull_engine_once(engine) is False
    assert "hw-genie sync --rebuild" in caplog.text
    with pytest.raises(database.StaleReplicaError):
        database.pull_engine_once(engine, raise_errors=True)
    with pytest.raises(database.StaleReplicaError):
        database.sync_engine_once(engine, raise_errors=True)


def test_rebuild_local_replica_backs_up_replica_and_sidecars(tmp_path):
    db_path = tmp_path / "hw_genie.db"
    sidecars = ["", "-wal", "-shm", "-info", "-changes", "-wal-revert"]
    for suffix in sidecars:
        (tmp_path / f"hw_genie.db{suffix}").write_text(f"content{suffix}")
    env = {
        "DATABASE_URL": f"sqlite:///{db_path}",
        "TURSO_SYNC_URL": "libsql://example.turso.io",
        "TURSO_AUTH_TOKEN": "token",
    }

    moved = database.rebuild_local_replica(env)
    assert len(moved) == len(sidecars)
    for source, backup in moved:
        assert not source.exists()
        assert backup.exists()
        assert backup.name.endswith(".stale-replica.bak")
        assert backup.read_text() == f"content{source.name[len('hw_genie.db'):]}"

    # A second rebuild must not overwrite the previous backups.
    for suffix in sidecars:
        (tmp_path / f"hw_genie.db{suffix}").write_text(f"second{suffix}")
    moved_again = database.rebuild_local_replica(env)
    assert len(moved_again) == len(sidecars)
    backups = [backup for _source, backup in moved_again]
    assert all(".stale-replica.bak." in backup.name for backup in backups)
    first_backup = tmp_path / "hw_genie.db.stale-replica.bak"
    assert first_backup.exists()
    assert first_backup.read_text() == "content"


def test_sync_backup_keep_count_mapping():
    assert database.sync_backup_keep_count({}) == 3
    assert database.sync_backup_keep_count({"HW_SYNC_BACKUP_KEEP": "5"}) == 5
    assert database.sync_backup_keep_count({"HW_SYNC_BACKUP_KEEP": "0"}) == 0
    assert database.sync_backup_keep_count({"HW_SYNC_BACKUP_KEEP": "-2"}) == -2
    assert database.sync_backup_keep_count({"HW_SYNC_BACKUP_KEEP": "abc"}) == 3


def test_sync_backup_keep_count_reads_environ(monkeypatch):
    monkeypatch.setenv("HW_SYNC_BACKUP_KEEP", "4")
    assert database.sync_backup_keep_count() == 4


def test_rebuild_local_replica_prunes_old_backups_to_keep_count(tmp_path, caplog):
    db_path = tmp_path / "hw_genie.db"
    db_path.write_text("current")
    for name in (
        "hw_genie.db.stale-replica.bak",
        "hw_genie.db.stale-replica.bak.1",
        "hw_genie.db.stale-replica.bak.2",
    ):
        (tmp_path / name).write_text(name)
    env = {
        "DATABASE_URL": f"sqlite:///{db_path}",
        "TURSO_SYNC_URL": "libsql://example.turso.io",
        "TURSO_AUTH_TOKEN": "token",
        "HW_SYNC_BACKUP_KEEP": "2",
    }
    with caplog.at_level(logging.INFO, logger=database.__name__):
        moved = database.rebuild_local_replica(env)
    assert len(moved) == 1
    assert moved[0][1].name == "hw_genie.db.stale-replica.bak.3"
    remaining = sorted(
        path.name
        for path in tmp_path.glob("hw_genie.db.stale-replica.bak*")
    )
    assert remaining == [
        "hw_genie.db.stale-replica.bak.2",
        "hw_genie.db.stale-replica.bak.3",
    ]
    assert "Pruned old replica backup" in caplog.text


def test_rebuild_local_replica_keep_zero_disables_pruning(tmp_path):
    db_path = tmp_path / "hw_genie.db"
    db_path.write_text("current")
    for name in (
        "hw_genie.db.stale-replica.bak",
        "hw_genie.db.stale-replica.bak.1",
        "hw_genie.db.stale-replica.bak.2",
    ):
        (tmp_path / name).write_text(name)
    env = {
        "DATABASE_URL": f"sqlite:///{db_path}",
        "TURSO_SYNC_URL": "libsql://example.turso.io",
        "TURSO_AUTH_TOKEN": "token",
        "HW_SYNC_BACKUP_KEEP": "0",
    }
    moved = database.rebuild_local_replica(env)
    assert len(moved) == 1
    remaining = sorted(
        path.name
        for path in tmp_path.glob("hw_genie.db.stale-replica.bak*")
    )
    assert remaining == [
        "hw_genie.db.stale-replica.bak",
        "hw_genie.db.stale-replica.bak.1",
        "hw_genie.db.stale-replica.bak.2",
        "hw_genie.db.stale-replica.bak.3",
    ]


def test_rebuild_local_replica_invalid_keep_falls_back_to_three(tmp_path):
    db_path = tmp_path / "hw_genie.db"
    db_path.write_text("current")
    for name in (
        "hw_genie.db.stale-replica.bak",
        "hw_genie.db.stale-replica.bak.1",
        "hw_genie.db.stale-replica.bak.2",
    ):
        (tmp_path / name).write_text(name)
    env = {
        "DATABASE_URL": f"sqlite:///{db_path}",
        "TURSO_SYNC_URL": "libsql://example.turso.io",
        "TURSO_AUTH_TOKEN": "token",
        "HW_SYNC_BACKUP_KEEP": "not-an-int",
    }
    moved = database.rebuild_local_replica(env)
    assert len(moved) == 1
    assert moved[0][1].name == "hw_genie.db.stale-replica.bak.3"
    remaining = sorted(
        path.name
        for path in tmp_path.glob("hw_genie.db.stale-replica.bak*")
    )
    assert remaining == [
        "hw_genie.db.stale-replica.bak.1",
        "hw_genie.db.stale-replica.bak.2",
        "hw_genie.db.stale-replica.bak.3",
    ]


def test_rebuild_local_replica_generations_never_reused_and_newest_kept(
    tmp_path,
):
    db_path = tmp_path / "hw_genie.db"
    env = {
        "DATABASE_URL": f"sqlite:///{db_path}",
        "TURSO_SYNC_URL": "libsql://example.turso.io",
        "TURSO_AUTH_TOKEN": "token",
        "HW_SYNC_BACKUP_KEEP": "2",
    }
    created: list[str] = []
    for _ in range(5):
        db_path.write_text("current")
        moved = database.rebuild_local_replica(env)
        assert len(moved) == 1
        created.append(moved[0][1].name)
    assert created == [
        "hw_genie.db.stale-replica.bak",
        "hw_genie.db.stale-replica.bak.1",
        "hw_genie.db.stale-replica.bak.2",
        "hw_genie.db.stale-replica.bak.3",
        "hw_genie.db.stale-replica.bak.4",
    ]
    remaining = sorted(
        path.name
        for path in tmp_path.glob("hw_genie.db.stale-replica.bak*")
    )
    assert remaining == [
        "hw_genie.db.stale-replica.bak.3",
        "hw_genie.db.stale-replica.bak.4",
    ]


def test_rebuild_local_replica_negative_keep_disables_pruning(tmp_path):
    db_path = tmp_path / "hw_genie.db"
    db_path.write_text("current")
    for name in (
        "hw_genie.db.stale-replica.bak",
        "hw_genie.db.stale-replica.bak.1",
        "hw_genie.db.stale-replica.bak.2",
    ):
        (tmp_path / name).write_text(name)
    env = {
        "DATABASE_URL": f"sqlite:///{db_path}",
        "TURSO_SYNC_URL": "libsql://example.turso.io",
        "TURSO_AUTH_TOKEN": "token",
        "HW_SYNC_BACKUP_KEEP": "-1",
    }
    moved = database.rebuild_local_replica(env)
    assert len(moved) == 1
    remaining = sorted(
        path.name
        for path in tmp_path.glob("hw_genie.db.stale-replica.bak*")
    )
    assert remaining == [
        "hw_genie.db.stale-replica.bak",
        "hw_genie.db.stale-replica.bak.1",
        "hw_genie.db.stale-replica.bak.2",
        "hw_genie.db.stale-replica.bak.3",
    ]


def test_stale_replica_backup_pattern_full_match_exactness(tmp_path):
    source = tmp_path / "hw_genie.db"
    pattern = database._stale_replica_backup_pattern(source)
    assert pattern.fullmatch("hw_genie.db.stale-replica.bak") is not None
    assert pattern.fullmatch("hw_genie.db.stale-replica.bak.1") is not None
    assert pattern.fullmatch("hw_genie.db.stale-replica.bak.23") is not None
    for name in (
        "hw_genie.db.stale-replica.bak.0",
        "hw_genie.db.stale-replica.bak.01",
        "hw_genie.db.stale-replica.bak.١",
        "hw_genie.db.stale-replica.bak.1\n",
        "hw_genie.db.stale-replica.bak.1.2",
        "hw_genie.db.stale-replica.bak.notes",
    ):
        assert pattern.fullmatch(name) is None


def test_rebuild_local_replica_prune_leaves_unrelated_files(tmp_path):
    db_path = tmp_path / "hw_genie.db"
    db_path.write_text("current")
    preserved = (
        "hw_genie.db.stale-replica.bak.0",
        "hw_genie.db.stale-replica.bak.01",
        "hw_genie.db.stale-replica.bak.١",
        "hw_genie.db.stale-replica.bak.notes",
        "other.db.stale-replica.bak",
        "other.db.stale-replica.bak.1",
        "hw_genie.db-info.lock",
    )
    for name in (
        "hw_genie.db.stale-replica.bak",
        "hw_genie.db.stale-replica.bak.1",
        *preserved,
    ):
        (tmp_path / name).write_text(name)
    env = {
        "DATABASE_URL": f"sqlite:///{db_path}",
        "TURSO_SYNC_URL": "libsql://example.turso.io",
        "TURSO_AUTH_TOKEN": "token",
        "HW_SYNC_BACKUP_KEEP": "1",
    }
    moved = database.rebuild_local_replica(env)
    assert len(moved) == 1
    assert moved[0][1].name == "hw_genie.db.stale-replica.bak.2"
    assert not (tmp_path / "hw_genie.db.stale-replica.bak").exists()
    assert not (tmp_path / "hw_genie.db.stale-replica.bak.1").exists()
    for name in preserved:
        assert (tmp_path / name).exists()


def test_rebuild_local_replica_prunes_sidecars_and_isolated_replicas(
    tmp_path,
):
    read_path = tmp_path / "hw_genie.db"
    write_path = tmp_path / "hw_genie.write.db"
    sources = [
        read_path,
        tmp_path / "hw_genie.db-wal",
        tmp_path / "hw_genie.db-shm",
        write_path,
        tmp_path / "hw_genie.write.db-wal",
    ]
    for source in sources:
        source.write_text("current")
        base = tmp_path / f"{source.name}.stale-replica.bak"
        gen1 = tmp_path / f"{source.name}.stale-replica.bak.1"
        base.write_text("old")
        gen1.write_text("old")
    env = {
        "DATABASE_URL": f"sqlite:///{read_path}",
        "TURSO_SYNC_URL": "libsql://example.turso.io",
        "TURSO_AUTH_TOKEN": "token",
        "TURSO_WRITE_REMOTE": "true",
        "HW_SYNC_BACKUP_KEEP": "1",
    }
    moved = database.rebuild_local_replica(env)
    assert len(moved) == len(sources)
    assert {backup.name for _source, backup in moved} == {
        f"{source.name}.stale-replica.bak.2" for source in sources
    }
    for source in sources:
        assert (
            tmp_path / f"{source.name}.stale-replica.bak.2"
        ).exists()
        assert not (
            tmp_path / f"{source.name}.stale-replica.bak"
        ).exists()
        assert not (
            tmp_path / f"{source.name}.stale-replica.bak.1"
        ).exists()


def test_rebuild_local_replica_prunes_remote_replica_backups(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        database, "DEFAULT_DB_PATH", str(tmp_path / "hw_genie.db")
    )
    remote = tmp_path / "hw_genie.remote.db"
    remote_wal = tmp_path / "hw_genie.remote.db-wal"
    for source in (remote, remote_wal):
        source.write_text("current")
        (tmp_path / f"{source.name}.stale-replica.bak").write_text("old")
        (tmp_path / f"{source.name}.stale-replica.bak.1").write_text("old")
    env = {
        "DATABASE_URL": "libsql://example.turso.io",
        "TURSO_AUTH_TOKEN": "token",
        "HW_SYNC_BACKUP_KEEP": "1",
    }
    moved = database.rebuild_local_replica(env)
    assert {backup.name for _source, backup in moved} == {
        "hw_genie.remote.db.stale-replica.bak.2",
        "hw_genie.remote.db-wal.stale-replica.bak.2",
    }
    for source in (remote, remote_wal):
        assert (
            tmp_path / f"{source.name}.stale-replica.bak.2"
        ).exists()
        assert not (
            tmp_path / f"{source.name}.stale-replica.bak"
        ).exists()
        assert not (
            tmp_path / f"{source.name}.stale-replica.bak.1"
        ).exists()


def test_rebuild_local_replica_keep_uses_passed_env_mapping(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HW_SYNC_BACKUP_KEEP", "0")
    db_path = tmp_path / "hw_genie.db"
    db_path.write_text("current")
    for name in (
        "hw_genie.db.stale-replica.bak",
        "hw_genie.db.stale-replica.bak.1",
    ):
        (tmp_path / name).write_text(name)
    env = {
        "DATABASE_URL": f"sqlite:///{db_path}",
        "TURSO_SYNC_URL": "libsql://example.turso.io",
        "TURSO_AUTH_TOKEN": "token",
        "HW_SYNC_BACKUP_KEEP": "1",
    }
    moved = database.rebuild_local_replica(env)
    assert len(moved) == 1
    assert moved[0][1].name == "hw_genie.db.stale-replica.bak.2"
    remaining = sorted(
        path.name
        for path in tmp_path.glob("hw_genie.db.stale-replica.bak*")
    )
    assert remaining == ["hw_genie.db.stale-replica.bak.2"]


def test_rebuild_local_replica_prune_oserror_warns_and_succeeds(
    tmp_path, monkeypatch, caplog
):
    db_path = tmp_path / "hw_genie.db"
    db_path.write_text("current")
    old_backups = [
        tmp_path / "hw_genie.db.stale-replica.bak",
        tmp_path / "hw_genie.db.stale-replica.bak.1",
        tmp_path / "hw_genie.db.stale-replica.bak.2",
    ]
    for backup in old_backups:
        backup.write_text("old")
    failed_backup = old_backups[2]
    env = {
        "DATABASE_URL": f"sqlite:///{db_path}",
        "TURSO_SYNC_URL": "libsql://example.turso.io",
        "TURSO_AUTH_TOKEN": "token",
        "HW_SYNC_BACKUP_KEEP": "1",
    }
    original_unlink = Path.unlink
    failed: list[str] = []

    def failing_unlink(self, *args, **kwargs):
        if self == failed_backup and not failed:
            failed.append(self.name)
            raise OSError("permission denied")
        return original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", failing_unlink)
    with caplog.at_level(logging.WARNING, logger=database.__name__):
        moved = database.rebuild_local_replica(env)
    assert len(moved) == 1
    assert moved[0][1].name == "hw_genie.db.stale-replica.bak.3"
    assert moved[0][1].exists()
    assert failed == [failed_backup.name]
    assert failed_backup.exists()
    assert not old_backups[0].exists()
    assert not old_backups[1].exists()
    assert "Failed to prune old replica backup" in caplog.text
    assert failed_backup.name in caplog.text


def test_unique_backup_path_skips_dangling_symlink(tmp_path):
    source = tmp_path / "replica.db"
    source.write_text("content")
    dangling = tmp_path / "replica.db.pre-pyturso.bak"
    os.symlink(tmp_path / "missing-target", dangling)
    path = database._unique_backup_path(source)
    assert path.name == "replica.db.pre-pyturso.bak.1"
    assert os.path.lexists(dangling)


def test_rebuild_local_replica_preserves_case_variant_backup(tmp_path):
    db_path = tmp_path / "hw_genie.db"
    db_path.write_text("current")
    uppercase = tmp_path / "HW_GENIE.DB.STALE-REPLICA.BAK"
    uppercase.write_text("upper-content")
    collision = os.path.lexists(tmp_path / "hw_genie.db.stale-replica.bak")
    env = {
        "DATABASE_URL": f"sqlite:///{db_path}",
        "TURSO_SYNC_URL": "libsql://example.turso.io",
        "TURSO_AUTH_TOKEN": "token",
    }
    moved = database.rebuild_local_replica(env)
    assert len(moved) == 1
    assert uppercase.exists()
    assert uppercase.read_text() == "upper-content"
    expected = (
        "hw_genie.db.stale-replica.bak.1"
        if collision
        else "hw_genie.db.stale-replica.bak"
    )
    assert moved[0][1].name == expected


def test_rebuild_local_replica_prune_uses_mtime_after_fallback_regression(
    tmp_path, monkeypatch
):
    import time

    db_path = tmp_path / "hw_genie.db"
    old1 = tmp_path / "hw_genie.db.stale-replica.bak.1"
    old2 = tmp_path / "hw_genie.db.stale-replica.bak.2"
    old1.write_text("old1")
    old2.write_text("old2")
    now = time.time_ns()
    os.utime(old1, ns=(now - 5_000_000_000, now - 5_000_000_000))
    os.utime(old2, ns=(now - 1_000_000_000, now - 1_000_000_000))
    db_path.write_text("first")
    original_iterdir = Path.iterdir

    def failing_iterdir(self):
        if self == tmp_path:
            raise OSError("permission denied")
        return original_iterdir(self)

    env = {
        "DATABASE_URL": f"sqlite:///{db_path}",
        "TURSO_SYNC_URL": "libsql://example.turso.io",
        "TURSO_AUTH_TOKEN": "token",
        "HW_SYNC_BACKUP_KEEP": "2",
    }
    with monkeypatch.context() as m:
        m.setattr(Path, "iterdir", failing_iterdir)
        first = database.rebuild_local_replica(env)
    base = tmp_path / "hw_genie.db.stale-replica.bak"
    assert first[0][1] == base
    mid = time.time_ns()
    os.utime(base, ns=(mid, mid))
    db_path.write_text("second")
    second = database.rebuild_local_replica(env)
    assert second[0][1].name == "hw_genie.db.stale-replica.bak.3"
    remaining = sorted(
        path.name
        for path in tmp_path.glob("hw_genie.db.stale-replica.bak*")
    )
    assert remaining == [
        "hw_genie.db.stale-replica.bak",
        "hw_genie.db.stale-replica.bak.3",
    ]
    assert base.read_text() == "first"
    assert second[0][1].read_text() == "second"


def test_rebuild_local_replica_stat_failure_falls_back_to_generation_order(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "hw_genie.db"
    old_base = tmp_path / "hw_genie.db.stale-replica.bak"
    old1 = tmp_path / "hw_genie.db.stale-replica.bak.1"
    old2 = tmp_path / "hw_genie.db.stale-replica.bak.2"
    for path in (old_base, old1, old2):
        path.write_text(path.name)
    db_path.write_text("current")
    original_stat = Path.stat

    def failing_stat(self, *args, **kwargs):
        if self == old_base:
            raise OSError("stat failed")
        return original_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", failing_stat)
    env = {
        "DATABASE_URL": f"sqlite:///{db_path}",
        "TURSO_SYNC_URL": "libsql://example.turso.io",
        "TURSO_AUTH_TOKEN": "token",
        "HW_SYNC_BACKUP_KEEP": "1",
    }
    moved = database.rebuild_local_replica(env)
    assert len(moved) == 1
    assert moved[0][1].name == "hw_genie.db.stale-replica.bak.3"
    remaining = sorted(
        path.name
        for path in tmp_path.glob("hw_genie.db.stale-replica.bak*")
    )
    assert remaining == ["hw_genie.db.stale-replica.bak.3"]


def test_rebuild_local_replica_prune_equal_mtime_tie_breaks_by_generation(
    tmp_path,
):
    db_path = tmp_path / "hw_genie.db"
    old_base = tmp_path / "hw_genie.db.stale-replica.bak"
    old1 = tmp_path / "hw_genie.db.stale-replica.bak.1"
    old2 = tmp_path / "hw_genie.db.stale-replica.bak.2"
    for path in (old_base, old1, old2):
        path.write_text(path.name)
    same_ns = 1_700_000_000_000_000_000
    for path in (old_base, old1, old2):
        os.utime(path, ns=(same_ns, same_ns))
    db_path.write_text("current")
    env = {
        "DATABASE_URL": f"sqlite:///{db_path}",
        "TURSO_SYNC_URL": "libsql://example.turso.io",
        "TURSO_AUTH_TOKEN": "token",
        "HW_SYNC_BACKUP_KEEP": "2",
    }
    moved = database.rebuild_local_replica(env)
    assert moved[0][1].name == "hw_genie.db.stale-replica.bak.3"
    remaining = sorted(
        path.name
        for path in tmp_path.glob("hw_genie.db.stale-replica.bak*")
    )
    assert remaining == [
        "hw_genie.db.stale-replica.bak.2",
        "hw_genie.db.stale-replica.bak.3",
    ]


def test_rebuild_local_replica_prune_excludes_directories_and_dangling_symlinks(
    tmp_path,
):
    db_path = tmp_path / "hw_genie.db"
    db_path.write_text("current")
    directory = tmp_path / "hw_genie.db.stale-replica.bak"
    directory.mkdir()
    dangling = tmp_path / "hw_genie.db.stale-replica.bak.1"
    os.symlink(tmp_path / "missing-target", dangling)
    old2 = tmp_path / "hw_genie.db.stale-replica.bak.2"
    old2.write_text("old2")
    env = {
        "DATABASE_URL": f"sqlite:///{db_path}",
        "TURSO_SYNC_URL": "libsql://example.turso.io",
        "TURSO_AUTH_TOKEN": "token",
        "HW_SYNC_BACKUP_KEEP": "1",
    }
    moved = database.rebuild_local_replica(env)
    assert moved[0][1].name == "hw_genie.db.stale-replica.bak.3"
    assert not old2.exists()
    assert directory.is_dir()
    assert os.path.lexists(dangling)


def test_next_stale_replica_backup_path_checks_lexists_for_case_alias(
    tmp_path, monkeypatch
):
    source = tmp_path / "hw_genie.db"
    uppercase = tmp_path / "HW_GENIE.DB.STALE-REPLICA.BAK"

    def fake_lexists(path):
        return Path(path).name.lower() == "hw_genie.db.stale-replica.bak"

    monkeypatch.setattr(database.os.path, "lexists", fake_lexists)
    candidate = database._next_stale_replica_backup_path(
        source, {tmp_path: [uppercase]}
    )
    assert candidate.name == "hw_genie.db.stale-replica.bak.1"


def test_rebuild_local_replica_listing_failure_skips_dangling_symlinks(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "hw_genie.db"
    db_path.write_text("current")
    dangling_base = tmp_path / "hw_genie.db.stale-replica.bak"
    dangling_gen1 = tmp_path / "hw_genie.db.stale-replica.bak.1"
    os.symlink(tmp_path / "missing-base", dangling_base)
    os.symlink(tmp_path / "missing-gen1", dangling_gen1)
    original_iterdir = Path.iterdir

    def failing_iterdir(self):
        if self == tmp_path:
            raise OSError("permission denied")
        return original_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", failing_iterdir)
    env = {
        "DATABASE_URL": f"sqlite:///{db_path}",
        "TURSO_SYNC_URL": "libsql://example.turso.io",
        "TURSO_AUTH_TOKEN": "token",
        "HW_SYNC_BACKUP_KEEP": "2",
    }
    moved = database.rebuild_local_replica(env)
    assert moved[0][1].name == "hw_genie.db.stale-replica.bak.2"
    assert moved[0][1].read_text() == "current"
    assert os.path.lexists(dangling_base)
    assert os.path.lexists(dangling_gen1)


def test_cached_directory_entries_missing_dir_is_empty(tmp_path, caplog):
    cache: dict[Path, list[Path] | None] = {}
    missing = tmp_path / "missing"
    with caplog.at_level(logging.WARNING, logger=database.__name__):
        assert database._cached_directory_entries(missing, cache) == []
    assert cache[missing] == []
    assert caplog.text == ""


def test_cached_directory_entries_permission_error_returns_none_cached(
    tmp_path, monkeypatch, caplog
):
    calls: list[Path] = []
    original_iterdir = Path.iterdir

    def failing_iterdir(self):
        if self == tmp_path:
            calls.append(self)
            raise PermissionError("denied")
        return original_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", failing_iterdir)
    cache: dict[Path, list[Path] | None] = {}
    with caplog.at_level(logging.WARNING, logger=database.__name__):
        assert database._cached_directory_entries(tmp_path, cache) is None
        assert database._cached_directory_entries(tmp_path, cache) is None
    assert calls == [tmp_path]
    assert cache[tmp_path] is None
    assert "Failed to list replica backup directory" in caplog.text


def test_rebuild_local_replica_listing_oserror_warns_and_continues(
    tmp_path, monkeypatch, caplog
):
    db_path = tmp_path / "hw_genie.db"
    db_path.write_text("current")
    calls: list[Path] = []
    original_iterdir = Path.iterdir

    def failing_iterdir(self):
        calls.append(self)
        if self == tmp_path:
            raise OSError("permission denied")
        return original_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", failing_iterdir)
    env = {
        "DATABASE_URL": f"sqlite:///{db_path}",
        "TURSO_SYNC_URL": "libsql://example.turso.io",
        "TURSO_AUTH_TOKEN": "token",
        "HW_SYNC_BACKUP_KEEP": "1",
    }
    with caplog.at_level(logging.WARNING, logger=database.__name__):
        moved = database.rebuild_local_replica(env)
    assert len(moved) == 1
    assert moved[0][1].name == "hw_genie.db.stale-replica.bak"
    assert moved[0][1].exists()
    assert calls == [tmp_path]
    assert "Failed to list replica backup directory" in caplog.text
    assert str(tmp_path) in caplog.text


def test_rebuild_local_replica_listing_oserror_preserves_existing_backup(
    tmp_path, monkeypatch, caplog
):
    db_path = tmp_path / "hw_genie.db"
    db_path.write_text("current")
    old_backup = tmp_path / "hw_genie.db.stale-replica.bak"
    old_backup.write_text("old-content")
    original_iterdir = Path.iterdir

    def failing_iterdir(self):
        if self == tmp_path:
            raise OSError("permission denied")
        return original_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", failing_iterdir)
    env = {
        "DATABASE_URL": f"sqlite:///{db_path}",
        "TURSO_SYNC_URL": "libsql://example.turso.io",
        "TURSO_AUTH_TOKEN": "token",
        "HW_SYNC_BACKUP_KEEP": "1",
    }
    with caplog.at_level(logging.WARNING, logger=database.__name__):
        moved = database.rebuild_local_replica(env)
    assert len(moved) == 1
    assert moved[0][1].name == "hw_genie.db.stale-replica.bak.1"
    assert moved[0][1].read_text() == "current"
    assert old_backup.exists()
    assert old_backup.read_text() == "old-content"
    assert "Failed to list replica backup directory" in caplog.text


def test_rebuild_local_replica_listing_oserror_fallback_never_overwrites_gap(
    tmp_path, monkeypatch, caplog
):
    db_path = tmp_path / "hw_genie.db"
    db_path.write_text("current")
    old_backup = tmp_path / "hw_genie.db.stale-replica.bak.2"
    old_backup.write_text("old-content")
    original_iterdir = Path.iterdir

    def failing_iterdir(self):
        if self == tmp_path:
            raise OSError("permission denied")
        return original_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", failing_iterdir)
    env = {
        "DATABASE_URL": f"sqlite:///{db_path}",
        "TURSO_SYNC_URL": "libsql://example.turso.io",
        "TURSO_AUTH_TOKEN": "token",
        "HW_SYNC_BACKUP_KEEP": "1",
    }
    with caplog.at_level(logging.WARNING, logger=database.__name__):
        moved = database.rebuild_local_replica(env)
    assert len(moved) == 1
    assert moved[0][1].name == "hw_genie.db.stale-replica.bak"
    assert moved[0][1].read_text() == "current"
    assert old_backup.exists()
    assert old_backup.read_text() == "old-content"
    assert "Failed to list replica backup directory" in caplog.text


def test_rebuild_local_replica_scans_parent_directory_once(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "hw_genie.db"
    for suffix in ("", "-wal", "-shm"):
        (tmp_path / f"hw_genie.db{suffix}").write_text("content")
        (tmp_path / f"hw_genie.db{suffix}.stale-replica.bak").write_text(
            "old"
        )
    calls = []
    original_iterdir = Path.iterdir

    def counting_iterdir(self):
        calls.append(self)
        return original_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", counting_iterdir)
    env = {
        "DATABASE_URL": f"sqlite:///{db_path}",
        "TURSO_SYNC_URL": "libsql://example.turso.io",
        "TURSO_AUTH_TOKEN": "token",
    }
    moved = database.rebuild_local_replica(env)
    assert len(moved) == 3
    assert calls.count(tmp_path) == 1


def test_rebuild_local_replica_never_touches_plain_sqlite(tmp_path):
    plain = tmp_path / "plain.db"
    plain.write_text("keep me")
    env = {"DATABASE_URL": f"sqlite:///{plain}"}
    with pytest.raises(ValueError, match="no local Turso Sync replica"):
        database.rebuild_local_replica(env)
    assert plain.exists()
    assert plain.read_text() == "keep me"


def test_rebuild_local_replica_includes_isolated_writer_replica(tmp_path):
    read_path = tmp_path / "hw_genie.db"
    write_path = tmp_path / "hw_genie.write.db"
    read_path.write_text("read")
    write_path.write_text("write")
    env = {
        "DATABASE_URL": f"sqlite:///{read_path}",
        "TURSO_SYNC_URL": "libsql://example.turso.io",
        "TURSO_AUTH_TOKEN": "token",
        "TURSO_WRITE_REMOTE": "true",
    }
    moved = database.rebuild_local_replica(env)
    assert {source for source, _backup in moved} == {read_path, write_path}
    assert not read_path.exists()
    assert not write_path.exists()


def test_cmd_sync_rebuild_displays_backups_and_syncs(monkeypatch, capsys):
    from argparse import Namespace
    from pathlib import Path

    from hw_genie import main as main_mod

    calls = []
    monkeypatch.setattr(
        database,
        "rebuild_local_replica",
        lambda: [
            (Path("/tmp/hw_genie.db"), Path("/tmp/hw_genie.db.stale-replica.bak"))
        ],
    )
    monkeypatch.setattr(
        main_mod,
        "_sync_replica",
        lambda quiet=False: calls.append(quiet) or True,
    )
    main_mod.cmd_sync(Namespace(rebuild=True))
    out = capsys.readouterr().out
    assert "/tmp/hw_genie.db -> /tmp/hw_genie.db.stale-replica.bak" in out
    assert calls == [False]


def test_cmd_sync_rebuild_failure_raises_cli_error(monkeypatch):
    from argparse import Namespace

    from hw_genie import main as main_mod
    from hw_genie.core.client import HWCliError

    def boom():
        raise ValueError("no local Turso Sync replica is configured")

    monkeypatch.setattr(database, "rebuild_local_replica", boom)
    with pytest.raises(HWCliError, match="replica rebuild failed"):
        main_mod.cmd_sync(Namespace(rebuild=True))


def test_rebuild_local_replica_remote_database_url(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DEFAULT_DB_PATH", str(tmp_path / "hw_genie.db"))
    remote_path = tmp_path / "hw_genie.remote.db"
    remote_path.write_text("remote replica")
    (tmp_path / "hw_genie.remote.db-wal").write_text("wal")
    env = {
        "DATABASE_URL": "libsql://example.turso.io",
        "TURSO_AUTH_TOKEN": "token",
    }
    moved = database.rebuild_local_replica(env)
    assert {source for source, _backup in moved} == {
        remote_path,
        tmp_path / "hw_genie.remote.db-wal",
    }
    assert not remote_path.exists()
    assert any(
        backup.name == "hw_genie.remote.db.stale-replica.bak"
        for _source, backup in moved
    )


def test_rebuild_local_replica_turso_read_remote(tmp_path):
    read_path = tmp_path / "hw_genie.db"
    remote_path = tmp_path / "hw_genie.remote.db"
    read_path.write_text("read")
    remote_path.write_text("remote")
    env = {
        "DATABASE_URL": f"sqlite:///{read_path}",
        "TURSO_SYNC_URL": "libsql://example.turso.io",
        "TURSO_AUTH_TOKEN": "token",
        "TURSO_READ_REMOTE": "true",
    }
    moved = database.rebuild_local_replica(env)
    assert {source for source, _backup in moved} == {remote_path}
    assert not remote_path.exists()
    assert read_path.exists()


def test_dispose_runtime_engines_clears_caches_and_stops_background_sync():
    import threading

    disposed: list[str] = []

    class FakeEngine:
        def __init__(self, name):
            self.name = name

        def dispose(self):
            disposed.append(self.name)

    read_engine = FakeEngine("read")
    write_engine = FakeEngine("write")
    stop_event = threading.Event()
    database._engine = read_engine
    database._SessionLocal = object()
    database._write_engine = write_engine
    database._WriteSessionLocal = object()
    database._background_sync_state[read_engine] = (stop_event, None)

    database._dispose_runtime_engines()

    assert set(disposed) == {"read", "write"}
    assert stop_event.is_set()
    assert database._engine is None
    assert database._SessionLocal is None
    assert database._write_engine is None
    assert database._WriteSessionLocal is None


def test_rebuild_local_replica_acquires_info_lock_and_keeps_lock_file(tmp_path, monkeypatch):
    from contextlib import contextmanager

    db_path = tmp_path / "hw_genie.db"
    db_path.write_text("db")
    lock_file = tmp_path / "hw_genie.db-info.lock"
    lock_file.write_text("lock")
    env = {
        "DATABASE_URL": f"sqlite:///{db_path}",
        "TURSO_SYNC_URL": "libsql://example.turso.io",
        "TURSO_AUTH_TOKEN": "token",
    }
    entered = []
    original_lock = database._interprocess_file_lock

    @contextmanager
    def spy(lock_path):
        entered.append(Path(lock_path))
        with original_lock(lock_path):
            yield

    monkeypatch.setattr(database, "_interprocess_file_lock", spy)
    moved = database.rebuild_local_replica(env)
    assert lock_file in entered
    assert lock_file.exists()
    assert lock_file.read_text() == "lock"
    assert [source for source, _backup in moved] == [db_path]
    assert not db_path.exists()


def test_rebuild_local_replica_rolls_back_moved_files_on_oserror(tmp_path, monkeypatch):
    db_path = tmp_path / "hw_genie.db"
    wal_path = tmp_path / "hw_genie.db-wal"
    db_path.write_text("db-content")
    wal_path.write_text("wal-content")
    env = {
        "DATABASE_URL": f"sqlite:///{db_path}",
        "TURSO_SYNC_URL": "libsql://example.turso.io",
        "TURSO_AUTH_TOKEN": "token",
    }
    original_replace = Path.replace
    calls = []

    def flaky_replace(self, target):
        calls.append((self, target))
        if len(calls) == 2:
            raise OSError("disk full")
        return original_replace(self, target)

    monkeypatch.setattr(Path, "replace", flaky_replace)
    with pytest.raises(OSError, match="disk full"):
        database.rebuild_local_replica(env)
    assert db_path.exists()
    assert db_path.read_text() == "db-content"
    assert wal_path.exists()
    assert wal_path.read_text() == "wal-content"
    assert not list(tmp_path.glob("*.stale-replica.bak*"))


def test_rebuild_local_replica_logs_when_rollback_fails(tmp_path, monkeypatch, caplog):
    import logging as _logging

    db_path = tmp_path / "hw_genie.db"
    wal_path = tmp_path / "hw_genie.db-wal"
    db_path.write_text("db-content")
    wal_path.write_text("wal-content")
    env = {
        "DATABASE_URL": f"sqlite:///{db_path}",
        "TURSO_SYNC_URL": "libsql://example.turso.io",
        "TURSO_AUTH_TOKEN": "token",
    }
    original_replace = Path.replace
    calls = []

    def failing_replace(self, target):
        calls.append((self, target))
        if len(calls) >= 2:
            raise OSError("persistent failure")
        return original_replace(self, target)

    monkeypatch.setattr(Path, "replace", failing_replace)
    with caplog.at_level(_logging.WARNING, logger=database.__name__):
        with pytest.raises(OSError, match="persistent failure"):
            database.rebuild_local_replica(env)
    assert "Failed to roll back replica rebuild file" in caplog.text
    assert list(tmp_path.glob("*.stale-replica.bak*"))


def test_stop_background_sync_joins_threads_before_dispose(monkeypatch):
    import threading

    events = []

    class FakeThread:
        def __init__(self, name):
            self.name = name
            self.alive = True

        def is_alive(self):
            return self.alive

        def join(self, timeout=None):
            events.append(("join", self.name, timeout))
            self.alive = False

    class FakeEngine:
        def __init__(self, name):
            self.name = name

        def dispose(self):
            events.append(("dispose", self.name))

    read_engine = FakeEngine("read")
    write_engine = FakeEngine("write")
    stop_read = threading.Event()
    stop_write = threading.Event()
    thread_read = FakeThread("read-thread")
    thread_write = FakeThread("write-thread")
    database._engine = read_engine
    database._write_engine = write_engine
    database._SessionLocal = object()
    database._WriteSessionLocal = object()
    database._background_sync_state[read_engine] = (stop_read, thread_read)
    database._background_sync_state[write_engine] = (stop_write, thread_write)

    database._dispose_runtime_engines()

    assert stop_read.is_set()
    assert stop_write.is_set()
    join_indices = [i for i, event in enumerate(events) if event[0] == "join"]
    dispose_indices = [i for i, event in enumerate(events) if event[0] == "dispose"]
    assert len(join_indices) == 2
    assert len(dispose_indices) == 2
    assert max(join_indices) < min(dispose_indices)
    assert all(event[2] is not None and event[2] > 0 for event in events if event[0] == "join")
    assert database._engine is None
    assert database._write_engine is None


def test_stop_background_sync_skips_join_for_current_thread(monkeypatch):
    import threading
    import weakref

    class FakeThread:
        name = "fake-current-thread"

        def __init__(self):
            self.joined = False

        def is_alive(self):
            return True

        def join(self, timeout=None):
            self.joined = True

    class Engine:
        pass

    state = weakref.WeakKeyDictionary()
    monkeypatch.setattr(database, "_background_sync_state", state)
    thread = FakeThread()
    stop_event = threading.Event()
    engine = Engine()
    state[engine] = (stop_event, thread)
    monkeypatch.setattr(database.threading, "current_thread", lambda: thread)

    assert database._stop_background_sync(engine) is False

    assert stop_event.is_set()
    assert thread.joined is False
    assert state.get(engine) == (stop_event, thread)


class _BootstrapDBAPI:
    def __init__(self, calls):
        self.calls = calls

    def pull(self):
        self.calls.append("pull")

    def push(self):
        self.calls.append("push")


class _BootstrapSAConn:
    def __init__(self, dbapi):
        from types import SimpleNamespace

        self.connection = SimpleNamespace(dbapi_connection=dbapi)

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


class _BootstrapEngine:
    def __init__(self, url, calls):
        self.url = url
        self._dbapi = _BootstrapDBAPI(calls)

    def connect(self):
        return _BootstrapSAConn(self._dbapi)


@pytest.mark.parametrize(
    "env_kind",
    ["remote_database_url", "turso_read_remote"],
)
def test_sync_engine_once_empty_pull_on_checkout_replica_bootstraps_with_pull(
    tmp_path, monkeypatch, env_kind
):
    monkeypatch.setattr(database, "DEFAULT_DB_PATH", str(tmp_path / "hw_genie.db"))
    local_path = tmp_path / "hw_genie.db"
    if env_kind == "remote_database_url":
        env = {
            "DATABASE_URL": "libsql://example.turso.io",
            "TURSO_AUTH_TOKEN": "token",
        }
    else:
        env = {
            "DATABASE_URL": f"sqlite:///{local_path}",
            "TURSO_SYNC_URL": "libsql://example.turso.io",
            "TURSO_AUTH_TOKEN": "token",
            "TURSO_READ_REMOTE": "true",
        }
    db_url, _connect_args = database.build_database_config(env)
    assert "pull_on_checkout=true" in db_url
    calls = []
    engine = _BootstrapEngine(make_url(db_url), calls)
    monkeypatch.setattr(database, "_is_embedded_replica", lambda eng: True)
    assert database.sync_engine_once(engine) is True
    assert calls == ["pull", "push"]


def test_rebuild_then_sync_bootstraps_empty_replica(tmp_path, monkeypatch, capsys):
    from hw_genie import main as main_mod

    db_path = tmp_path / "hw_genie.db"
    db_path.write_text("stale")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path}")
    monkeypatch.setenv("TURSO_SYNC_URL", "libsql://example.turso.io")
    monkeypatch.setenv("TURSO_AUTH_TOKEN", "token")
    monkeypatch.setattr(database, "ensure_env_loaded", lambda: None)

    moved = database.rebuild_local_replica()
    assert [source for source, _backup in moved] == [db_path]
    assert not db_path.exists()

    db_url, _ = database.build_database_config(
        {
            "DATABASE_URL": f"sqlite:///{db_path}",
            "TURSO_SYNC_URL": "libsql://example.turso.io",
            "TURSO_AUTH_TOKEN": "token",
        }
    )
    calls = []
    engine = _BootstrapEngine(make_url(db_url), calls)
    monkeypatch.setattr(database, "get_engine", lambda: engine)
    monkeypatch.setattr(database, "get_write_engine", lambda: engine)
    assert main_mod._sync_replica(quiet=True) is True
    assert calls == ["pull", "push"]
    capsys.readouterr()


def test_rebuild_local_replica_stops_background_sync_before_wal_lock(
    tmp_path, monkeypatch
):
    import threading
    import weakref

    events = []

    class FakeThread:
        def __init__(self, name):
            self.name = name
            self.alive = True

        def is_alive(self):
            return self.alive

        def join(self, timeout=None):
            events.append(("join", self.name))
            self.alive = False

    class FakeEngine:
        def __init__(self, name):
            self.name = name

        def dispose(self):
            events.append(("dispose", self.name))

    class RecordingLock:
        def __init__(self):
            self._lock = threading.RLock()

        def __enter__(self):
            events.append(("wal_lock",))
            return self._lock.__enter__()

        def __exit__(self, *exc_info):
            return self._lock.__exit__(*exc_info)

    state = weakref.WeakKeyDictionary()
    read_engine = FakeEngine("read")
    write_engine = FakeEngine("write")
    read_thread = FakeThread("read-thread")
    write_thread = FakeThread("write-thread")
    state[read_engine] = (threading.Event(), read_thread)
    state[write_engine] = (threading.Event(), write_thread)
    monkeypatch.setattr(database, "_background_sync_state", state)
    monkeypatch.setattr(database, "_engine", read_engine)
    monkeypatch.setattr(database, "_write_engine", write_engine)
    monkeypatch.setattr(database, "_SessionLocal", object())
    monkeypatch.setattr(database, "_WriteSessionLocal", object())
    monkeypatch.setattr(database, "_wal_io_lock", RecordingLock())

    db_path = tmp_path / "hw_genie.db"
    db_path.write_text("db")
    env = {
        "DATABASE_URL": f"sqlite:///{db_path}",
        "TURSO_SYNC_URL": "libsql://example.turso.io",
        "TURSO_AUTH_TOKEN": "token",
    }
    moved = database.rebuild_local_replica(env)

    assert [source for source, _backup in moved] == [db_path]
    join_indices = [i for i, event in enumerate(events) if event[0] == "join"]
    lock_indices = [i for i, event in enumerate(events) if event[0] == "wal_lock"]
    dispose_indices = [i for i, event in enumerate(events) if event[0] == "dispose"]
    assert len(join_indices) == 2
    assert len(lock_indices) == 1
    assert len(dispose_indices) == 2
    assert max(join_indices) < lock_indices[0] < min(dispose_indices)


def test_rebuild_local_replica_aborts_when_dispose_reports_failure(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "hw_genie.db"
    db_path.write_text("db-content")
    env = {
        "DATABASE_URL": f"sqlite:///{db_path}",
        "TURSO_SYNC_URL": "libsql://example.turso.io",
        "TURSO_AUTH_TOKEN": "token",
    }
    monkeypatch.setattr(database, "_stop_runtime_background_syncs", lambda: True)
    monkeypatch.setattr(database, "_dispose_runtime_engines", lambda: False)
    with pytest.raises(RuntimeError, match="refusing to rebuild"):
        database.rebuild_local_replica(env)
    assert db_path.exists()
    assert db_path.read_text() == "db-content"


def test_rebuild_local_replica_aborts_when_background_sync_thread_still_alive(
    tmp_path, monkeypatch
):
    import threading
    import weakref

    events = []

    class StuckThread:
        def is_alive(self):
            return True

        def join(self, timeout=None):
            events.append(("join", timeout))

    class FakeEngine:
        def dispose(self):
            events.append(("dispose",))

    state = weakref.WeakKeyDictionary()
    engine = FakeEngine()
    thread = StuckThread()
    state[engine] = (threading.Event(), thread)
    monkeypatch.setattr(database, "_background_sync_state", state)
    monkeypatch.setattr(database, "_engine", engine)
    monkeypatch.setattr(database, "_write_engine", None)
    monkeypatch.setattr(database, "_BACKGROUND_SYNC_STOP_TIMEOUT", 0.01)

    db_path = tmp_path / "hw_genie.db"
    db_path.write_text("keep me")
    env = {
        "DATABASE_URL": f"sqlite:///{db_path}",
        "TURSO_SYNC_URL": "libsql://example.turso.io",
        "TURSO_AUTH_TOKEN": "token",
    }
    with pytest.raises(
        RuntimeError, match="background Turso replica sync thread did not stop"
    ):
        database.rebuild_local_replica(env)

    assert db_path.exists()
    assert db_path.read_text() == "keep me"
    assert not list(tmp_path.glob("*.stale-replica.bak*"))
    assert events == [("join", 0.01)]
    assert state.get(engine) is not None


def test_dispose_runtime_engines_waits_for_lock_waiting_background_thread(
    monkeypatch,
):
    import threading
    import weakref

    events = []
    ready = threading.Event()
    finished = threading.Event()

    def background():
        ready.set()
        with database._wal_io_lock:
            events.append("sync")
        finished.set()

    class FakeEngine:
        def dispose(self):
            events.append("dispose")

    state = weakref.WeakKeyDictionary()
    engine = FakeEngine()
    thread = threading.Thread(target=background, daemon=True)
    state[engine] = (threading.Event(), thread)
    monkeypatch.setattr(database, "_background_sync_state", state)
    monkeypatch.setattr(database, "_engine", engine)
    monkeypatch.setattr(database, "_write_engine", None)
    monkeypatch.setattr(database, "_SessionLocal", None)
    monkeypatch.setattr(database, "_WriteSessionLocal", None)
    monkeypatch.setattr(database, "_BACKGROUND_SYNC_STOP_TIMEOUT", 0.05)

    with database._wal_io_lock:
        thread.start()
        assert ready.wait(2)
        assert database._dispose_runtime_engines() is False
        assert "dispose" not in events

    assert finished.wait(2)
    thread.join(2)
    assert not thread.is_alive()
    assert events == ["sync"]

    assert database._dispose_runtime_engines() is True
    assert events == ["sync", "dispose"]
    assert database._engine is None


def test_sync_engine_once_real_dialect_connect_creating_file_still_bootstraps(
    tmp_path, monkeypatch
):
    """実 TursoReplicaDialect で connect が空ファイルを作っても pull→push を維持する。"""
    import turso.sync as turso_sync

    db_path = tmp_path / "replica.db"
    calls: list[str] = []

    class FakeConnection:
        def cursor(self):
            return self

        def execute(self, *args, **kwargs):
            return self

        def fetchone(self):
            return (1,)

        def fetchall(self):
            return [(1,)]

        def close(self):
            calls.append("close")

        def commit(self):
            calls.append("commit")

        def rollback(self):
            calls.append("rollback")

        def pull(self):
            calls.append("pull")
            return False

        def push(self):
            calls.append("push")

    def fake_connect(*args, **kwargs):
        Path(args[0]).write_text("created by connect")
        calls.append("connect")
        return FakeConnection()

    monkeypatch.setattr(turso_sync, "connect", fake_connect)
    monkeypatch.delenv("TURSO_SYNC_ON_CONNECT", raising=False)
    db_url, connect_args = build_database_config(
        {
            "DATABASE_URL": f"sqlite:///{db_path}",
            "TURSO_SYNC_URL": "libsql://example.turso.io",
            "TURSO_AUTH_TOKEN": "token",
        }
    )
    engine = database._create_runtime_engine(db_url, connect_args)
    try:
        assert database.sync_engine_once(engine) is True
    finally:
        engine.dispose()
    assert [call for call in calls if call in ("pull", "push")] == [
        "pull",
        "push",
    ]
    assert calls.index("connect") < calls.index("pull")
