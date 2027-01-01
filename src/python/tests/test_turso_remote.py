import logging
import sqlite3
import types
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
import turso_serverless  # type: ignore[import-untyped]
import turso_serverless.connection  # type: ignore[import-untyped]
import yaml  # type: ignore[import-untyped]
from sqlalchemy import create_engine
from sqlalchemy.engine.url import make_url
from sqlalchemy.exc import IntegrityError as SAIntegrityError
from sqlalchemy.exc import OperationalError as SAOperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool
from turso_serverless.protocol import ProtocolError, ServerError  # type: ignore[import-untyped]
from turso_serverless.session import StmtResult  # type: ignore[import-untyped]

from hw_genie.core import database
from hw_genie.core.database import (
    TursoRemoteDialect,
    build_database_config,
    build_write_database_config,
)

ROOT = Path(__file__).resolve().parents[3]
_ORIGINAL_GET_ENGINE = database.get_engine


class _FakeServerlessState:
    def __init__(self):
        self.sessions = []
        self.failures = []
        self.statements = []


def _install_fake_serverless(monkeypatch, db_path):
    """Patch ``turso_serverless.connection.Session`` with a sqlite3 backend.

    The real ``turso_serverless.connect`` / ``Connection`` / ``Cursor`` code
    runs unchanged; only the HTTP session is replaced by a local sqlite3
    connection in autocommit mode (``isolation_level=None``) with explicit
    BEGIN / COMMIT / ROLLBACK statements driven by the real driver.
    """
    state = _FakeServerlessState()

    class _FakeSession:
        def __init__(self, url, auth_token=None):
            self.url = url
            self.auth_token = auth_token
            self._conn = sqlite3.connect(
                str(db_path),
                isolation_level=None,
                check_same_thread=False,
            )
            self._closed = False
            state.sessions.append(self)

        @property
        def autocommit(self):
            return not self._conn.in_transaction

        def execute_stmt(
            self,
            sql,
            args=None,
            named_args=None,
            want_rows=True,
        ):
            if state.failures:
                failure = state.failures.pop(0)
                if callable(failure):
                    failure = failure()
                raise failure
            state.statements.append(sql)
            cur = self._conn.cursor()
            try:
                if named_args:
                    params = {name: value for name, value in named_args}
                    cur.execute(sql, params)
                elif args:
                    cur.execute(sql, list(args))
                else:
                    cur.execute(sql)
            except sqlite3.IntegrityError as exc:
                raise ServerError(str(exc), code="SQLITE_CONSTRAINT") from None
            except sqlite3.OperationalError as exc:
                raise ServerError(str(exc), code="SQLITE_ERROR") from None
            columns = (
                [column[0] for column in cur.description]
                if cur.description
                else []
            )
            rows = (
                [tuple(row) for row in cur.fetchall()]
                if cur.description and want_rows
                else []
            )
            if cur.description and not want_rows:
                cur.fetchall()
            affected_rows = (
                cur.rowcount
                if cur.rowcount is not None and cur.rowcount >= 0
                else 0
            )
            return StmtResult(
                columns=columns,
                rows=rows,
                affected_rows=affected_rows,
                last_insert_rowid=cur.lastrowid,
            )

        def execute_pipeline(self, requests, track_autocommit=True):
            results = []
            for request in requests:
                if request.get("type") == "sequence":
                    try:
                        self._conn.executescript(request.get("sql", ""))
                    except sqlite3.Error as exc:
                        results.append(
                            {
                                "type": "error",
                                "error": {"message": str(exc)},
                            }
                        )
                    else:
                        results.append({"type": "sequence"})
                elif request.get("type") == "close":
                    results.append({"type": "close"})
                elif request.get("type") == "get_autocommit":
                    results.append(
                        {
                            "type": "response",
                            "response": {
                                "type": "get_autocommit",
                                "is_autocommit": self.autocommit,
                            },
                        }
                    )
                else:
                    results.append(
                        {
                            "type": "error",
                            "error": {
                                "message": f"unsupported request: {request}"
                            },
                        }
                    )
            # The real Session appends an autocommit probe and strips its
            # result before returning; autocommit is derived directly here.
            return results

        def close(self):
            if self._closed:
                return
            self._conn.close()
            self._closed = True

    monkeypatch.setattr(turso_serverless.connection, "Session", _FakeSession)
    return state


def test_remote_only_from_remote_database_url():
    env = {
        "DATABASE_URL": "libsql://used.turso.io/db?auth_token=SECRET",
        "TURSO_REMOTE_ONLY": "true",
    }
    db_url, connect_args = build_database_config(env)

    assert db_url == "sqlite+turso_remote://used.turso.io/db"
    assert "SECRET" not in db_url
    assert connect_args == {
        "remote_url": "https://used.turso.io/db",
        "auth_token": "SECRET",
    }


def test_remote_only_prefers_remote_database_url_over_sync_url():
    env = {
        "DATABASE_URL": "https://used.turso.io/db?auth_token=URLTOKEN",
        "TURSO_SYNC_URL": "libsql://sync.turso.io/remote",
        "TURSO_AUTH_TOKEN": "SYNCTOKEN",
        "TURSO_REMOTE_ONLY": "true",
    }
    db_url, connect_args = build_database_config(env)

    assert db_url == "sqlite+turso_remote://used.turso.io/db"
    assert connect_args == {
        "remote_url": "https://used.turso.io/db",
        "auth_token": "URLTOKEN",
    }


def test_remote_only_uses_sync_url_and_ignores_modifiers():
    env = {
        "DATABASE_URL": "sqlite:///./data/hw_genie.db",
        "TURSO_SYNC_URL": "libsql://sync.turso.io/remote",
        "TURSO_AUTH_TOKEN": "TOKEN",
        "TURSO_REMOTE_ONLY": "true",
        "TURSO_READ_REMOTE": "true",
        "TURSO_WRITE_REMOTE": "true",
        "TURSO_SYNC_INTERVAL": "5",
        "TURSO_SYNC_ON_CONNECT": "false",
    }
    read_config = build_database_config(env)
    write_config = build_write_database_config(env)

    assert read_config == write_config
    db_url, connect_args = read_config
    assert db_url == "sqlite+turso_remote://sync.turso.io/remote"
    assert connect_args == {
        "remote_url": "https://sync.turso.io/remote",
        "auth_token": "TOKEN",
    }
    assert database._configured_replica_paths(env) == []


def test_remote_only_requires_remote_target():
    env = {
        "DATABASE_URL": "sqlite:///./data/hw_genie.db",
        "TURSO_REMOTE_ONLY": "true",
    }
    with pytest.raises(ValueError, match="TURSO_REMOTE_ONLY"):
        build_database_config(env)


def test_remote_only_allows_loopback_http_and_omits_empty_token():
    env = {
        "DATABASE_URL": "http://localhost:8080/db",
        "TURSO_REMOTE_ONLY": "true",
    }
    db_url, connect_args = build_database_config(env)

    assert db_url == "sqlite+turso_remote://localhost:8080/db"
    assert connect_args == {"remote_url": "http://localhost:8080/db"}


def test_remote_only_rejects_non_loopback_http():
    env = {
        "DATABASE_URL": "http://example.turso.io/db",
        "TURSO_REMOTE_ONLY": "true",
    }
    with pytest.raises(ValueError, match="loopback"):
        build_database_config(env)


def test_remote_only_trims_token_and_omits_whitespace_only():
    env = {
        "DATABASE_URL": "https://used.turso.io/db",
        "TURSO_AUTH_TOKEN": "   ",
        "TURSO_REMOTE_ONLY": "true",
    }
    db_url, connect_args = build_database_config(env)
    assert db_url == "sqlite+turso_remote://used.turso.io/db"
    assert connect_args == {"remote_url": "https://used.turso.io/db"}

    env["TURSO_AUTH_TOKEN"] = "  SECRET  "
    db_url, connect_args = build_database_config(env)
    assert db_url == "sqlite+turso_remote://used.turso.io/db"
    assert connect_args == {
        "remote_url": "https://used.turso.io/db",
        "auth_token": "SECRET",
    }


def test_remote_only_whitespace_url_token_falls_back_to_env_token():
    env = {
        "DATABASE_URL": "libsql://used.turso.io/db?auth_token=%20",
        "TURSO_AUTH_TOKEN": "ENVTOKEN",
        "TURSO_REMOTE_ONLY": "true",
    }
    db_url, connect_args = build_database_config(env)
    assert db_url == "sqlite+turso_remote://used.turso.io/db"
    assert connect_args == {
        "remote_url": "https://used.turso.io/db",
        "auth_token": "ENVTOKEN",
    }


def test_remote_only_whitespace_sync_url_is_treated_as_unset():
    env = {
        "DATABASE_URL": "sqlite:///./data/hw_genie.db",
        "TURSO_SYNC_URL": "   ",
        "TURSO_AUTH_TOKEN": "TOKEN",
        "TURSO_REMOTE_ONLY": "true",
    }
    with pytest.raises(
        ValueError,
        match="TURSO_REMOTE_ONLY=true requires a remote Turso URL",
    ):
        build_database_config(env)

    env.pop("TURSO_REMOTE_ONLY")
    db_url, connect_args = build_database_config(env)
    assert db_url.startswith("sqlite:///")
    assert "remote_url" not in connect_args


def test_remote_dialect_on_connect_is_noop():
    dialect = TursoRemoteDialect()
    callback = dialect.on_connect()
    assert callable(callback)
    assert callback(object()) is None


def test_remote_dialect_create_connect_args_is_empty():
    dialect = TursoRemoteDialect()
    assert dialect.create_connect_args(
        make_url("sqlite+turso_remote://used.turso.io/db")
    ) == ([], {})


@pytest.mark.parametrize(
    "url",
    [
        "sqlite+turso_remote://used.turso.io",
        "sqlite+turso_remote://used.turso.io/db",
    ],
)
def test_remote_dialect_pool_class_is_null_pool(url):
    assert TursoRemoteDialect.get_pool_class(make_url(url)) is NullPool


def test_remote_dialect_import_dbapi_exposes_sqlite_metadata():
    dbapi = TursoRemoteDialect.import_dbapi()
    assert dbapi.sqlite_version_info == (3, 47, 0)
    assert dbapi.sqlite_version == "3.47.0"
    assert dbapi.Error is turso_serverless.Error
    assert dbapi.OperationalError is turso_serverless.OperationalError
    assert dbapi.ProgrammingError is turso_serverless.ProgrammingError


def test_turso_remote_dbapi_shim_is_cached_across_threads(monkeypatch):
    monkeypatch.setattr(database, "_remote_dbapi_cache", None)
    with ThreadPoolExecutor(max_workers=8) as executor:
        shims = list(
            executor.map(
                lambda _index: database._turso_remote_dbapi_shim(),
                range(32),
            )
        )
    assert len({id(shim) for shim in shims}) == 1


def test_remote_dbapi_shim_uses_module_exception_classes_when_present():
    module = types.ModuleType("fake_turso_serverless")

    class CustomOperationalError(Exception):
        pass

    class CustomProgrammingError(Exception):
        pass

    module.OperationalError = CustomOperationalError
    module.ProgrammingError = CustomProgrammingError
    shim = database._TursoRemoteDBAPIShim(module)

    assert shim.OperationalError is CustomOperationalError
    assert shim.ProgrammingError is CustomProgrammingError
    assert shim.IntegrityError is sqlite3.IntegrityError
    assert shim.sqlite_version_info == (3, 47, 0)
    assert shim.sqlite_version == "3.47.0"


def test_remote_dbapi_shim_falls_back_to_sqlite3_exceptions_when_missing():
    shim = database._TursoRemoteDBAPIShim(types.ModuleType("empty_driver"))
    for name in database._DBAPI_EXCEPTION_NAMES:
        assert getattr(shim, name) is getattr(sqlite3, name)


def test_remote_dialect_connect_maps_args_without_retrying(monkeypatch):
    calls = []
    sentinel = object()

    def fake_connect(url, *, auth_token=None, isolation_level="DEFERRED"):
        calls.append((url, auth_token, isolation_level))
        return sentinel

    monkeypatch.setattr(turso_serverless, "connect", fake_connect)
    dialect = TursoRemoteDialect()
    params = {
        "remote_url": "https://used.turso.io/db",
        "auth_token": "SECRET",
    }

    assert dialect.connect(**params) is sentinel
    assert params == {
        "remote_url": "https://used.turso.io/db",
        "auth_token": "SECRET",
    }
    assert calls == [("https://used.turso.io/db", "SECRET", "DEFERRED")]

    calls.clear()
    assert (
        dialect.connect(
            remote_url="https://used.turso.io/db",
            isolation_level="IMMEDIATE",
        )
        is sentinel
    )
    assert calls == [("https://used.turso.io/db", None, "IMMEDIATE")]

    calls.clear()
    assert (
        dialect.connect(
            remote_url="https://used.turso.io/db",
            isolation_level=None,
        )
        is sentinel
    )
    assert calls == [("https://used.turso.io/db", None, None)]


def test_remote_dialect_connect_rejects_unknown_params(monkeypatch):
    def fail_connect(*args, **kwargs):
        pytest.fail("turso_serverless.connect must not be called")

    monkeypatch.setattr(turso_serverless, "connect", fail_connect)
    dialect = TursoRemoteDialect()
    with pytest.raises(TypeError, match="bogus"):
        dialect.connect(
            remote_url="https://used.turso.io/db",
            bogus="value",
        )


def test_remote_dialect_connect_requires_remote_url():
    dialect = TursoRemoteDialect()
    with pytest.raises(ValueError, match="remote_url"):
        dialect.connect(auth_token="SECRET")


@pytest.mark.parametrize(
    "message",
    [
        "Cannot operate on a closed connection",
        "Cannot operate on a closed database.",
    ],
)
def test_remote_dialect_is_disconnect_true_for_closed_messages(message):
    dialect = TursoRemoteDialect()
    dbapi = dialect.import_dbapi()
    assert (
        dialect.is_disconnect(dbapi.ProgrammingError(message), None, None)
        is True
    )
    assert (
        dialect.is_disconnect(
            turso_serverless.ProgrammingError(message), None, None
        )
        is True
    )


@pytest.mark.parametrize(
    "message",
    [
        "Cannot operate on a closed connection",
        "Cannot operate on a closed database.",
    ],
)
def test_remote_dialect_is_disconnect_false_for_non_programming_error(message):
    dialect = TursoRemoteDialect()
    assert dialect.is_disconnect(Exception(message), None, None) is False
    assert dialect.is_disconnect(RuntimeError(message), None, None) is False
    assert (
        dialect.is_disconnect(
            turso_serverless.OperationalError(message), None, None
        )
        is False
    )


@pytest.mark.parametrize(
    "message",
    [
        "no such table: schema_meta",
        "HTTP status 503: Service Unavailable",
        "database is locked",
        "",
    ],
)
def test_remote_dialect_is_disconnect_false_for_other_errors(message):
    dialect = TursoRemoteDialect()
    assert (
        dialect.is_disconnect(
            turso_serverless.ProgrammingError(message), None, None
        )
        is False
    )
    assert (
        dialect.is_disconnect(
            turso_serverless.OperationalError(message), None, None
        )
        is False
    )


@pytest.mark.parametrize("status", [408, 429, 500, 502, 503, 504])
def test_http_status_errors_are_transient(status):
    orig = turso_serverless.OperationalError(
        f"HTTP status {status}: server message"
    )
    assert database.is_sync_transport_error(orig)
    assert database.is_transient_db_error(orig)
    wrapped = SAOperationalError("SELECT 1", {}, orig)
    assert database.is_sync_transport_error(wrapped)
    assert database.is_transient_db_error(wrapped)


def test_non_transient_http_status_is_not_transient():
    exc = turso_serverless.OperationalError("HTTP status 400: bad request")
    assert database.is_sync_transport_error(exc) is False
    assert database.is_transient_db_error(exc) is False


@pytest.mark.parametrize(
    "message",
    [
        "request to https://used.turso.io/v3/cursor failed: "
        "Remote end closed connection without response",
        "Remote end closed connection without response",
        "closed connection without response",
        "IncompleteRead(12 bytes read, 3 more expected)",
        "Connection aborted.",
    ],
)
def test_turso_serverless_transport_failures_are_transient(message):
    for exc in (
        turso_serverless.OperationalError(message),
        ProtocolError(message),
    ):
        assert database.is_sync_transport_error(exc)
        assert database.is_transient_db_error(exc)


def test_connection_aborted_error_repr_and_str_are_transient():
    aborted = ConnectionAbortedError(103, "Software caused connection abort")
    for message in (
        f"request to https://used.turso.io/v3/cursor failed: {aborted!r}",
        f"request to https://used.turso.io/v3/cursor failed: {aborted}",
        "Connection aborted.",
    ):
        for exc in (
            turso_serverless.OperationalError(message),
            ProtocolError(message),
        ):
            assert database.is_sync_transport_error(exc)
            assert database.is_transient_db_error(exc)


@pytest.mark.parametrize(
    "message",
    [
        "HTTP status 400: bad request",
        "no such table: schema_meta",
        "unsupported request",
        "some unrelated failure",
    ],
)
def test_unrelated_errors_are_not_transient(message):
    for exc in (
        turso_serverless.OperationalError(message),
        ProtocolError(message),
    ):
        assert database.is_sync_transport_error(exc) is False
        assert database.is_transient_db_error(exc) is False


@pytest.mark.parametrize(
    "error",
    [
        turso_serverless.OperationalError(
            "HTTP status 503: Service Unavailable"
        ),
        ProtocolError(
            "request to https://used.turso.io/v3/cursor failed: "
            "RemoteDisconnected('Remote end closed connection without response')"
        ),
        ProtocolError(
            "request to https://used.turso.io/v3/cursor failed: "
            "ConnectionAbortedError(103, 'Software caused connection abort')"
        ),
    ],
)
def test_remote_only_write_does_not_retry_ambiguous_transport_error(
    monkeypatch, mock_sleep, error
):
    monkeypatch.setattr(database, "_env_loaded", True)
    monkeypatch.setenv("TURSO_REMOTE_ONLY", "true")
    calls = []

    def fn():
        calls.append(1)
        raise error

    with pytest.raises(type(error)):
        database.retry_on_wal_contention(
            fn, attempts=3, base_delay=0.01
        )
    assert calls == [1]
    assert mock_sleep.call_count == 0


@pytest.mark.parametrize(
    "error",
    [
        turso_serverless.OperationalError(
            "HTTP status 503: Service Unavailable"
        ),
        ProtocolError(
            "request to https://used.turso.io/v3/cursor failed: "
            "RemoteDisconnected('Remote end closed connection without response')"
        ),
        ProtocolError(
            "request to https://used.turso.io/v3/cursor failed: "
            "ConnectionAbortedError(103, 'Software caused connection abort')"
        ),
    ],
)
def test_remote_only_read_retries_transport_error(
    monkeypatch, mock_sleep, error
):
    monkeypatch.setattr(database, "_env_loaded", True)
    monkeypatch.setenv("TURSO_REMOTE_ONLY", "true")
    attempts = {"n": 0}

    def fn():
        if attempts["n"] == 0:
            attempts["n"] += 1
            raise error
        return "ok"

    assert (
        database.retry_on_transient_db_error(
            fn, attempts=2, base_delay=0.0, read_only=True
        )
        == "ok"
    )
    assert attempts["n"] == 1
    assert mock_sleep.called


@pytest.mark.parametrize(
    "message",
    [
        "database is locked",
        "temporary failure in name resolution",
    ],
)
def test_remote_only_write_still_retries_wal_and_dns(
    monkeypatch, mock_sleep, message
):
    monkeypatch.setattr(database, "_env_loaded", True)
    monkeypatch.setenv("TURSO_REMOTE_ONLY", "true")
    attempts = {"n": 0}

    def fn():
        if attempts["n"] == 0:
            attempts["n"] += 1
            raise turso_serverless.OperationalError(message)
        return "ok"

    assert (
        database.retry_on_wal_contention(
            fn, attempts=2, base_delay=0.0
        )
        == "ok"
    )
    assert attempts["n"] == 1
    assert mock_sleep.called


def test_schema_meta_shape_error_hint_remote_only_vs_replica():
    remote = database._schema_meta_shape_error(
        "db",
        "is broken",
        shared=True,
        env={"TURSO_REMOTE_ONLY": "true"},
    )
    assert "turso db shell" in remote.hint
    assert "hw-genie sync" not in remote.hint
    assert "restart" in remote.hint

    replica = database._schema_meta_shape_error(
        "db", "is broken", shared=True, env={}
    )
    assert "turso db shell" in replica.hint
    assert "hw-genie sync" in replica.hint

    local = database._schema_meta_shape_error("db", "is broken", env={})
    assert "local database" in local.hint
    assert "turso db shell" not in local.hint


@pytest.mark.parametrize(
    "message",
    [
        "database disk image is malformed",
        "freelist leaf page 13406 is in use by a b-tree",
        "unable to checkpoint synced portion of WAL",
    ],
)
def test_remote_only_corrupt_guidance_repairs_shared_db(message):
    env = {
        "DATABASE_URL": "libsql://used.turso.io",
        "TURSO_REMOTE_ONLY": "true",
    }
    guidance = database.replica_recovery_guidance(
        database.TursoError(message), env=env
    )
    assert guidance is not None
    assert "turso db shell" in guidance
    assert "shared Turso database" in guidance
    assert "plain local SQLite" not in guidance
    assert "hw-genie sync --rebuild" not in guidance


@pytest.mark.parametrize(
    "message",
    [
        "database disk image is malformed",
        "unable to checkpoint synced portion of WAL",
    ],
)
def test_assume_replica_overrides_remote_only_guidance(message):
    env = {
        "DATABASE_URL": "libsql://used.turso.io",
        "TURSO_REMOTE_ONLY": "true",
    }
    exc = database.TursoError(message)
    assert (
        database.replica_recovery_guidance(
            exc, env=env, assume_replica=True
        )
        == "Rebuild it with `hw-genie sync --rebuild`."
    )
    remote_only = database.replica_recovery_guidance(exc, env=env)
    assert remote_only is not None
    assert "turso db shell" in remote_only


def test_plain_local_corrupt_guidance_unchanged():
    exc = database.TursoError("database disk image is malformed")
    env = {"DATABASE_URL": "sqlite:///./data/hw_genie.db"}
    guidance = database.replica_recovery_guidance(exc, env=env)
    assert guidance is not None
    assert "plain local SQLite" in guidance
    assert "Restore the database from a backup or recreate it" in guidance


def test_get_engine_remote_only_skips_invalid_sync_interval(
    monkeypatch, caplog
):
    captured = []
    monkeypatch.setattr(database, "_env_loaded", True)
    monkeypatch.setenv("TURSO_SYNC_INTERVAL", "not-a-number")
    monkeypatch.setenv("TURSO_REMOTE_ONLY", "true")
    monkeypatch.setattr(
        database,
        "build_database_config",
        lambda: (
            "sqlite+turso_remote://used.turso.io/db",
            {"remote_url": "https://used.turso.io/db"},
        ),
    )
    monkeypatch.setattr(
        database,
        "_create_runtime_engine",
        lambda db_url, connect_args, sync_interval=None: captured.append(
            sync_interval
        )
        or SimpleNamespace(),
    )
    monkeypatch.setattr(database, "_engine", None)
    monkeypatch.setattr(database, "get_engine", _ORIGINAL_GET_ENGINE)
    with caplog.at_level(logging.WARNING, logger=database.__name__):
        database.get_engine()
    assert captured == [None]
    assert "Invalid TURSO_SYNC_INTERVAL" not in caplog.text


def test_remote_engine_helpers():
    url = make_url("sqlite+turso_remote://used.turso.io/db")
    engine = SimpleNamespace(url=url)

    assert database._local_db_file_path(engine) is None
    assert database._is_embedded_replica(engine) is False
    assert database._engine_uses_shared_database(engine) is True
    assert database._describe_engine(engine) == (
        "sqlite+turso_remote://used.turso.io/db"
    )
    assert database.sync_engine_once(engine) is False


def test_rebuild_local_replica_remote_only_raises(tmp_path):
    env = {
        "DATABASE_URL": f"sqlite:///{tmp_path / 'local.db'}",
        "TURSO_SYNC_URL": "libsql://used.turso.io",
        "TURSO_REMOTE_ONLY": "true",
    }
    with pytest.raises(ValueError, match="no local Turso Sync replica"):
        database.rebuild_local_replica(env)
    assert not (tmp_path / "local.db").exists()
    assert not (tmp_path / "local.remote.db").exists()


def test_cmd_sync_rebuild_remote_only_raises_cli_error(tmp_path, monkeypatch):
    from hw_genie import main as main_mod
    from hw_genie.core.client import HWCliError

    monkeypatch.setattr(database, "env_path", str(tmp_path / "missing.env"))
    monkeypatch.setattr(database, "_env_loaded", False)
    monkeypatch.setenv("DATABASE_URL", "libsql://used.turso.io/db")
    monkeypatch.setenv("TURSO_AUTH_TOKEN", "SECRET")
    monkeypatch.setenv("TURSO_REMOTE_ONLY", "true")
    with pytest.raises(HWCliError, match="replica rebuild failed"):
        main_mod.cmd_sync(Namespace(rebuild=True))


def test_cmd_sync_remote_only_non_rebuild_is_noop(monkeypatch, capsys):
    from hw_genie import main as main_mod

    fake_engine = SimpleNamespace(
        url=make_url("sqlite+turso_remote://used.turso.io/db")
    )
    monkeypatch.setattr(database, "ensure_env_loaded", lambda: None)
    monkeypatch.setenv("DATABASE_URL", "libsql://used.turso.io/db")
    monkeypatch.setenv("TURSO_REMOTE_ONLY", "true")
    monkeypatch.setattr(database, "get_engine", lambda: fake_engine)
    monkeypatch.setattr(database, "get_write_engine", lambda: fake_engine)
    main_mod.cmd_sync(Namespace(rebuild=False))
    assert "Nothing to sync" in capsys.readouterr().out


def test_docker_compose_forwards_turso_remote_only():
    compose = yaml.safe_load(
        (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    )
    expected = "${TURSO_REMOTE_ONLY:-}"
    assert compose["x-db-env"]["TURSO_REMOTE_ONLY"] == expected
    auth_env = compose["services"]["auth-server"]["environment"]
    cli_env = compose["services"]["cli"]["environment"]
    assert auth_env["TURSO_REMOTE_ONLY"] == expected
    assert cli_env["TURSO_REMOTE_ONLY"] == expected
    assert auth_env["TURSO_READ_REMOTE"] == "true"


def test_create_runtime_engine_disables_pool_pre_ping_for_remote_only(
    tmp_path,
):
    remote = database._create_runtime_engine(
        "sqlite+turso_remote://used.turso.io/db",
        {"remote_url": "https://used.turso.io/db"},
    )
    local = database._create_runtime_engine(
        f"sqlite:///{tmp_path / 'local.db'}", {}
    )
    try:
        assert isinstance(remote.pool, NullPool)
        assert remote.pool._pre_ping is False
        assert local.pool._pre_ping is True
    finally:
        remote.dispose()
        local.dispose()


def test_real_turso_serverless_connection_api(monkeypatch, tmp_path):
    state = _install_fake_serverless(monkeypatch, tmp_path / "remote.db")
    conn = turso_serverless.connect(
        "https://remote.example/db",
        auth_token="SECRET",
        isolation_level="DEFERRED",
    )
    try:
        session = state.sessions[-1]
        assert session.url == "https://remote.example/db"
        assert session.auth_token == "SECRET"

        cur = conn.cursor()
        cur.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT UNIQUE)")
        cur.execute("INSERT INTO items(name) VALUES (?)", ("alpha",))
        assert conn.in_transaction is True
        conn.rollback()
        assert conn.in_transaction is False
        assert conn.execute("SELECT COUNT(*) FROM items").fetchone() == (0,)

        conn.execute("INSERT INTO items(name) VALUES (?)", ("beta",))
        assert conn.in_transaction is True
        conn.commit()
        assert conn.in_transaction is False
        assert conn.execute("SELECT name FROM items").fetchall() == [("beta",)]

        conn.cursor().executescript(
            "CREATE TABLE extra (id INTEGER); INSERT INTO extra VALUES (1);"
        )
        assert conn.execute("SELECT COUNT(*) FROM extra").fetchone() == (1,)

        with pytest.raises(turso_serverless.IntegrityError):
            conn.execute("INSERT INTO items(name) VALUES (?)", ("beta",))
        conn.rollback()
        with pytest.raises(turso_serverless.OperationalError):
            conn.execute("SELECT * FROM missing_table")
    finally:
        conn.close()

    with pytest.raises(
        turso_serverless.ProgrammingError,
        match="Cannot operate on a closed connection",
    ):
        conn.execute("SELECT 1")


def test_real_turso_serverless_error_connection_closed_is_disconnect(
    monkeypatch, tmp_path
):
    _install_fake_serverless(monkeypatch, tmp_path / "remote.db")
    conn = turso_serverless.connect("https://remote.example/db")
    conn.close()
    with pytest.raises(turso_serverless.ProgrammingError) as excinfo:
        conn.cursor()
    assert TursoRemoteDialect().is_disconnect(
        excinfo.value, None, None
    ) is True


def test_remote_engine_end_to_end_sqlalchemy(monkeypatch, tmp_path):
    state = _install_fake_serverless(monkeypatch, tmp_path / "remote.db")
    engine = create_engine(
        "sqlite+turso_remote://remote.example/db",
        connect_args={
            "remote_url": "https://remote.example/db",
            "auth_token": "SECRET",
        },
    )
    try:
        database.Base.metadata.create_all(engine)
        with engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO schema_meta(key, value) VALUES ('k', 'v')"
            )
        with engine.connect() as conn:
            columns = [
                row[1]
                for row in conn.exec_driver_sql(
                    "PRAGMA table_info(schema_meta)"
                )
            ]
            assert (
                conn.exec_driver_sql(
                    "SELECT value FROM schema_meta WHERE key = 'k'"
                ).scalar()
                == "v"
            )
        assert "key" in columns
        assert "value" in columns

        with pytest.raises(RuntimeError, match="boom"):
            with engine.begin() as conn:
                conn.exec_driver_sql(
                    "INSERT INTO schema_meta(key, value) VALUES ('rollback', 'x')"
                )
                raise RuntimeError("boom")
        with engine.connect() as conn:
            assert (
                conn.exec_driver_sql(
                    "SELECT COUNT(*) FROM schema_meta WHERE key = 'rollback'"
                ).scalar()
                == 0
            )

        with pytest.raises(SAIntegrityError) as excinfo:
            with engine.begin() as conn:
                conn.exec_driver_sql(
                    "INSERT INTO schema_meta(key, value) VALUES ('k', 'dup')"
                )
        assert isinstance(excinfo.value.orig, turso_serverless.IntegrityError)
    finally:
        engine.dispose()

    assert state.sessions
    assert all(
        session.url == "https://remote.example/db"
        for session in state.sessions
    )
    assert all(session.auth_token == "SECRET" for session in state.sessions)


def test_remote_query_retries_transient_http_status_503(
    monkeypatch, tmp_path, mock_sleep
):
    state = _install_fake_serverless(monkeypatch, tmp_path / "remote.db")
    engine = create_engine(
        "sqlite+turso_remote://remote.example/db",
        connect_args={"remote_url": "https://remote.example/db"},
    )
    try:
        database.Base.metadata.create_all(engine)

        def _query():
            with engine.connect() as conn:
                return conn.exec_driver_sql(
                    "SELECT COUNT(*) FROM schema_meta"
                ).scalar()

        assert _query() == 0
        state.failures.append(
            ProtocolError("HTTP status 503: Service Unavailable")
        )
        assert database.retry_on_wal_contention(
            _query, attempts=2, base_delay=0.0, read_only=True
        ) == 0
        assert state.failures == []
        assert mock_sleep.called
    finally:
        engine.dispose()


def test_init_db_runs_on_remote_only_engine(monkeypatch, tmp_path):
    state = _install_fake_serverless(monkeypatch, tmp_path / "remote.db")
    engine = create_engine(
        "sqlite+turso_remote://remote.example/db",
        connect_args={
            "remote_url": "https://remote.example/db",
            "auth_token": "SECRET",
        },
    )
    try:
        session_factory = sessionmaker(bind=engine, expire_on_commit=False)
        monkeypatch.setattr(database, "get_engine", lambda: engine)
        monkeypatch.setattr(database, "get_write_engine", lambda: engine)
        monkeypatch.setattr(
            database, "get_session_local", lambda: session_factory
        )
        monkeypatch.setattr(
            database, "get_write_session_local", lambda: session_factory
        )
        database.init_db()
        with engine.connect() as conn:
            version = conn.exec_driver_sql(
                "SELECT CAST(value AS INTEGER) FROM schema_meta "
                "WHERE key = 'version'"
            ).scalar()
        assert version == database.SCHEMA_VERSION
        # Second start takes the current-version fast path.
        database.init_db()
    finally:
        engine.dispose()
    assert state.sessions
