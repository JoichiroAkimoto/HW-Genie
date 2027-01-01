import json
import logging
import math
import os
import random
import re
import signal
import sqlite3
import stat
import threading
import time
import weakref
from contextlib import ExitStack, contextmanager
from datetime import datetime
from functools import partial
from pathlib import Path
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from typing import Any, NotRequired, TypedDict, TypeVar, cast
import urllib.parse
from hw_genie.core.utils import PKG_ROOT
from sqlalchemy import create_engine
from sqlalchemy import event
from sqlalchemy.engine import Connection, Dialect, Engine, URL
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker
from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    String,
    JSON,
    Index,
    Integer,
    DateTime,
    ForeignKey,
    Table,
    Text,
    UniqueConstraint,
    inspect,
    text,
)
from sqlalchemy.exc import OperationalError
from sqlalchemy.schema import CreateIndex
from sqlalchemy.sql import func
from sqlalchemy.dialects import registry
from sqlalchemy.dialects.sqlite.pysqlite import SQLiteDialect_pysqlite
from sqlalchemy.pool import NullPool
from turso import Error as TursoError
from turso.sqlalchemy import TursoSyncDialect

class Base(DeclarativeBase):
    pass

# `TURSO_SYNC_URL` またはリモート URL 形式の `DATABASE_URL` 設定時に Turso と
# 同期される key-value メタデータ。`key='version'` 行にスキーマバージョンを保存する。
schema_meta = Table(
    "schema_meta",
    Base.metadata,
    Column("key", String, primary_key=True, nullable=False),
    Column("value", String, nullable=False),
)

# Substrings that identify SQLite WAL single-writer contention. When multiple
# SEPARATE processes share the same Turso Sync replica file (e.g. a
# long-running auth-server plus a CLI command), they race to write the single
# local WAL. SQLite fails fast with these errors instead of waiting, so the
# call sites retry with exponential backoff.
_WAL_CONTENTION_MARKERS = (
    "wal_insert_begin failed",
    "database is locked",
    "database is busy",
)

# Substrings that identify a transient Turso transport failure. Turso Sync
# engines report HTTP/network errors (connection refused/reset, timeouts,
# gateway failures) through an exception message, and turso_serverless
# reports HTTP failures as ``HTTP status 503`` or Python HTTP client errors
# such as ``Remote end closed connection without response`` /
# ``Connection aborted.`` or ``ConnectionAbortedError(103, 'Software caused
# connection abort')``. These are retried with backoff like WAL contention.
# Keep markers lowercase; matching is case-insensitive on the lowercased
# message.
_SYNC_TRANSPORT_MARKERS = (
    "network error",
    "connection refused",
    "connection reset",
    "connection closed",
    "connection timed out",
    "timed out",
    "timeout",
    "broken pipe",
    "remote end closed connection",
    "closed connection without response",
    "incompleteread",
    "connection abort",
    "connectionabortederror",
    "status=408",
    "status=429",
    "status=500",
    "status=502",
    "status=503",
    "status=504",
    "http status 408",
    "http status 429",
    "http status 500",
    "http status 502",
    "http status 503",
    "http status 504",
)


def is_sync_transport_error(exc: BaseException) -> bool:
    """True when ``exc`` indicates a transient Turso transport failure.

    Covers both Turso Sync ``pull()``/``push()`` failures and remote-only
    HTTP query failures when the network is temporarily unavailable or the
    server returns a retryable status.
    """
    msg = str(exc).lower()
    return any(marker in msg for marker in _SYNC_TRANSPORT_MARKERS)


# Substrings that identify transient DNS resolution failures (e.g. Docker
# bridge DNS on WSL right after container start: the first lookup can fail
# while later ones succeed). Worth retrying like any transient network
# error; persistent misconfiguration still surfaces after attempts are
# exhausted. Keep markers lowercase; matches are case-insensitive.
# NOTE: no generic "dns error" marker — it over-matches unrelated messages
# (the specific lookup/resolution strings below are matched instead).
_DNS_FAILURE_MARKERS = (
    "temporary failure in name resolution",
    "failed to lookup address information",
    "name or service not known",
    "nodename nor servname provided",
)


def is_dns_error(exc: BaseException) -> bool:
    """True when ``exc`` indicates a transient DNS resolution failure."""
    msg = str(exc).lower()
    return any(marker in msg for marker in _DNS_FAILURE_MARKERS)


def is_transient_db_error(exc: BaseException) -> bool:
    """True when ``exc`` is a transient DB error worth retrying.

    Covers SQLite WAL single-writer contention (``wal_insert_begin failed`` /
    ``database is locked``), transient Turso transport failures for both
    Turso Sync ``pull()``/``push()`` and remote-only HTTP queries (network
    errors / retryable HTTP statuses / dropped HTTP connections), and
    transient DNS resolution failures. Retrying resolves these failures;
    write operations in remote-only mode skip ambiguous transport retries
    (see :func:`retry_on_wal_contention`).
    """
    return (
        is_wal_contention(exc)
        or is_sync_transport_error(exc)
        or is_dns_error(exc)
    )


def is_wal_contention(exc: BaseException) -> bool:
    """True when ``exc`` indicates SQLite WAL single-writer contention."""
    msg = str(exc).lower()
    return any(marker in msg for marker in _WAL_CONTENTION_MARKERS)


# Turso Sync (pyturso) can leave a local replica WAL in a state where pull()
# fails permanently with a checkpoint error (wal_max_frame / watermark revert
# left behind). The snapshot cannot advance until the local replica is rebuilt.
_STALE_REPLICA_PATTERNS = (
    re.compile(r"unable to checkpoint synced portion of wal", re.IGNORECASE),
    re.compile(r"wal_max_frame.*watermark", re.IGNORECASE),
    re.compile(
        r"frame_watermark.*smaller than.*wal backfill", re.IGNORECASE
    ),
)


def is_stale_replica_error(exc: BaseException) -> bool:
    """True when ``exc`` indicates a permanently stale Turso Sync replica WAL."""
    msg = str(exc)
    return any(pattern.search(msg) for pattern in _STALE_REPLICA_PATTERNS)


# Corrupt local Turso Sync replica errors reported by pyturso / SQLite when the
# b-tree or freelist metadata is damaged. The local replica cannot be repaired
# in place; rebuild it from the remote with ``hw-genie sync --rebuild``.
_CORRUPT_REPLICA_PATTERNS = (
    re.compile(r"database disk image is malformed", re.IGNORECASE),
    re.compile(
        r"freelist (?:leaf|trunk) page \d+ is in use by a b-tree",
        re.IGNORECASE,
    ),
    re.compile(r"2nd reference to page \d+", re.IGNORECASE),
    re.compile(r"parent should have a rightmost pointer", re.IGNORECASE),
)


def is_corrupt_replica_error(exc: BaseException) -> bool:
    """True when ``exc`` indicates a corrupt local Turso Sync replica."""
    msg = str(exc)
    return any(pattern.search(msg) for pattern in _CORRUPT_REPLICA_PATTERNS)


class ReplicaRecoveryError(RuntimeError):
    """Base for errors that require rebuilding the local Turso Sync replica.

    Recovery is to rebuild the local replica with ``hw-genie sync --rebuild``.
    """


class StaleReplicaError(ReplicaRecoveryError):
    """The local Turso Sync replica cannot checkpoint its WAL and is stale."""


class CorruptReplicaError(ReplicaRecoveryError):
    """The local Turso Sync replica is corrupt and cannot be used safely."""


def _has_configured_sync_replica(
    env: Mapping[str, str] | None = None,
) -> bool:
    """True when a Turso Sync replica is configured in the environment."""
    if env is None:
        ensure_env_loaded()
        env = os.environ
    try:
        return bool(_configured_replica_paths(env))
    except Exception:
        return False


def _is_remote_only_configured(
    env: Mapping[str, str] | None = None,
) -> bool:
    """True when ``TURSO_REMOTE_ONLY=true`` is configured."""
    if env is None:
        ensure_env_loaded()
        env = os.environ
    return _env_true(env, "TURSO_REMOTE_ONLY")


_REPLICA_REBUILD_COMMAND = "hw-genie sync --rebuild"
_REPLICA_REBUILD_GUIDANCE = (
    f"Rebuild it with `{_REPLICA_REBUILD_COMMAND}`."
)
_REMOTE_ONLY_SHARED_DB_GUIDANCE = (
    "Repair the shared Turso database with `turso db shell <database>` "
    "(or restore it from a backup) and restart HW-Genie; remote-only mode "
    "has no local database file to restore or rebuild."
)


def replica_recovery_guidance(
    exc: BaseException,
    env: Mapping[str, str] | None = None,
    *,
    assume_replica: bool = False,
) -> str | None:
    """Return recovery guidance for stale/corrupt replica errors.

    ``ReplicaRecoveryError`` always returns rebuild guidance.
    ``assume_replica=True`` forces rebuild guidance for marker-based errors
    (raw driver/SQLAlchemy messages) before any environment check. Otherwise
    marker-based errors return shared Turso DB repair guidance in remote-only
    mode, rebuild guidance when a Turso Sync replica is configured, and
    restore-from-backup/recreate guidance for corrupt plain local SQLite.
    Returns ``None`` for unrelated errors.
    """
    if isinstance(exc, ReplicaRecoveryError):
        return _REPLICA_REBUILD_GUIDANCE
    corrupt = is_corrupt_replica_error(exc)
    stale = is_stale_replica_error(exc)
    if not corrupt and not stale:
        return None
    if assume_replica:
        return _REPLICA_REBUILD_GUIDANCE
    if env is None:
        ensure_env_loaded()
        env = os.environ
    if _is_remote_only_configured(env):
        return _REMOTE_ONLY_SHARED_DB_GUIDANCE
    if _has_configured_sync_replica(env):
        return _REPLICA_REBUILD_GUIDANCE
    if corrupt:
        return (
            "Restore the database from a backup or recreate it "
            "(plain local SQLite is not a Turso Sync replica)."
        )
    return None


def append_replica_recovery_guidance(
    message: str,
    exc: BaseException,
    *,
    env: Mapping[str, str] | None = None,
    assume_replica: bool = False,
) -> str:
    """Append recovery guidance when it (and its rebuild command) is absent.

    Suppresses duplicate guidance when the full guidance is already in
    ``message``, or when rebuild guidance contains ``hw-genie sync --rebuild``
    and that command is already in ``message``. Plain-SQLite restore guidance
    is still appended even if the message mentions the rebuild command.
    """
    guidance = replica_recovery_guidance(
        exc, env=env, assume_replica=assume_replica
    )
    if guidance is None:
        return message
    if guidance in message or (
        _REPLICA_REBUILD_COMMAND in guidance
        and _REPLICA_REBUILD_COMMAND in message
    ):
        return message
    if not message:
        return guidance
    return f"{message} {guidance}"


@contextmanager
def defer_sigint() -> Iterator[None]:
    """Defer SIGINT delivery across blocking native (Rust) DB calls.

    CPython runs signal handlers on the main thread only, so a SIGINT that
    arrives while the main thread is inside the Turso (Rust) native extension
    makes pyo3 ``unwrap()`` a ``PyErr(KeyboardInterrupt)`` and the process
    dies with ``pyo3_runtime.PanicException`` instead of a clean
    ``KeyboardInterrupt``. Blocking SIGINT for the duration of the native
    call defers delivery: a pending interrupt is raised as a regular
    ``KeyboardInterrupt`` in Python code right after unblocking.

    No-op off the main thread (handlers never run there) and on platforms
    without ``pthread_sigmask``. Fast local DB writes finish in milliseconds
    so a Ctrl+C landing inside them is deferred only briefly, then delivered
    as a regular ``KeyboardInterrupt`` right after unblocking. Remote
    syncs/network attempts can take longer: Ctrl+C during such a call is
    still deferred until the call returns (delivery is never lost). Sleeps
    between retries stay interruptible since they run outside the shield.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    block = getattr(signal, "pthread_sigmask", None)
    if block is None:  # e.g. Windows
        yield
        return
    try:
        prev = block(signal.SIG_BLOCK, {signal.SIGINT})
    except (OSError, RuntimeError, ValueError):
        yield
        return
    try:
        yield
    finally:
        try:
            block(signal.SIG_SETMASK, prev)
        except (OSError, RuntimeError, ValueError):
            logging.getLogger(__name__).warning(
                "defer_sigint: failed to restore signal mask", exc_info=True
            )


T = TypeVar("T")


def _should_retry_db_error(exc: BaseException, *, read_only: bool) -> bool:
    """Decide whether ``exc`` should be retried for this operation type.

    In remote-only mode, ambiguous transport failures (HTTP statuses, dropped
    connections) are not retried for write/commit/migration operations because
    the server may already have committed the statement; replaying it could
    duplicate or conflict with the write. WAL contention and DNS resolution
    failures happen before a request can reach the server and remain safe to
    retry. Read-only operations retry transport failures as usual.
    """
    if not is_transient_db_error(exc):
        return False
    if read_only or not _is_remote_only_configured():
        return True
    return is_wal_contention(exc) or is_dns_error(exc)


def retry_on_wal_contention(
    fn: Callable[[], T],
    *,
    attempts: int = 5,
    base_delay: float = 0.2,
    logger: logging.Logger | None = None,
    read_only: bool = False,
) -> T:
    """Call ``fn`` (no args), retrying transient DB errors with backoff.

    NOTE: the name is historical — this helper no longer retries only WAL
    contention. It retries transient DB errors (see
    :func:`is_transient_db_error`): WAL single-writer contention
    (``wal_insert_begin failed`` / ``database is locked``), transient Turso
    transport failures for both Turso Sync ``pull()``/``push()`` and
    remote-only HTTP queries (network errors / retryable HTTP statuses /
    dropped HTTP connections), and transient DNS resolution failures
    (``temporary failure in name resolution`` / ``name or service not known``
    / ...).

    ``read_only=True`` marks a read operation. In remote-only mode,
    write/commit/migration operations (the default ``read_only=False``) do not
    retry ambiguous transport failures because the server may already have
    committed the statement; WAL contention and DNS failures are still
    retried, and read-only operations retry transport failures too.

    Backoff is ``base_delay * 2 ** (attempt - 1)`` with random jitter
    (0.5x-1.5x) so multiple processes sharing the replica do not retry in
    lockstep and re-collide. Non-transient exceptions propagate immediately;
    the last exception is re-raised when all attempts are exhausted. Returns
    ``fn()``'s value on success.

    Each attempt runs under :func:`defer_sigint` so a Ctrl+C landing inside
    the native driver is delivered as a clean ``KeyboardInterrupt`` after
    the call instead of panicking inside Rust (pyo3 ``unwrap`` on
    ``PyErr(KeyboardInterrupt)``). The backoff sleep stays interruptible.
    """
    if attempts < 1:
        raise ValueError("attempts must be >= 1")
    for attempt in range(1, attempts + 1):
        try:
            with defer_sigint():
                return fn()
        except Exception as exc:
            if (
                not _should_retry_db_error(exc, read_only=read_only)
                or attempt == attempts
            ):
                raise
            if logger is not None:
                logger.warning(
                    "DB transient error (attempt %d/%d): %s",
                    attempt,
                    attempts,
                    exc,
                )
            jittered = base_delay * (2 ** (attempt - 1)) * random.uniform(0.5, 1.5)
            time.sleep(jittered)
    raise AssertionError("unreachable")


# Backwards-compatible alias for the historical name (the helper now retries
# any transient DB error, not just WAL contention). ``read_only`` and other
# keyword arguments are forwarded unchanged.
retry_on_transient_db_error = retry_on_wal_contention

# Reentrant lock serialising every operation that WRITES into the shared local
# replica WAL: the on-connect/on-checkout ``pull()``, the post-commit
# ``push()`` (see ``TursoReplicaDialect``), and the ``update_config`` write
# transaction. Without it, threads inside ONE process (``auth --list --fresh``
# refreshes accounts in parallel, ``hw-genie multi`` runs accounts in a thread
# pool) race each other for the single WAL writer and raise
# ``wal_insert_begin failed``. RLock so the write path may re-enter it while
# opening its own connection (whose on-connect pull also needs the lock).
_wal_io_lock = threading.RLock()

def _run_sync_method(
    conn: Any,
    method_name: str,
    *,
    attempts: int = 3,
    base_delay: float = 0.25,
) -> Any:
    """Call ``conn.<method_name>()`` under the WAL lock with retries.

    A Turso Sync replica connection exposes ``pull()`` and ``push()``, both of
    which write into the local file's WAL/sync metadata. Serialise each attempt
    with the process-wide lock (so parallel threads share one writer) and
    retry the remaining cross-process WAL contention / transient transport
    errors with backoff.
    """
    method = getattr(conn, method_name, None)
    if not callable(method):
        raise RuntimeError(
            f"the Turso Sync connection does not expose {method_name}()"
        )

    def _call() -> Any:
        with _wal_io_lock:
            return method()

    return retry_on_wal_contention(
        _call, attempts=attempts, base_delay=base_delay, logger=logger
    )


# Expected driver/transport exceptions for best-effort replica sync. pyturso
# `pull()`/`push()` route driver failures through `_run_op` and surface mapped
# `turso.lib.Error` subclasses (with OSError/ValueError for Python-side
# transport issues). Programming errors (RuntimeError from a missing sync
# method, TypeError, AttributeError...) must propagate instead of leaving every
# commit silently unpushed.
_BEST_EFFORT_SYNC_ERRORS: tuple[type[BaseException], ...] = (
    TursoError,
    OSError,
    ValueError,
)


def _pull_best_effort(conn: Any, *, label: str) -> bool:
    """Pull remote changes into a replica connection, logging failures.

    The local snapshot stays usable when a pull fails (offline/network error),
    so callers continue with cached data and retry on the next connection.
    Unexpected programming errors propagate.
    """
    try:
        _run_sync_method(conn, "pull")
    except _BEST_EFFORT_SYNC_ERRORS as exc:
        if is_stale_replica_error(exc):
            message = append_replica_recovery_guidance(
                "Turso Sync replica is stale: pull() is blocked by a WAL "
                f"checkpoint error {label}: {exc}; continuing with locally "
                "cached data.",
                exc,
                assume_replica=True,
            )
            logger.warning("%s", message)
            return False
        if is_corrupt_replica_error(exc):
            message = append_replica_recovery_guidance(
                "The local Turso Sync replica appears corrupt: pull() failed "
                f"{label}: {exc}; continuing with locally cached data.",
                exc,
                assume_replica=True,
            )
            logger.warning("%s", message)
            return False
        logger.warning(
            "Turso replica pull() failed %s; continuing with locally cached data.",
            label,
            exc_info=True,
        )
        return False
    return True


def _push_after_commit(conn: Any) -> bool:
    """Push pending local changes after a commit, logging failures.

    Writes commit to the local replica first. The commit-time push is a single
    best-effort attempt (no retry sleep while the caller may hold the WAL
    lock); a failed push leaves the change pending locally and the next commit,
    explicit sync, or background sync sends it to the remote. Unexpected
    programming errors propagate.
    """
    try:
        _run_sync_method(conn, "push", attempts=1)
    except _BEST_EFFORT_SYNC_ERRORS as exc:
        guidance = replica_recovery_guidance(exc, assume_replica=True)
        if guidance is not None:
            message = append_replica_recovery_guidance(
                "Turso replica push() failed after commit: "
                f"{exc}; local changes remain pending until the next "
                "successful push.",
                exc,
                assume_replica=True,
            )
            logger.warning("%s", message)
            return False
        logger.warning(
            "Turso replica push() failed after commit; local changes remain "
            "pending until the next successful push.",
            exc_info=True,
        )
        return False
    return True


def _unique_backup_path(path: Path, suffix: str = "pre-pyturso.bak") -> Path:
    """Return a non-existing sibling backup path for ``path``."""
    candidate = path.with_name(f"{path.name}.{suffix}")
    counter = 1
    while os.path.lexists(candidate):
        candidate = path.with_name(f"{path.name}.{suffix}.{counter}")
        counter += 1
    return candidate


@contextmanager
def _interprocess_file_lock(lock_path: Path) -> Iterator[None]:
    """Acquire an exclusive cross-process lock via ``lock_path``."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    fcntl_module: Any = None
    msvcrt_module: Any = None
    locked = False
    try:
        try:
            import fcntl as fcntl_module
        except ImportError:
            fcntl_module = None
        if fcntl_module is not None:
            fcntl_module.flock(fd, fcntl_module.LOCK_EX)
            locked = True
        else:
            try:
                import msvcrt as msvcrt_module
            except ImportError:
                msvcrt_module = None
            if msvcrt_module is not None:
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"\0")
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt_module.locking(fd, msvcrt_module.LK_LOCK, 1)
                locked = True
        yield
    finally:
        if locked:
            try:
                if fcntl_module is not None:
                    fcntl_module.flock(fd, fcntl_module.LOCK_UN)
                elif msvcrt_module is not None:
                    msvcrt_module.locking(fd, msvcrt_module.LK_UNLCK, 1)
            except OSError:
                pass
        os.close(fd)


def _inspect_replica_metadata(info_path: Path) -> str | None:
    """Classify replica metadata: ``pyturso`` / ``libsql`` / ``unknown`` / None."""
    if not info_path.exists():
        return None
    try:
        data = json.loads(info_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "unknown"
    if not isinstance(data, dict):
        return "unknown"
    version = data.get("version")
    if isinstance(version, str):
        return "pyturso"
    if (
        isinstance(version, (int, float))
        and not isinstance(version, bool)
        and ("generation" in data or "durable_frame_num" in data)
    ):
        return "libsql"
    return "unknown"


def _prepare_local_replica_metadata(path: object) -> None:
    """Move incompatible libSQL replica metadata aside before Turso Sync opens it.

    A local replica file created by the previous libSQL driver has a
    ``<db>-info`` sidecar whose ``version`` field is numeric and which also
    contains ``generation`` or ``durable_frame_num``, while pyturso requires
    ``version`` to be a string. Leave valid pyturso metadata alone; for that
    old format rename the metadata sidecars to ``*.pre-pyturso.bak`` under an
    inter-process file lock so concurrent starts see a consistent state. The
    local database file is kept intact and Turso Sync initializes fresh sync
    metadata (and pulls remote changes) on the next connection.
    """
    if not isinstance(path, str) or not path or path == ":memory:":
        return
    info_path = Path(f"{path}-info")
    changes_path = Path(f"{path}-changes")
    kind = _inspect_replica_metadata(info_path)
    if kind in ("pyturso", "unknown"):
        return
    if kind is None and not changes_path.exists():
        return
    lock_path = Path(f"{path}-info.lock")
    try:
        with _interprocess_file_lock(lock_path):
            kind = _inspect_replica_metadata(info_path)
            if kind == "pyturso" or kind == "unknown":
                return
            if kind is None and not changes_path.exists():
                return
            for suffix in ("-info", "-changes"):
                source = Path(f"{path}{suffix}")
                if not source.exists():
                    continue
                backup = _unique_backup_path(source)
                try:
                    source.replace(backup)
                except FileNotFoundError:
                    continue
                logger.warning(
                    "Renamed incompatible libSQL replica metadata %s -> %s; "
                    "Turso Sync will initialize fresh sync metadata.",
                    source,
                    backup,
                )
    except OSError:
        logger.warning(
            "Could not prepare legacy replica metadata for %s; leaving it in place.",
            path,
            exc_info=True,
        )


class TursoReplicaDialect(TursoSyncDialect):
    """Turso Sync dialect for local replicas with explicit pull/push control.

    Pyturso opens a local file and syncs with the remote through explicit
    ``pull()``/``push()`` calls. This dialect wires those into the SQLAlchemy
    lifecycle:

    - pyturso's implicit bootstrap-on-empty is disabled by default so opening a
      connection never touches the network when automatic sync is off; the
      connection-time ``pull()`` initializes an empty replica instead. An
      explicit ``bootstrap_if_empty=true`` query parameter is kept only while
      automatic sync is enabled; with ``TURSO_SYNC_ON_CONNECT=false`` (or
      thread-local sync suppression) it is forced off to avoid network access;
    - new connections pull once before use (unless ``TURSO_SYNC_ON_CONNECT``
      is false or the URL opts into per-checkout pulls via
      ``pull_on_checkout=true``);
    - ``commit()`` pushes the committed local changes to the remote;
    - connection open is serialised and retried on transient errors.

    ``pull_on_checkout=true`` is used by remote-isolated engines (the
    ``TURSO_READ_REMOTE`` / remote ``DATABASE_URL`` modes). Their pool
    connections are refreshed on every checkout so reads stay as fresh as a
    direct remote query without losing the local replica cache.
    """

    supports_statement_cache = True
    _replica_mode = False
    _checkout_pull = False

    @classmethod
    def import_dbapi(cls) -> Any:
        import turso.sync

        return turso.sync

    def create_connect_args(self, url: URL) -> tuple[list[Any], dict[str, Any]]:
        query = {k: str(v) for k, v in dict(url.query).items()}
        checkout_pull = query.pop("pull_on_checkout", "false").lower() in (
            "true",
            "1",
            "yes",
        )
        modified = url.set(query=query)
        cargs, cparams = super().create_connect_args(modified)
        cargs_list = [str(arg) for arg in cargs if arg is not None]
        path = cargs_list[0] if cargs_list else None
        if (
            path is not None
            and path != ":memory:"
            and not os.path.isabs(path)
        ):
            cargs_list[0] = os.path.abspath(path)
        cparams = dict(cparams)
        # Pyturso defaults bootstrap_if_empty=True, which would access the
        # network during connect() even when automatic sync is disabled. The
        # explicit pull-on-connect/checkout path initializes an empty replica
        # instead. An explicit bootstrap_if_empty=true is kept only while
        # automatic sync is enabled; connect() forces it off when sync is
        # disabled or suppressed on the current thread.
        if "bootstrap_if_empty" not in cparams:
            cparams["bootstrap_if_empty"] = False
        self._replica_mode = True
        self._checkout_pull = checkout_pull
        return cargs_list, cparams

    def connect(self, *cargs: Any, **cparams: Any) -> Any:
        """Open a DBAPI connection, serialised and retried on transient errors."""
        sync_enabled = self._replica_mode and _sync_on_connect_enabled()
        connect_params = dict(cparams)
        if self._replica_mode and not sync_enabled:
            # With automatic sync off/ suppressed, never let pyturso's
            # bootstrap-on-empty touch the network while opening an empty file.
            connect_params["bootstrap_if_empty"] = False
        bootstrap_requested = bool(connect_params.get("bootstrap_if_empty", False))
        bootstrapped_empty = False

        def _open() -> Any:
            nonlocal bootstrapped_empty
            bootstrapped_empty = False
            with _wal_io_lock:
                bootstrap_this_attempt = False
                if cargs:
                    _prepare_local_replica_metadata(cargs[0])
                    if bootstrap_requested and _empty_local_db_file(cargs[0]):
                        bootstrap_this_attempt = True
                conn = super(TursoReplicaDialect, self).connect(
                    *cargs, **connect_params
                )
                bootstrapped_empty = bootstrap_this_attempt
                return conn

        conn = retry_on_wal_contention(
            _open, attempts=3, base_delay=0.25, logger=logger
        )
        if (
            self._replica_mode
            and not self._checkout_pull
            and sync_enabled
            and not bootstrapped_empty
        ):
            _pull_best_effort(conn, label="on connect")
        return conn

    def do_commit(self, dbapi_connection: Any) -> None:
        """Commit locally, then push the committed changes to the remote."""
        super().do_commit(dbapi_connection)
        if self._replica_mode and _sync_on_connect_enabled():
            _push_after_commit(dbapi_connection)


# Register our lifecycle-aware dialect for the Turso Sync scheme. Programmatic
# registration takes precedence over the stock pyturso entry point.
registry.register("sqlite.turso_sync", __name__, "TursoReplicaDialect")


# SQLAlchemy's pysqlite dialect uses ``sqlite_version_info`` for feature
# gates; report the SQLite compatibility level provided by Turso
# (>=3.47.0). Update both constants when Turso's SQLite compatibility changes.
_TURSO_REMOTE_SQLITE_VERSION_INFO = (3, 47, 0)
_TURSO_REMOTE_SQLITE_VERSION = "3.47.0"
_DBAPI_EXCEPTION_NAMES = (
    "Warning",
    "Error",
    "InterfaceError",
    "DatabaseError",
    "DataError",
    "OperationalError",
    "IntegrityError",
    "InternalError",
    "ProgrammingError",
    "NotSupportedError",
)


class _TursoRemoteDBAPIShim:
    """Minimal DBAPI module adapter for SQLAlchemy's pysqlite dialect.

    ``turso_serverless`` exposes the DB-API exception hierarchy but lacks the
    ``sqlite3`` module metadata (``sqlite_version_info`` and
    ``sqlite_version``) SQLAlchemy reads during dialect init. The shim
    supplies that metadata and uses the driver's exception classes when
    present, falling back to ``sqlite3`` exceptions only when the driver lacks
    them. Other attributes are delegated to the remote driver module.
    """

    sqlite_version_info = _TURSO_REMOTE_SQLITE_VERSION_INFO
    sqlite_version = _TURSO_REMOTE_SQLITE_VERSION
    apilevel = "2.0"
    threadsafety = 1
    paramstyle = "qmark"

    def __init__(self, module: Any) -> None:
        self._module = module
        for name in _DBAPI_EXCEPTION_NAMES:
            setattr(
                self,
                name,
                getattr(module, name, getattr(sqlite3, name)),
            )

    def __getattr__(self, name: str) -> Any:
        return getattr(self._module, name)


_remote_dbapi_cache: tuple[Any, _TursoRemoteDBAPIShim] | None = None
_remote_dbapi_lock = threading.Lock()


def _turso_remote_dbapi_shim() -> _TursoRemoteDBAPIShim:
    """Return a cached DBAPI shim for the loaded ``turso_serverless`` module."""
    global _remote_dbapi_cache
    import turso_serverless  # type: ignore[import-untyped]

    with _remote_dbapi_lock:
        cached = _remote_dbapi_cache
        if cached is None or cached[0] is not turso_serverless:
            cached = (turso_serverless, _TursoRemoteDBAPIShim(turso_serverless))
            _remote_dbapi_cache = cached
        return cached[1]


class TursoRemoteDialect(SQLiteDialect_pysqlite):
    """Dialect for direct HTTP queries to a Turso database via turso-serverless.

    Connections are stateless HTTP requests against ``remote_url`` and carry
    their transaction state on the server, so there is no local file, replica
    sync, or connection-level SQLite UDF setup.
    """

    supports_statement_cache = True

    @classmethod
    def import_dbapi(cls) -> Any:
        return _turso_remote_dbapi_shim()

    @classmethod
    def get_pool_class(cls, url: URL) -> type[NullPool]:
        # threadsafety=1 means the DBAPI module may be shared across threads
        # but individual connections must not be reused across threads. Use
        # NullPool so each checkout creates a fresh stateless HTTP session
        # (and transactions reuse that connection only for their duration).
        # This also avoids SingletonThreadPool for host-only URLs.
        return NullPool

    def on_connect(self) -> Callable[[Any], None]:
        # The remote driver has no create_function(); HW-Genie does not use the
        # regexp/floor UDFs that the stock pysqlite dialect installs.
        return lambda conn: None

    def create_connect_args(
        self, url: URL
    ) -> tuple[list[Any], dict[str, Any]]:
        return [], {}

    def connect(self, *cargs: Any, **cparams: Any) -> Any:
        """Construct a remote DBAPI connection from connect arguments.

        ``turso_serverless.connect`` only creates the HTTP session object; no
        network I/O happens until a statement executes. Query-level retries
        (``retry_on_wal_contention`` around DB operations) retry transient HTTP
        failures such as ``HTTP status 503``.
        """
        params = dict(cparams)
        remote_url = params.pop("remote_url", None)
        if not remote_url:
            raise ValueError(
                "sqlite+turso_remote requires a remote_url connect argument"
            )
        token = params.pop("auth_token", None)
        _unset = object()
        isolation_level = params.pop("isolation_level", _unset)
        if isolation_level is _unset:
            isolation_level = "DEFERRED"
        if params:
            unexpected = ", ".join(sorted(params))
            raise TypeError(
                "Unexpected connect arguments for sqlite+turso_remote: "
                f"{unexpected}"
            )
        dbapi = getattr(self, "dbapi", None) or self.import_dbapi()

        return dbapi.connect(
            remote_url,
            auth_token=token,
            isolation_level=isolation_level,
        )

    def is_disconnect(
        self, e: Any, connection: Any, cursor: Any
    ) -> bool:
        """Treat driver closed-connection errors as pool disconnects.

        ``turso_serverless`` raises
        ``ProgrammingError("Cannot operate on a closed connection")`` while the
        inherited pysqlite dialect checks sqlite3's closed-database message.
        Only the DBAPI ``ProgrammingError`` class with those closed messages is
        treated as a disconnect; other exception classes are not.
        """
        dbapi = getattr(self, "dbapi", None) or self.import_dbapi()
        if not isinstance(e, dbapi.ProgrammingError):
            return False
        message = str(e).lower()
        return (
            "cannot operate on a closed connection" in message
            or "cannot operate on a closed database" in message
        )


registry.register("sqlite.turso_remote", __name__, "TursoRemoteDialect")


# Matches an auth_token (or authToken) query parameter anywhere in a logged
# string (e.g. a SQLAlchemy connection URL) so it can be masked. Tokens are
# long base64url/JWT-like strings with no whitespace or '&'.
_TOKEN_RE = re.compile(r"(auth_token=|authToken=)\S+", re.IGNORECASE)
_USERINFO_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+._-]*://)([^/\s@]+)@")


def mask_sensitive(value: str) -> str:
    """Mask auth_token/authToken query params and URL userinfo in a string."""
    if not value:
        return value
    masked = _USERINFO_RE.sub(r"\1***@", value)
    return _TOKEN_RE.sub(r"\1***", masked)


class TokenMaskingFilter(logging.Filter):
    """Redacts Turso auth tokens (query params and URL userinfo) from logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        if _TOKEN_RE.search(msg) or _USERINFO_RE.search(msg):
            record.msg = mask_sensitive(msg)
            record.args = None
        return True


def install_token_masking_filter(logger: logging.Logger | None = None) -> None:
    """Attach :class:`TokenMaskingFilter` to the root logger's handlers.

    A ``logging.Filter`` on a logger only filters records emitted by that
    logger itself, not by child loggers (e.g. ``sqlalchemy``, ``hw_genie``).
    Tokens appear in SQLAlchemy/URL logs, so the filter must be attached to
    the *handlers* (which every record passes through) rather than the logger.
    Idempotent.
    """
    root = logging.getLogger() if logger is None else logger
    # Ensure there is at least one handler to attach to.
    if not root.handlers:
        logging.basicConfig()
    for handler in root.handlers:
        if any(isinstance(f, TokenMaskingFilter) for f in handler.filters):
            continue
        handler.addFilter(TokenMaskingFilter())


class Account(Base):
    __tablename__ = "accounts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    player_id: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    alias: Mapped[str | None] = mapped_column(String)
    player_name: Mapped[str | None] = mapped_column(String)
    level: Mapped[int | None] = mapped_column(Integer, default=0)
    gold: Mapped[int | None] = mapped_column(Integer, default=0)
    gems: Mapped[int | None] = mapped_column(Integer, default=0)
    energy: Mapped[int | None] = mapped_column(Integer, default=0)
    arena_rank: Mapped[int | None] = mapped_column(Integer, default=0)
    grand_rank: Mapped[int | None] = mapped_column(Integer, default=0)
    last_mission_id: Mapped[int | None] = mapped_column(Integer, default=None)
    memo: Mapped[str | None] = mapped_column(String, nullable=True)
    last_updated: Mapped[datetime | None] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    def update_from_dict(self, player_data: Mapping[str, Any]) -> None:
        """
        Updates account status fields from a dictionary, with type conversion.
        
        Args:
            player_data (dict): Dictionary containing player info (name, level, gold, etc.)
        """
        if "name" in player_data:
            name_val = player_data["name"]
            self.player_name = name_val.strip() if isinstance(name_val, str) else name_val
        if "memo" in player_data:
            self.memo = player_data["memo"]
        
        fields = {
            "level": "level",
            "gold": "gold",
            "gems": "gems",
            "energy": "energy",
            "arena_rank": "arena_rank",
            "grand_rank": "grand_rank"
        }
        for p_key, attr in fields.items():
            if p_key in player_data:
                try:
                    setattr(self, attr, int(player_data[p_key]))
                except (ValueError, TypeError):
                    pass


class AccountConfig(Base):
    __tablename__ = "account_configs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(Integer, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False)
    config_key: Mapped[str] = mapped_column(String, nullable=False)
    config_value: Mapped[Any] = mapped_column(JSON, nullable=True)
    __table_args__ = (UniqueConstraint("account_id", "config_key", name="_account_config_uc"),)
    # Using a unique constraint on (account_id, config_key) to ensure Key-Value uniqueness per account


class AsgardRaidTeam(Base):
    """One saved Asgard boss-battle team per account / boss / slot (1-5).

    ``boss`` is the week/boss key (``osh`` / ``maestro``). Teams are registered
    per boss because every account has a different lineup for each boss, and
    the run command executes them in ``slot`` order.
    """

    __tablename__ = "asgard_raid_teams"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(Integer, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False)
    boss: Mapped[str] = mapped_column(String, nullable=False)
    slot: Mapped[int] = mapped_column(Integer, nullable=False)
    heroes: Mapped[Any] = mapped_column(JSON, nullable=False)
    pet: Mapped[int | None] = mapped_column(Integer, nullable=True)
    favor: Mapped[Any] = mapped_column(JSON, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    memo: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())
    __table_args__ = (
        UniqueConstraint("account_id", "boss", "slot", name="_asgard_raid_team_uc"),
    )


class RunLog(Base):
    """One row per completed ``multi`` execution (daily/full/quests/...).

    Stores the structured outcome (per-account ok/failed + error summary) plus
    the full console output text, so results are visible from any environment
    that syncs the Turso replica. Rows are pruned after ``HW_LOG_KEEP_DAYS``
    (default 7; 0 disables pruning) — see ``record_run_log``.
    """

    __tablename__ = "run_logs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    finished_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    mode: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    exit_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    accounts: Mapped[Any] = mapped_column(JSON, nullable=False)
    error_summary: Mapped[str | None] = mapped_column(String, nullable=True)
    log_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    log_file: Mapped[str | None] = mapped_column(String, nullable=True)
    # 実行環境識別子（例: "ak@ak-mac"）。HWGENIE_HOST で明示上書き可能。
    hostname: Mapped[str | None] = mapped_column(String, nullable=True)


class WebGift(Base):
    """One Web Gift link in the shared catalog.

    Keyed by ``(platform, gift_id)``. ``platform`` is ``web`` or ``facebook``
    (facebook rows are recorded for identification only and never served to
    web tabs). ``expires_at`` is naive UTC; rows past expiry or older than
    ``HW_GIFT_KEEP_DAYS`` are pruned by ``core/web_gifts.py``.
    """

    __tablename__ = "web_gift"
    platform: Mapped[str] = mapped_column(String(16), primary_key=True, nullable=False)
    gift_id: Mapped[str] = mapped_column(String(128), primary_key=True, nullable=False)
    url: Mapped[str] = mapped_column(String(1024), nullable=False)
    source: Mapped[str] = mapped_column(String(128), nullable=False)
    primary_source: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    reward_json: Mapped[Any] = mapped_column(JSON, nullable=False)
    reward_is_title_fallback: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    expires_explicit: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    explicit_source: Mapped[str | None] = mapped_column(String(64), nullable=True)
    seen_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    __table_args__ = (
        Index("ix_web_gift_expires_at", "expires_at"),
        Index("ix_web_gift_seen_at", "seen_at"),
    )


class WebGiftClaim(Base):
    """Per-account result of a Web Gift attempt (claimed/already/expired/error)."""

    __tablename__ = "web_gift_claim"
    account_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True, nullable=False
    )
    platform: Mapped[str] = mapped_column(String(16), primary_key=True, nullable=False)
    gift_id: Mapped[str] = mapped_column(String(128), primary_key=True, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    claimed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    error: Mapped[str | None] = mapped_column(String, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    __table_args__ = (
        Index("ix_web_gift_claim_claimed_at", "claimed_at"),
    )


class TeamConfig(Base):
    """A team configuration observed in battle logs.

    ``config_hash`` covers the full combat-relevant config (stats included),
    while ``lineup_key`` covers only the lineup (hero order + pet + banner).
    Lineup-level matching deliberately ignores power/stat changes so past
    battles remain comparable after upgrades.
    """

    __tablename__ = "team_configs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    config_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    lineup_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    format: Mapped[str] = mapped_column(String(16), nullable=False)
    heroes_summary: Mapped[str] = mapped_column(String(64), nullable=False)
    pet_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    banner_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    config_json: Mapped[Any] = mapped_column(JSON, nullable=False)
    completeness: Mapped[str] = mapped_column(String(16), nullable=False, default="full")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)


class TeamConfigHero(Base):
    """Per-slot hero rows for a :class:`TeamConfig` (searchable form)."""

    __tablename__ = "team_config_heroes"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    team_config_id: Mapped[int] = mapped_column(Integer, ForeignKey("team_configs.id", ondelete="CASCADE"), nullable=False)
    slot: Mapped[int] = mapped_column(Integer, nullable=False)
    hero_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    level: Mapped[int | None] = mapped_column(Integer, nullable=True)
    star: Mapped[int | None] = mapped_column(Integer, nullable=True)
    power: Mapped[int | None] = mapped_column(Integer, nullable=True)
    __table_args__ = (
        UniqueConstraint("team_config_id", "slot", name="_team_config_hero_uc"),
    )


class BattleRecord(Base):
    """One observed battle (imported replay or simulation).

    Imported replays are server-produced, so ``authoritative`` is true for them;
    simulated (``source='sim'``) rows carry the predicted outcome and
    ``authoritative`` false.

    Observation sources (``api_import`` / ``hwa_import``) share one
    replay-id space: deduplication is global (not per account), so the first
    import of a replay wins and importing the same replay under another account
    is reported as a duplicate. The partial ``UNIQUE`` index on
    ``source_record_id`` (``WHERE source <> 'sim'``) enforces the same rule in
    the database. Simulations are a separate id space and are excluded from
    that index, so ``UNIQUE(source, source_record_id)`` only keeps the
    simulation stream keyed per source. ``query_matchups`` therefore filters by
    player involvement rather than by the importing ``account_id``.

    ``win`` is the replay's ``result.win`` as reported by the server. The API
    reports it from the attacker's perspective (``userId`` side), so a
    defender-imported replay keeps that same attacker-perspective value.
    ``viewer_role`` records which side the importing account was on
    (``attacker`` / ``defender`` / ``unknown``).
    """

    __tablename__ = "battle_records"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(Integer, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False, index=True)
    battle_type: Mapped[str] = mapped_column(String(16), nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    source_record_id: Mapped[str] = mapped_column(String(64), nullable=False)
    battle_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    game_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    attacker_config_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("team_configs.id"), nullable=True)
    defender_config_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("team_configs.id"), nullable=True)
    attacker_lineup_key: Mapped[str] = mapped_column(String(64), nullable=False)
    defender_lineup_key: Mapped[str] = mapped_column(String(64), nullable=False)
    matchup_key: Mapped[str] = mapped_column(String(64), nullable=False)
    attacker_player_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    defender_player_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    viewer_role: Mapped[str | None] = mapped_column(String(16), nullable=True)
    seed: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    win: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    stars: Mapped[int | None] = mapped_column(Integer, nullable=True)
    deterministic: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    authoritative: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    engine: Mapped[str] = mapped_column(String(24), nullable=False, default="game-server")
    completeness: Mapped[str] = mapped_column(String(16), nullable=False, default="full")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    __table_args__ = (
        UniqueConstraint("source", "source_record_id", name="_battle_source_uc"),
        # Global replay-id uniqueness for observation sources. Simulations use a
        # separate id space, hence the partial predicate.
        Index(
            "uq_battle_records_observation_source_record_id",
            "source_record_id",
            unique=True,
            sqlite_where=text("source <> 'sim'"),
        ),
        Index(
            "ix_battle_records_matchup",
            "battle_type",
            "game_version",
            "matchup_key",
        ),
        Index(
            "ix_battle_records_defender",
            "defender_player_id",
            "occurred_at",
        ),
        # ``battle stats -a`` filters on ``attacker_player_id OR
        # defender_player_id``; the defender index alone cannot serve the
        # attacker leg, so it would scan the whole table.
        Index(
            "ix_battle_records_attacker",
            "attacker_player_id",
            "occurred_at",
        ),
        Index(
            "ix_battle_records_type_defender_lineup",
            "battle_type",
            "defender_lineup_key",
        ),
        # Dedupe lookups by replay id for both id spaces (the composite
        # ``_battle_source_uc`` index cannot serve a lookup by id alone).
        Index("ix_battle_records_source_record_id", "source_record_id"),
        # ``prune_battles`` deletes by ``occurred_at < before`` with no other
        # predicate; ``ix_battle_records_defender`` leads with
        # ``defender_player_id`` and cannot serve it.
        Index("ix_battle_records_occurred_at", "occurred_at"),
    )


class BattleComparison(Base):
    """One prediction-vs-actual comparison of two :class:`BattleRecord` rows."""

    __tablename__ = "battle_comparisons"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(Integer, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False, index=True)
    predicted_battle_id: Mapped[int] = mapped_column(Integer, ForeignKey("battle_records.id"), nullable=False)
    actual_battle_id: Mapped[int] = mapped_column(Integer, ForeignKey("battle_records.id"), nullable=False)
    expected_win: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    actual_win: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    expected_stars: Mapped[int | None] = mapped_column(Integer, nullable=True)
    actual_stars: Mapped[int | None] = mapped_column(Integer, nullable=True)
    mismatch_type: Mapped[str] = mapped_column(String(16), nullable=False)
    delta_stars: Mapped[int | None] = mapped_column(Integer, nullable=True)
    evaluated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    __table_args__ = (
        UniqueConstraint(
            "predicted_battle_id",
            "actual_battle_id",
            name="_battle_comparison_uc",
        ),
        # ``prune_battles`` removes comparisons with
        # ``WHERE predicted_battle_id IN (...) OR actual_battle_id IN (...)``;
        # both columns need their own index or each chunk scans the whole table.
        Index(
            "ix_battle_comparisons_predicted_battle_id",
            "predicted_battle_id",
        ),
        Index(
            "ix_battle_comparisons_actual_battle_id",
            "actual_battle_id",
        ),
    )


# .env は import 時には読み込まず、初回の DB 設定構築時に ensure_env_loaded() で読む。
env_path = os.path.join(PKG_ROOT, ".env")
_env_loaded = False
_env_load_lock = threading.Lock()


def ensure_env_loaded() -> None:
    """Load ``.env`` into ``os.environ`` on first call (idempotent per process).

    ``.env`` の値は既存の環境変数を上書きする。引用符付きの値や
    ``export`` 接頭辞には対応しない（簡易パース）。
    """
    global _env_loaded
    if _env_loaded:
        return
    with _env_load_lock:
        if _env_loaded:
            return
        if os.path.exists(env_path):
            with open(env_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        key, val = line.split("=", 1)
                        os.environ[key.strip()] = val.strip()
        _env_loaded = True

DEFAULT_DB_PATH = os.path.join(PKG_ROOT, "data", "hw_genie.db")
DEFAULT_DB_URL = f"sqlite:///{DEFAULT_DB_PATH}"

logger = logging.getLogger(__name__)


class DatabaseConfig(TypedDict):
    """SQLAlchemy connect_args produced by ``build_database_config``.

    Turso Sync replica and remote-only engines carry ``remote_url`` and
    optionally ``auth_token``; plain local SQLite engines carry
    ``check_same_thread`` and ``timeout``.
    """

    remote_url: NotRequired[str]
    auth_token: NotRequired[str]
    check_same_thread: NotRequired[bool]
    timeout: NotRequired[int]


def _env_true(env: Mapping[str, str], key: str) -> bool:
    return env.get(key, "false").strip().lower() == "true"


def _strip_or_none(value: str | None) -> str | None:
    """Return ``value`` stripped, or ``None`` when unset/blank."""
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


_URL_SCHEME_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+._-]*):(.*)$", re.DOTALL)


def _normalize_url_scheme(url: str) -> str:
    """Lowercase the URL scheme so SQLAlchemy can resolve the dialect."""
    match = _URL_SCHEME_RE.match(url)
    if not match:
        return url
    scheme = match.group(1)
    if scheme == scheme.lower():
        return url
    return f"{scheme.lower()}:{match.group(2)}"
_SQLITE_PLUS_SCHEMES = frozenset(
    {"sqlite+libsql", "sqlite+turso_sync", "sqlite+turso"}
)
_LOCAL_SQLITE_SCHEMES = _SQLITE_PLUS_SCHEMES | frozenset(
    {"sqlite", "libsql", "turso"}
)
_REMOTE_URL_SCHEMES = frozenset({"http", "https", "libsql", "turso"}) | (
    _SQLITE_PLUS_SCHEMES
)
_SYNC_REPLICA_QUERY_PARAMS = frozenset(
    {
        "isolation_level",
        "experimental_features",
        "client_name",
        "long_poll_timeout_ms",
        "bootstrap_if_empty",
    }
)
_CONSUMED_REMOTE_QUERY_PARAMS = frozenset({"auth_token", "authToken", "secure"})


def _parse_url_parts(url: str) -> urllib.parse.ParseResult:
    """Parse a DB URL with SQLAlchemy semantics (``#`` is not a fragment).

    Allows ``_`` in schemes (e.g. ``sqlite+turso_sync``) and splits the query
    at the first ``?`` only, matching ``sqlalchemy.engine.url.make_url``.
    """
    match = _URL_SCHEME_RE.match(url)
    if not match:
        return urllib.parse.urlparse(url)
    scheme = match.group(1).lower()
    rest = match.group(2)
    if "?" in rest:
        before_query, query = rest.split("?", 1)
    else:
        before_query, query = rest, ""
    if before_query.startswith("//"):
        after = before_query[2:]
        if "/" in after:
            netloc, path_after = after.split("/", 1)
            path = "/" + path_after
        else:
            netloc, path = after, ""
    else:
        netloc, path = "", before_query
    return urllib.parse.ParseResult(scheme, netloc, path, "", query, "")


def _url_suffix(parsed: urllib.parse.ParseResult) -> str:
    """Return the params/query/fragment suffix of a parsed URL."""
    suffix = ""
    if parsed.params:
        suffix += f";{parsed.params}"
    if parsed.query:
        suffix += f"?{parsed.query}"
    if parsed.fragment:
        suffix += f"#{parsed.fragment}"
    return suffix


_warned_unsupported_query_params: set[tuple[str, str]] = set()
_warned_read_remote_fallback = False


def _collect_sync_query_params(
    raw_url: str,
    *,
    source: str,
    consumed: frozenset[str] = frozenset(),
    strip_fragment: bool = False,
) -> dict[str, str]:
    """Extract supported sync query params; warn once about unsupported ones.

    ``strip_fragment`` is enabled for remote URL forms (``TURSO_SYNC_URL`` and
    a host-bearing ``DATABASE_URL``) where ``#`` starts a URL fragment. Local
    SQLite URLs keep ``#`` as part of the path/query per SQLAlchemy semantics.
    """
    if strip_fragment:
        raw_url = raw_url.split("#", 1)[0]
    parsed = _parse_url_parts(raw_url)
    params: dict[str, str] = {}
    for key, value in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True):
        if key in _SYNC_REPLICA_QUERY_PARAMS:
            params[key] = value
        elif key in consumed:
            continue
        else:
            marker = (source, key)
            with _warn_lock:
                should_warn = marker not in _warned_unsupported_query_params
                if should_warn:
                    _warned_unsupported_query_params.add(marker)
            if should_warn:
                logger.warning(
                    "Ignoring unsupported %s query parameter %r for Turso Sync replica.",
                    source,
                    key,
                )
    return params


_warn_lock = threading.Lock()
_invalid_sync_interval_warned: set[str] = set()


def _parse_sync_interval(raw: str | None) -> float | None:
    """Parse ``TURSO_SYNC_INTERVAL`` (seconds); warn and return None if invalid."""
    if not raw:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = float("nan")
    if not math.isfinite(value) or value <= 0:
        # 同じ不正値の警告をプロセス内で1回に抑える（read/write engine 構築時など）。
        with _warn_lock:
            should_warn = raw not in _invalid_sync_interval_warned
            if should_warn:
                _invalid_sync_interval_warned.add(raw)
        if should_warn:
            logger.warning(
                "Invalid TURSO_SYNC_INTERVAL=%r ignored; background sync disabled.",
                raw,
            )
        return None
    return value


def _parse_remote_target(raw_url: str) -> tuple[str, str | None]:
    """Return ``(remote_url, token)`` from a Turso URL string.

    Accepts ``libsql://`` / ``turso://`` / ``https://`` / ``http://`` and
    ``sqlite+libsql://`` remote URL forms. The returned URL is https except
    for an explicit ``http://`` URL whose host is loopback (localhost /
    127.0.0.1 / ::1); non-loopback http is rejected. Query parameters
    ``auth_token`` / ``authToken`` and URL userinfo
    (``libsql://<token>@host``) are extracted as the token; ``secure=true`` and
    other URL query parameters are dropped because the remote driver takes the
    endpoint and token separately.
    """
    # Remote URLs follow normal URL semantics where ``#`` begins a fragment.
    raw_without_fragment = raw_url.split("#", 1)[0]
    parsed = _parse_url_parts(raw_without_fragment)
    scheme = parsed.scheme.lower()
    query = urllib.parse.parse_qs(parsed.query)
    token_values = query.get("auth_token") or query.get("authToken")
    token = _strip_or_none(token_values[0] if token_values else None)

    if scheme == "https":
        remote_scheme = "https"
    elif scheme == "http":
        # トークンを平文送信しないよう、ループバック以外の http は拒否する。
        if (parsed.hostname or "").lower() not in {
            "localhost",
            "127.0.0.1",
            "::1",
        }:
            raise ValueError(
                "http:// Turso remote URLs are only allowed for loopback hosts; "
                "use https://"
            )
        remote_scheme = "http"
    elif scheme in _REMOTE_URL_SCHEMES:
        remote_scheme = "https"
    else:
        # URL にトークンが含まれ得るため、例外メッセージへ生 URL を出さない。
        raise ValueError(
            f"Unsupported Turso remote URL scheme: {scheme or '<empty>'}"
        )

    netloc = parsed.netloc
    if not netloc:
        # ホストのユーザー情報にもトークンが含まれ得るため最低限の情報だけ出す。
        raise ValueError(
            f"Turso remote URL is missing a host (scheme: {scheme})"
        )
    if "@" in netloc:
        userinfo, netloc = netloc.rsplit("@", 1)
        if not token:
            token = _strip_or_none(
                urllib.parse.unquote(userinfo.split(":", 1)[0])
            )
    try:
        authority = urllib.parse.urlsplit(f"{remote_scheme}://{netloc}")
        hostname = authority.hostname
        _ = authority.port
    except ValueError:
        raise ValueError(
            f"Turso remote URL has an invalid authority (scheme: {scheme})"
        ) from None
    if not hostname:
        raise ValueError(
            f"Turso remote URL is missing a host (scheme: {scheme})"
        )
    path = parsed.path.rstrip("/")
    remote_url = urllib.parse.urlunsplit((remote_scheme, netloc, path, "", ""))
    return remote_url, token


def _remote_url_from_database_url(db_url: str) -> tuple[str, str | None] | None:
    """Return remote URL/token when ``db_url`` is a host-bearing Turso URL."""
    parsed = _parse_url_parts(db_url)
    scheme = parsed.scheme.lower()
    if scheme.startswith(("sqlite+libsql", "sqlite+turso")) and (
        scheme not in _SQLITE_PLUS_SCHEMES
    ):
        raise ValueError(f"Unsupported sqlite Turso URL scheme: {scheme}")
    if not parsed.netloc:
        return None
    if scheme in _REMOTE_URL_SCHEMES:
        return _parse_remote_target(db_url)
    return None


def _sqlite_database_component(parsed: urllib.parse.ParseResult) -> str:
    """Return the SQLAlchemy SQLite database component for a parsed URL."""
    path = parsed.path or ""
    if path.startswith("/"):
        return path[1:]
    return path


_SQLITE_URI_TRUE_TOKENS = frozenset({"true", "yes", "on", "y", "t", "1"})
_SQLITE_URI_FALSE_TOKENS = frozenset({"false", "no", "off", "n", "f", "0"})
_PYSQLITE_CONNECT_ARG_KEYS = frozenset(
    {
        "uri",
        "timeout",
        "isolation_level",
        "detect_types",
        "check_same_thread",
        "cached_statements",
    }
)


def _sqlite_uri_enabled_query_pairs(
    pairs: Sequence[tuple[str, str]],
) -> bool:
    """True when the SQLite URL query enables ``uri`` (SQLAlchemy bool token).

    A duplicate ``uri`` key is stored as a tuple by ``make_url`` and SQLAlchemy
    coerces any non-empty tuple with ``bool(tuple)`` (truthy), so duplicates
    are treated as enabled here as well.
    """
    values = [value for key, value in pairs if key == "uri"]
    if not values:
        return False
    if len(values) > 1:
        return True
    value = urllib.parse.unquote(values[0]).strip().lower()
    return value in _SQLITE_URI_TRUE_TOKENS


def _sqlite_query_mode_is_memory(
    pairs: Sequence[tuple[str, str]],
) -> bool:
    """Whether the effective SQLite URI query selects ``mode=memory``.

    SQLAlchemy's pysqlite dialect rebuilds the SQLite URI query from decoded
    values, sorted by key, and SQLite treats the first ``#`` as the fragment
    boundary. Reproduce that effective query before checking the exact
    case-sensitive ``mode=memory`` value.
    """
    grouped: dict[str, list[str]] = {}
    for key, value in pairs:
        if key in _PYSQLITE_CONNECT_ARG_KEYS:
            continue
        grouped.setdefault(key, []).append(value)
    rendered: list[str] = []
    for key in sorted(grouped):
        values = grouped[key]
        value = str(tuple(values)) if len(values) > 1 else values[0]
        rendered.append(f"{key}={value}")
    effective = "&".join(rendered).split("#", 1)[0]
    for segment in effective.split("&"):
        key, sep, value = segment.partition("=")
        if key == "mode" and sep:
            if len(grouped.get("mode", [])) != 1:
                return False
            return urllib.parse.unquote(value) == "memory"
    return False


def _ensure_sqlite_uri_flag(db_url: str) -> str:
    """Add ``uri=true`` for SQLite ``file:`` database URLs when missing.

    SQLAlchemy's pysqlite dialect only interprets ``file:...?mode=memory`` as
    a SQLite URI (and passes the query string to sqlite3) when the URL carries
    ``uri=true``; without it the URI is treated as an ordinary file name.

    The SQLAlchemy URL query is decoded when ``make_url`` parses it and emitted
    without percent-encoding again by the pysqlite dialect. To make the final
    SQLite URI query reach sqlite3 unchanged (``+``, ``%XX``, ``#``, etc.), the
    raw SQLite query components are encoded for the SQLAlchemy URL layer. Bare
    query segments without ``=`` and duplicate keys are rejected because
    SQLAlchemy's mapping cannot round-trip them safely. Empty values
    (``key=``) remain in the URL text but SQLAlchemy's ``make_url`` drops
    them, so they do not reach sqlite3.
    """
    db_url = _normalize_url_scheme(db_url)
    parsed = _parse_url_parts(db_url)
    database = _sqlite_database_component(parsed)
    if not database.startswith("file:"):
        return db_url
    if "?" in db_url:
        prefix, raw_query = db_url.split("?", 1)
    else:
        prefix, raw_query = db_url, ""
    raw_segments = raw_query.split("&") if raw_query else []
    encoded_segments: list[str] = []
    seen_keys: set[str] = set()
    uri_tokens: list[bool] = []
    uri_seen = 0
    for segment in raw_segments:
        if not segment:
            continue
        raw_key, eq, raw_value = segment.partition("=")
        decoded_key = urllib.parse.unquote_plus(raw_key)
        if decoded_key.lower() == "uri":
            uri_seen += 1
            if uri_seen > 1:
                raise ValueError(
                    "Duplicate SQLite URI query parameter: 'uri' is not "
                    "supported."
                )
            if "#" in raw_value or not eq:
                raise ValueError(
                    "Unsupported SQLite URI 'uri' parameter with '#' or no "
                    "value; use uri=true or uri=false."
                )
            token = urllib.parse.unquote_plus(raw_value).strip().lower()
            if token in _SQLITE_URI_TRUE_TOKENS:
                uri_tokens.append(True)
            elif token in _SQLITE_URI_FALSE_TOKENS:
                uri_tokens.append(False)
            else:
                raise ValueError(
                    f"Invalid SQLite URI 'uri' value {raw_value!r}; "
                    "use uri=true or uri=false."
                )
            continue
        if not eq:
            raise ValueError(
                "Unsupported SQLite URI query parameter without '=': "
                f"{decoded_key!r}; use key=value."
            )
        if decoded_key in seen_keys:
            raise ValueError(
                "Duplicate SQLite URI query parameter: "
                f"{decoded_key!r} is not supported."
            )
        seen_keys.add(decoded_key)
        encoded_key = urllib.parse.quote_plus(raw_key, safe="")
        encoded_value = urllib.parse.quote_plus(raw_value, safe="")
        encoded_segments.append(f"{encoded_key}={encoded_value}")
    if uri_tokens and not any(uri_tokens):
        # Explicit uri=false disables SQLite URI parsing; keep it as-is so
        # the pysqlite dialect opens the literal filename instead of a URI.
        return db_url
    encoded_segments.append("uri=true")
    return f"{prefix}?{'&'.join(encoded_segments)}"


def _empty_local_db_file(path: str) -> bool:
    """True when ``path`` does not exist yet or is a zero-byte file."""
    if path == ":memory:":
        return True
    try:
        return os.path.getsize(path) == 0
    except FileNotFoundError:
        return True
    except OSError as exc:
        logger.warning(
            "Could not inspect local replica file %s (%s); assuming non-empty.",
            path,
            exc,
        )
        return False


def _is_memory_database_url(
    db_url: str, *, assume_uri_if_missing: bool = False
) -> bool:
    """True for SQLite in-memory database URLs (``:memory:`` / shared memory).

    Mirrors ``_is_memory_engine`` using the SQLAlchemy database component:
    ``sqlite://`` / ``sqlite:///`` / ``sqlite:///:memory:`` and
    ``file::memory:`` / ``mode=memory`` URLs are memory, while the four-slash
    ``sqlite:////:memory:`` is the literal absolute file ``/:memory:``.
    Netloc-only ``sqlite://foo.db`` is treated as a relative file path here
    (plain config normalizes it to an explicit file URL) even though SQLAlchemy
    alone parses its database component as ``None``.

    ``assume_uri_if_missing`` is for ``build_database_config`` before it adds
    the ``uri=true`` query flag; explicit ``uri=false`` still disables URI
    interpretation.
    """
    parsed = _parse_url_parts(db_url)
    database = _sqlite_database_component(parsed)
    if not database and parsed.netloc and not (parsed.path or ""):
        database = parsed.netloc
    if not database or database == ":memory:":
        return True
    if not database.startswith("file:"):
        return False
    pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=False)
    has_uri = any(key == "uri" for key, _ in pairs)
    if has_uri:
        if not _sqlite_uri_enabled_query_pairs(pairs):
            return False
    elif not assume_uri_if_missing:
        return False
    path_is_memory = _sqlite_uri_local_path(database) == ":memory:"
    if "#" in database:
        return path_is_memory
    if path_is_memory:
        return True
    return _sqlite_query_mode_is_memory(pairs)


def _resolve_local_db_path(db_url: str) -> Path:
    """Resolve the local database file path from ``DATABASE_URL``."""
    parsed = _parse_url_parts(db_url)
    scheme = parsed.scheme.lower()
    if scheme not in _LOCAL_SQLITE_SCHEMES:
        # URL にトークンが含まれ得るため、scheme 名だけを出す。
        raise ValueError(
            "Unsupported DATABASE_URL scheme for Turso Sync replica: "
            f"{scheme or '<empty>'}"
        )
    db_url = _ensure_sqlite_uri_flag(db_url)
    parsed = _parse_url_parts(db_url)
    if _is_memory_database_url(db_url):
        raise ValueError(
            "In-memory SQLite DATABASE_URL cannot be used as a Turso Sync replica; "
            "use a local file path."
        )
    database = _sqlite_database_component(parsed)
    if database.startswith("file:"):
        pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        if not _sqlite_uri_enabled_query_pairs(pairs):
            return Path(database).absolute()
        uri_path = _sqlite_uri_local_path(database)
        if uri_path is None:
            raise ValueError(
                "Unsupported SQLite file URI authority for Turso Sync replica; "
                "use a local file path."
            )
        return Path(uri_path).absolute()
    path_str = parsed.path or ""
    if path_str.startswith("/./"):
        # ``./`` 付き相対パスはプロジェクトルート (PKG_ROOT) 基準。
        local_path = Path(PKG_ROOT) / path_str[3:].lstrip("/")
    elif path_str:
        local_path = Path(path_str)
    elif parsed.netloc:
        # ``sqlite://foo.db`` のような相対指定はホスト部がパスになる。
        local_path = Path(parsed.netloc)
    else:
        local_path = Path(DEFAULT_DB_PATH)
    return local_path.absolute()


def _isolated_replica_path(base: Path, tag: str) -> Path:
    """Return a sibling replica path as ``<stem>.<tag>.db``.

    Examples: ``hw_genie.db`` -> ``hw_genie.remote.db``;
    ``my.sqlite`` -> ``my.remote.db``; extensionless ``my`` -> ``my.remote.db``.
    """
    return base.with_name(f"{base.stem}.{tag}.db")


def _is_turso_remote_url(db_url: str) -> bool:
    return _parse_url_parts(db_url).scheme.lower() == "sqlite+turso_remote"


def _build_remote_only_config(
    remote_url: str, auth_token: str | None
) -> tuple[str, DatabaseConfig]:
    """Build the ``sqlite+turso_remote`` URL and connect args for HTTP mode.

    The engine URL carries only the remote host/port/path so logs and error
    messages never include the token; the endpoint and token are passed
    separately as connect args.
    """
    parsed = _parse_url_parts(remote_url)
    db_url = f"sqlite+turso_remote://{parsed.netloc}{parsed.path}"
    connect_args: dict[str, Any] = {"remote_url": remote_url}
    token = _strip_or_none(auth_token)
    if token:
        connect_args["auth_token"] = token
    return db_url, cast(DatabaseConfig, connect_args)


def _build_sync_replica_config(
    local_path: Path,
    remote_url: str,
    auth_token: str | None,
    *,
    pull_on_checkout: bool,
    extra_query: Mapping[str, str] | None = None,
) -> tuple[str, DatabaseConfig]:
    """Build the ``sqlite+turso_sync`` URL and Turso Sync connect args."""
    local_uri = "/" + local_path.as_posix().lstrip("/")
    db_url = f"sqlite+turso_sync:///{local_uri}"
    query = dict(extra_query or {})
    if pull_on_checkout:
        query["pull_on_checkout"] = "true"
    if query:
        db_url += f"?{urllib.parse.urlencode(query)}"
    connect_args: dict[str, Any] = {"remote_url": remote_url}
    token = _strip_or_none(auth_token)
    if token:
        connect_args["auth_token"] = token
    return db_url, cast(DatabaseConfig, connect_args)


def _replica_query_params(
    db_url: str, sync_url: str | None
) -> dict[str, str]:
    """Collect supported query params from DATABASE_URL and TURSO_SYNC_URL."""
    extra: dict[str, str] = {}
    if sync_url:
        extra.update(
            _collect_sync_query_params(
                sync_url,
                source="TURSO_SYNC_URL",
                consumed=_CONSUMED_REMOTE_QUERY_PARAMS,
                strip_fragment=True,
            )
        )
    extra.update(
        _collect_sync_query_params(
            db_url,
            source="DATABASE_URL",
            consumed=frozenset({"uri"}),
        )
    )
    return extra


def build_database_config(env: Mapping[str, str] | None = None) -> tuple[str, DatabaseConfig]:
    """Build the database connection URL and SQLAlchemy connect_args.

    Reads the relevant environment variables (or ``os.environ`` when ``env`` is
    omitted, loading ``.env`` on first use) and resolves the final ``db_url`` /
    ``connect_args`` pair. Passing an explicit ``env`` mapping avoids reading or
    mutating ``os.environ`` (it may still update process-local warning-dedupe
    state so repeated configuration builds warn once).

    Modes:

    - Plain local SQLite (default): ``DATABASE_URL`` is a local ``sqlite://``
      URL and ``TURSO_SYNC_URL`` is unset.
    - Turso Sync replica: set ``TURSO_SYNC_URL`` (with ``TURSO_AUTH_TOKEN``)
      and a local ``DATABASE_URL`` path. The local file is a replica that pulls
      on connect and pushes after commit.
    - Remote ``DATABASE_URL`` (replica): a remote ``DATABASE_URL``
      (``sqlite+libsql://host`` or ``libsql://host``) runs as a sync replica
      using an isolated local cache file (``data/hw_genie.remote.db``) that
      pulls on every checkout.
    - True remote-only: ``TURSO_REMOTE_ONLY=true`` uses a direct HTTP
      connection (``sqlite+turso_remote``) to the remote database with no local
      file or sync replica. The remote target comes from a remote-URL
      ``DATABASE_URL`` or else ``TURSO_SYNC_URL``; sync/read/write modifiers are
      ignored.
    - ``TURSO_READ_REMOTE=true``: reads use an isolated replica file
      (``<stem>.remote.db``) with pull-on-checkout and no sharing with the main
      local replica file, avoiding cross-process WAL contention while keeping
      remote reads fresh.
    """
    if env is None:
        ensure_env_loaded()
        env = os.environ

    db_url = _normalize_url_scheme(env.get("DATABASE_URL", DEFAULT_DB_URL))
    sync_url = _strip_or_none(env.get("TURSO_SYNC_URL"))
    auth_token = _strip_or_none(env.get("TURSO_AUTH_TOKEN"))

    if _env_true(env, "TURSO_REMOTE_ONLY"):
        remote_from_db_url = _remote_url_from_database_url(db_url)
        if remote_from_db_url is not None:
            remote_url, url_token = remote_from_db_url
        elif sync_url:
            remote_url, url_token = _parse_remote_target(sync_url)
        else:
            raise ValueError(
                "TURSO_REMOTE_ONLY=true requires a remote Turso URL in "
                "DATABASE_URL (libsql://..., https://..., or "
                "sqlite+libsql://...) or TURSO_SYNC_URL."
            )
        token = url_token or auth_token
        return _build_remote_only_config(remote_url, token)

    remote_from_db_url = _remote_url_from_database_url(db_url)
    if remote_from_db_url is not None:
        remote_url, url_token = remote_from_db_url
        token = url_token or auth_token
        local_path = _isolated_replica_path(Path(DEFAULT_DB_PATH), "remote")
        extra_query = _collect_sync_query_params(
            db_url,
            source="DATABASE_URL",
            consumed=_CONSUMED_REMOTE_QUERY_PARAMS,
            strip_fragment=True,
        )
        return _build_sync_replica_config(
            local_path,
            remote_url,
            token,
            pull_on_checkout=True,
            extra_query=extra_query,
        )

    if _env_true(env, "TURSO_READ_REMOTE"):
        if not sync_url:
            global _warned_read_remote_fallback
            with _warn_lock:
                should_warn = not _warned_read_remote_fallback
                if should_warn:
                    _warned_read_remote_fallback = True
            if should_warn:
                logger.warning(
                    "TURSO_READ_REMOTE=true but TURSO_SYNC_URL is not set; "
                    "falling back to local file mode."
                )
        else:
            remote_url, url_token = _parse_remote_target(sync_url)
            token = url_token or auth_token
            local_path = _isolated_replica_path(
                _resolve_local_db_path(db_url), "remote"
            )
            return _build_sync_replica_config(
                local_path,
                remote_url,
                token,
                pull_on_checkout=True,
                extra_query=_replica_query_params(db_url, sync_url),
            )

    if sync_url:
        remote_url, url_token = _parse_remote_target(sync_url)
        token = url_token or auth_token
        local_path = _resolve_local_db_path(db_url)
        return _build_sync_replica_config(
            local_path,
            remote_url,
            token,
            pull_on_checkout=False,
            extra_query=_replica_query_params(db_url, sync_url),
        )

    connect_args: dict[str, Any] = {}
    parsed_url = _parse_url_parts(db_url)
    scheme = parsed_url.scheme.lower()
    if (
        scheme in _LOCAL_SQLITE_SCHEMES
        and scheme != "sqlite"
        and _is_memory_database_url(db_url, assume_uri_if_missing=True)
    ):
        # Local ``sqlite+libsql:///:memory:`` / shared-memory URI etc. without a
        # remote target becomes standard SQLite while preserving its path and
        # query string (``file:memdb1?mode=memory`` must keep its name).
        path = parsed_url.path or ""
        if path:
            db_url = f"sqlite://{path}{_url_suffix(parsed_url)}"
        else:
            db_url = f"sqlite:///:memory:{_url_suffix(parsed_url)}"
        scheme = "sqlite"
    elif scheme in _LOCAL_SQLITE_SCHEMES and scheme != "sqlite":
        # Local ``sqlite+libsql:///...`` / ``sqlite+turso_sync:///...`` /
        # hostless ``libsql:///...`` input without a remote target uses the
        # standard local SQLite driver. A non-memory ``file:`` URI keeps its
        # URI form so query parameters (mode/cache/...) are interpreted the
        # same way as a plain ``sqlite:///file:...`` URL.
        database_component = _sqlite_database_component(parsed_url)
        if database_component.startswith("file:"):
            db_url = f"sqlite://{parsed_url.path or ''}{_url_suffix(parsed_url)}"
        else:
            local_path = _resolve_local_db_path(db_url)
            local_uri = "/" + local_path.as_posix().lstrip("/")
            db_url = f"sqlite:///{local_uri}{_url_suffix(parsed_url)}"
        scheme = "sqlite"
    elif scheme == "sqlite" and not _is_memory_database_url(db_url) and (
        parsed_url.path or ""
    ).startswith("/./"):
        # ``sqlite:///./data/...`` の ``./`` 相対パスは PKG_ROOT 基準。
        # 明示されたクエリ/フラグメント（isolation_level 等）は保持する。
        local_path = _resolve_local_db_path(db_url)
        local_uri = "/" + local_path.as_posix().lstrip("/")
        db_url = f"sqlite:///{local_uri}{_url_suffix(parsed_url)}"
    elif (
        scheme == "sqlite"
        and not _is_memory_database_url(db_url)
        and parsed_url.netloc
        and not (parsed_url.path or "")
    ):
        # ``sqlite://foo.db`` は SQLAlchemy 単体では database=None（memory）に
        # なるため、レプリカ側と同じ cwd 相対ファイルとして明示 URL に直す。
        local_path = _resolve_local_db_path(db_url)
        local_uri = "/" + local_path.as_posix().lstrip("/")
        db_url = f"sqlite:///{local_uri}{_url_suffix(parsed_url)}"
    if scheme == "sqlite" or scheme.startswith("sqlite+"):
        connect_args["check_same_thread"] = False
        connect_args["timeout"] = 30
        db_url = _ensure_sqlite_uri_flag(db_url)
    return db_url, cast(DatabaseConfig, connect_args)


def _build_write_config(
    env: Mapping[str, str],
    read_config: tuple[str, DatabaseConfig],
) -> tuple[str, DatabaseConfig]:
    """Build the write config, reusing an already-built read config."""
    if _env_true(env, "TURSO_REMOTE_ONLY"):
        return read_config
    sync_url = _strip_or_none(env.get("TURSO_SYNC_URL"))
    if not sync_url or not _env_true(env, "TURSO_WRITE_REMOTE"):
        return read_config
    db_url = _normalize_url_scheme(env.get("DATABASE_URL", DEFAULT_DB_URL))
    if _env_true(env, "TURSO_READ_REMOTE") or _remote_url_from_database_url(
        db_url
    ) is not None:
        return read_config

    remote_url, url_token = _parse_remote_target(sync_url)
    token = url_token or _strip_or_none(env.get("TURSO_AUTH_TOKEN"))
    writer_path = _isolated_replica_path(
        _resolve_local_db_path(db_url), "write"
    )
    return _build_sync_replica_config(
        writer_path,
        remote_url,
        token,
        pull_on_checkout=False,
        extra_query=_replica_query_params(db_url, sync_url),
    )


def build_write_database_config(env: Mapping[str, str] | None = None) -> tuple[str, DatabaseConfig]:
    """Build the DB config used for WRITE operations.

    With ``TURSO_WRITE_REMOTE=true``, a local ``DATABASE_URL`` and a sync URL
    (and without ``TURSO_READ_REMOTE=true``), writes go through an isolated
    writer replica file (``<stem>.write.db``, e.g.
    ``data/hw_genie.write.db``) that pushes every commit to the remote.
    ``TURSO_READ_REMOTE=true``, a remote ``DATABASE_URL``, or
    ``TURSO_REMOTE_ONLY=true`` already gives the read engine remote or
    isolated behavior, so writes share that engine instead
    (``TURSO_WRITE_REMOTE`` has no effect in those modes). For a remote
    ``DATABASE_URL``, ``TURSO_SYNC_URL`` is ignored; in remote-only mode it is
    used only as the target fallback when ``DATABASE_URL`` is not a remote
    URL. Other cases reuse the standard read config.
    """
    if env is None:
        ensure_env_loaded()
        env = os.environ
    read_config = build_database_config(env)
    return _build_write_config(env, read_config)


# Module-level cache for the lazily-initialised engine / session factory.
# The engine is intentionally NOT created at import time: it is built on the
# first call to get_engine() / get_session_local(), so importing this module
# has no side effects (safe for tests and for controlling init order).
#
# A single module-level lock guards the lazy initialisers. They are invoked
# from multiple threads once ``hw-genie multi`` runs every account's routine in
# a thread pool (see hw_genie.runner). Without the lock two threads could race
# to build competing singletons (e.g. two session factories) on first use.
_engine: Engine | None = None
_SessionLocal: sessionmaker[Session] | None = None
_write_engine: Engine | None = None
_WriteSessionLocal: sessionmaker[Session] | None = None
_init_lock = threading.RLock()
_background_sync_state: weakref.WeakKeyDictionary[
    Engine, tuple[threading.Event, threading.Thread | None]
] = weakref.WeakKeyDictionary()
_background_sync_lock = threading.Lock()
_BACKGROUND_SYNC_STOP_TIMEOUT = 5.0


def _on_checkout_pull(
    dbapi_connection: Any, connection_record: Any, connection_proxy: Any
) -> None:
    """Refresh a pull-on-checkout replica connection before it is used."""
    if not _sync_on_connect_enabled():
        return
    _pull_best_effort(dbapi_connection, label="on checkout")


def _stop_background_sync(
    engine: Engine, *, timeout: float | None = None
) -> bool:
    """Stop and join the background sync thread associated with ``engine``.

    Returns ``True`` when no background sync thread remains alive for the
    engine. The registration is kept while a thread is still alive after the
    join timeout so a later call can retry stopping it.
    """
    if timeout is None:
        timeout = _BACKGROUND_SYNC_STOP_TIMEOUT
    with _background_sync_lock:
        state = _background_sync_state.get(engine)
    if state is None:
        return True
    stop_event, thread = state
    stop_event.set()
    stopped = True
    if thread is not None and thread is threading.current_thread():
        stopped = False
        logger.warning(
            "Background Turso replica sync stop requested from its own thread; "
            "leaving it registered until it exits."
        )
    elif (
        thread is not None
        and callable(getattr(thread, "is_alive", None))
        and callable(getattr(thread, "join", None))
    ):
        if thread.is_alive():
            thread.join(timeout=timeout)
            if thread.is_alive():
                stopped = False
                logger.warning(
                    "Background Turso replica sync thread did not stop within %.1fs.",
                    timeout,
                )
    if stopped:
        with _background_sync_lock:
            if _background_sync_state.get(engine) is state:
                del _background_sync_state[engine]
    return stopped


def _start_background_sync(engine: Engine, interval: float | None) -> None:
    """Start a daemon thread that pushes/pulls a replica every sync interval.

    ``TURSO_SYNC_INTERVAL`` is only useful for long-lived processes (e.g. the
    auth-server container); short-lived CLI commands rely on the on-connect
    pull. Automatic sync respects ``TURSO_SYNC_ON_CONNECT=false`` at start and
    before every tick. The thread holds only a weak reference to ``engine`` and
    is stopped when the engine is garbage-collected or ``_stop_background_sync``
    is called.
    """
    if (
        interval is None
        or not _is_embedded_replica(engine)
        or not _env_auto_sync_enabled()
    ):
        return
    with _background_sync_lock:
        if engine in _background_sync_state:
            return
        stop_event = threading.Event()
        _background_sync_state[engine] = (stop_event, None)
    engine_ref = weakref.ref(engine)
    weakref.finalize(engine, stop_event.set)

    def _loop() -> None:
        while not stop_event.wait(interval):
            if not _env_auto_sync_enabled():
                continue
            current = engine_ref()
            if current is None:
                break
            try:
                sync_engine_once(current, attempts=1, raise_errors=True)
            except Exception:
                logger.warning("Background Turso replica sync failed", exc_info=True)
            finally:
                # Drop the strong reference before waiting again so the engine
                # can be garbage-collected and its finalizer can stop the thread.
                current = None

    thread = threading.Thread(
        target=_loop, name="hw-genie-replica-sync", daemon=True
    )
    with _background_sync_lock:
        if _background_sync_state.get(engine, (None, None))[0] is stop_event:
            _background_sync_state[engine] = (stop_event, thread)
    thread.start()


def _create_runtime_engine(
    db_url: str,
    connect_args: DatabaseConfig,
    sync_interval: float | None = None,
) -> Engine:
    # pool_pre_ping: チェックアウト前に疎通確認し、死んだコネクションを自動破棄して
    # 新規接続に切り替える。リモート専用 HTTP 接続はコネクションを張り続けず、
    # チェックアウトごとの SELECT 1 が余分な HTTP 往復になるうえ、ドライバが
    # 失敗時にストリームをリセットするため無効にする。
    is_remote_only = _is_turso_remote_url(db_url)
    engine = create_engine(
        db_url,
        connect_args=connect_args,
        pool_pre_ping=not is_remote_only,
    )
    dialect = getattr(engine, "dialect", None)
    if getattr(dialect, "_checkout_pull", False):
        event.listen(engine, "checkout", _on_checkout_pull)
    _start_background_sync(engine, sync_interval)
    return engine


def get_engine() -> Engine:
    """Return the SQLAlchemy engine, creating it on first access (lazy init)."""
    global _engine
    if _engine is None:
        with _init_lock:
            if _engine is None:
                db_url, connect_args = build_database_config()
                sync_interval = (
                    None
                    if _is_turso_remote_url(db_url)
                    else _parse_sync_interval(
                        os.environ.get("TURSO_SYNC_INTERVAL")
                    )
                )
                _engine = _create_runtime_engine(
                    db_url, connect_args, sync_interval
                )
    return _engine


def get_session_local() -> sessionmaker[Session]:
    """Return the scoped session factory, creating it on first access."""
    global _SessionLocal
    if _SessionLocal is None:
        with _init_lock:
            if _SessionLocal is None:
                _SessionLocal = sessionmaker(bind=get_engine(), expire_on_commit=False)
    return _SessionLocal


def get_write_engine() -> Engine:
    """Return the engine used for WRITE operations (see build_write_database_config).

    When remote writes are disabled (``TURSO_WRITE_REMOTE`` unset/false) the
    write engine is exactly the read engine, so no second connection is opened
    and behaviour is identical to before this feature existed.
    """
    global _write_engine
    if _write_engine is None:
        with _init_lock:
            if _write_engine is None:
                ensure_env_loaded()
                env = os.environ
                if not _env_true(env, "TURSO_WRITE_REMOTE"):
                    # No remote writes configured: reuse the (replica) read engine.
                    _write_engine = get_engine()
                else:
                    read_url, read_args = build_database_config()
                    db_url, connect_args = _build_write_config(
                        env, (read_url, read_args)
                    )
                    if db_url == read_url and connect_args == read_args:
                        # TURSO_READ_REMOTE / remote DATABASE_URL already uses an
                        # isolated replica; share the read engine for writes too.
                        _write_engine = get_engine()
                    else:
                        sync_interval = (
                            None
                            if _is_turso_remote_url(db_url)
                            else _parse_sync_interval(
                                os.environ.get("TURSO_SYNC_INTERVAL")
                            )
                        )
                        _write_engine = _create_runtime_engine(
                            db_url, connect_args, sync_interval
                        )
    return _write_engine


def get_write_session_local() -> sessionmaker[Session]:
    """Return the session factory used for WRITE operations.

    When remote writes are disabled the write session is the read session,
    resolved on every call (not cached) so that test patching of
    ``get_session_local`` stays effective across tests.
    """
    global _WriteSessionLocal
    if _WriteSessionLocal is None or get_write_engine() is get_engine():
        if get_write_engine() is get_engine():
            # Delegate to the read session factory (remote-write disabled).
            # Resolved on every call so live patching of get_session_local
            # (used by tests) is respected.
            return get_session_local()
        with _init_lock:
            if _WriteSessionLocal is None:
                _WriteSessionLocal = sessionmaker(
                    bind=get_write_engine(), expire_on_commit=False
                )
    return _WriteSessionLocal


_REPLICA_FILE_SUFFIXES = (
    "",
    "-wal",
    "-shm",
    "-info",
    "-changes",
    "-wal-revert",
    "-journal",
)


def _runtime_engines() -> list[Engine]:
    """Return the currently cached read/write engines without duplicates."""
    engines: list[Engine] = []
    for engine in (_write_engine, _engine):
        if engine is not None and all(engine is not seen for seen in engines):
            engines.append(engine)
    return engines


def _stop_runtime_background_syncs(*, timeout: float | None = None) -> bool:
    """Stop and join background sync threads for cached runtime engines.

    Call this before taking ``_wal_io_lock`` when disposing engines or moving
    replica files so a background thread waiting for the lock can finish
    instead of waking up after disposal. Returns ``True`` when all threads
    stopped.
    """
    with _init_lock:
        engines = _runtime_engines()
    all_stopped = True
    for engine in engines:
        if not _stop_background_sync(engine, timeout=timeout):
            all_stopped = False
    return all_stopped


def _dispose_runtime_engines() -> bool:
    """Stop background sync threads, then dispose cached engines.

    All background sync threads are stopped and joined before any engine is
    disposed. An engine whose background thread is still alive after the join
    timeout is left undisposed and the caches are kept so a later call can
    retry; returns ``False`` in that case. On success the module-level
    engine/session caches are reset and ``True`` is returned.
    """
    global _engine, _SessionLocal, _write_engine, _WriteSessionLocal
    with _init_lock:
        engines = _runtime_engines()
        stopped = {id(engine): _stop_background_sync(engine) for engine in engines}
        if not all(stopped.values()):
            return False
        for engine in engines:
            try:
                engine.dispose()
            except Exception:
                logger.warning(
                    "Failed to dispose a runtime engine during replica rebuild.",
                    exc_info=True,
                )
        _engine = None
        _SessionLocal = None
        _write_engine = None
        _WriteSessionLocal = None
        return True


_DEFAULT_SYNC_BACKUP_KEEP = 3


def sync_backup_keep_count(env: Mapping[str, str] | None = None) -> int:
    """Backup generations retained per replica file (``HW_SYNC_BACKUP_KEEP``).

    Uses ``_DEFAULT_SYNC_BACKUP_KEEP`` when unset or invalid; 0 or negative
    disables pruning. When ``env`` is None, ``.env`` is loaded and
    ``os.environ`` is used.
    """
    if env is None:
        ensure_env_loaded()
        env = os.environ
    try:
        return int(
            env.get("HW_SYNC_BACKUP_KEEP", str(_DEFAULT_SYNC_BACKUP_KEEP))
        )
    except (TypeError, ValueError):
        return _DEFAULT_SYNC_BACKUP_KEEP


def _configured_replica_paths(
    env: Mapping[str, str] | None = None,
) -> list[Path]:
    """Return local paths of configured Turso Sync replica engines.

    Reuses ``build_database_config`` / ``build_write_database_config`` to detect
    embedded replicas (``sqlite+turso_sync``) without opening engines or
    touching files. When ``env`` is None, ``.env`` is loaded and
    ``os.environ`` is used.
    """
    if env is None:
        ensure_env_loaded()
        env = os.environ
    replica_paths: list[Path] = []
    for builder in (build_database_config, build_write_database_config):
        db_url, _ = builder(env)
        parsed = _parse_url_parts(db_url)
        if parsed.scheme.lower() != "sqlite+turso_sync":
            continue
        path = _resolve_local_db_path(db_url)
        if os.name != "nt":
            raw_path = str(path)
            if raw_path.startswith("//") and not raw_path.startswith("///"):
                path = Path("/" + raw_path.lstrip("/"))
        if path not in replica_paths:
            replica_paths.append(path)
    return replica_paths


def _cached_directory_entries(
    parent: Path, cache: dict[Path, list[Path] | None]
) -> list[Path] | None:
    """Return entries for ``parent``, scanning the directory at most once.

    A missing directory (``FileNotFoundError``) is cached as an empty list.
    Any other ``OSError`` (e.g. permission failure) logs a warning, caches
    ``None``, and returns ``None``; callers must not treat that as an empty
    directory. Both states are cached per parent so listing is attempted once.
    """
    if parent in cache:
        return cache[parent]
    try:
        entries = list(parent.iterdir())
    except FileNotFoundError:
        cache[parent] = []
        return cache[parent]
    except OSError:
        logger.warning(
            "Failed to list replica backup directory %s.",
            parent,
            exc_info=True,
        )
        cache[parent] = None
        return None
    cache[parent] = entries
    return entries


def _stale_replica_backup_pattern(source: Path) -> re.Pattern[str]:
    """Regex matching exact stale-replica backup names for ``source``."""
    base_name = f"{source.name}.stale-replica.bak"
    return re.compile(re.escape(base_name) + r"(?:\.([1-9][0-9]*))?")


def _next_stale_replica_backup_path(
    source: Path,
    directory_entries: dict[Path, list[Path] | None] | None = None,
) -> Path:
    """Return the next monotonic generation backup path for ``source``.

    Base ``<source.name>.stale-replica.bak`` is generation 0 and ``.1``, ``.2``
    ... are later generations. Monotonic selection (``.<max_generation+1>``) is
    used when the directory listing succeeds, then advances while
    ``os.path.lexists`` reports the candidate taken (case-insensitive collision
    or dangling symlink included) so an existing backup is never overwritten.
    When listing fails, falls back to existence-based non-overwriting free-name
    selection; the chosen generation may move backward in that fallback, but an
    existing backup is never overwritten.
    """
    cache = {} if directory_entries is None else directory_entries
    entries = _cached_directory_entries(source.parent, cache)
    if entries is None:
        return _unique_backup_path(source, "stale-replica.bak")
    pattern = _stale_replica_backup_pattern(source)
    max_generation: int | None = None
    for child in entries:
        match = pattern.fullmatch(child.name)
        if match is None:
            continue
        generation = (
            int(match.group(1)) if match.group(1) is not None else 0
        )
        if max_generation is None or generation > max_generation:
            max_generation = generation
    base_name = f"{source.name}.stale-replica.bak"
    generation = 0 if max_generation is None else max_generation + 1
    while True:
        candidate = (
            source.with_name(base_name)
            if generation == 0
            else source.with_name(f"{base_name}.{generation}")
        )
        if not os.path.lexists(candidate):
            return candidate
        generation += 1


def _prune_stale_replica_backups(
    replica_paths: Sequence[Path],
    *,
    keep: int,
    protected: Iterable[Path] = (),
    directory_entries: dict[Path, list[Path] | None] | None = None,
) -> list[Path]:
    """Prune old ``*.stale-replica.bak*`` backups for configured replica files.

    Each configured replica path and ``_REPLICA_FILE_SUFFIXES`` source file has
    its own generation sequence: ``<source.name>.stale-replica.bak`` is
    generation 0 and ``.1`` / ``.2`` ... are later generations. ``keep`` newest
    backups per source file are retained using file ``st_mtime_ns`` (ties
    broken by higher generation); if any stat fails for a source group that
    group falls back to generation order. ``keep <= 0`` disables pruning. Only
    exact backup names for the configured sources are considered (no unrelated
    files or lock files). Paths in ``protected`` (newly created backups) are
    never deleted. Deletion is best-effort: an ``OSError`` is logged and
    pruning continues.
    """
    if keep <= 0:
        return []
    cache = {} if directory_entries is None else directory_entries
    protected_set = set(protected)
    pruned: list[Path] = []
    for path in replica_paths:
        for suffix in _REPLICA_FILE_SUFFIXES:
            source = Path(f"{path}{suffix}")
            pattern = _stale_replica_backup_pattern(source)
            source_entries = _cached_directory_entries(source.parent, cache)
            if source_entries is None:
                continue
            entries: list[tuple[int, Path]] = []
            for child in source_entries:
                match = pattern.fullmatch(child.name)
                if match is None:
                    continue
                generation = (
                    int(match.group(1)) if match.group(1) is not None else 0
                )
                entries.append((generation, child))
            if not entries:
                continue
            try:
                with_mtime: list[tuple[int, int, Path]] = []
                for generation, child in entries:
                    file_stat = child.stat()
                    if not stat.S_ISREG(file_stat.st_mode):
                        continue
                    with_mtime.append(
                        (file_stat.st_mtime_ns, generation, child)
                    )
                ordered = [
                    child
                    for _mtime, _generation, child in sorted(
                        with_mtime,
                        key=lambda item: (item[0], item[1]),
                        reverse=True,
                    )
                ]
            except OSError:
                fallback = [
                    (generation, child)
                    for generation, child in entries
                    if os.path.isfile(child)
                ]
                ordered = [
                    child
                    for _generation, child in sorted(
                        fallback, key=lambda item: item[0], reverse=True
                    )
                ]
            if len(ordered) <= keep:
                continue
            kept = set(ordered[:keep])
            kept |= {child for child in ordered if child in protected_set}
            if len(kept) > keep:
                for child in reversed(ordered):
                    if len(kept) <= keep:
                        break
                    if child in protected_set:
                        continue
                    if child in kept:
                        kept.remove(child)
            for child in ordered:
                if child in kept:
                    continue
                try:
                    child.unlink()
                except OSError:
                    logger.warning(
                        "Failed to prune old replica backup %s; leaving it in "
                        "place.",
                        child,
                        exc_info=True,
                    )
                    continue
                logger.info(
                    "Pruned old replica backup %s (retaining up to %d "
                    "generations per source file).",
                    child,
                    keep,
                )
                pruned.append(child)
    return pruned


def rebuild_local_replica(
    env: Mapping[str, str] | None = None,
) -> list[tuple[Path, Path]]:
    """Move the local Turso Sync replica and sidecars aside for a fresh bootstrap.

    Only embedded Turso Sync replicas (``sqlite+turso_sync`` configurations,
    including isolated read/write replicas) are touched; plain local SQLite is
    never moved or deleted. Runtime background sync threads are stopped and
    joined before ``_wal_io_lock`` is acquired; if any thread is still alive
    after the join timeout, no files are moved and ``RuntimeError`` is raised.
    Runtime engines are then disposed and the module-level engine/session
    caches are reset so the next ``sync`` opens an empty replica and
    bootstraps it from the remote. Returns ``(original, backup)`` pairs for
    every moved file. Raises ``ValueError`` when no embedded replica is
    configured.
    """
    if env is None:
        ensure_env_loaded()
        env = os.environ
    replica_paths = _configured_replica_paths(env)
    if not replica_paths:
        raise ValueError(
            "no local Turso Sync replica is configured; --rebuild only "
            "applies to embedded replicas (plain local SQLite is never touched)"
        )
    if not _stop_runtime_background_syncs():
        raise RuntimeError(
            "background Turso replica sync thread did not stop; "
            "refusing to rebuild the local replica"
        )
    moved: list[tuple[Path, Path]] = []
    keep = sync_backup_keep_count(env)
    with _wal_io_lock:
        # Serialise with other processes via each replica's ``<path>-info.lock``
        # (the lock file itself is not in ``_REPLICA_FILE_SUFFIXES`` and is
        # never moved). Stop other processes using the replica before running.
        with ExitStack() as stack:
            for lock_path in sorted(
                Path(f"{path}-info.lock") for path in replica_paths
            ):
                stack.enter_context(_interprocess_file_lock(lock_path))
            if not _dispose_runtime_engines():
                raise RuntimeError(
                    "background Turso replica sync thread did not stop; "
                    "refusing to rebuild the local replica"
                )
            directory_entries: dict[Path, list[Path] | None] = {}
            for path in replica_paths:
                for suffix in _REPLICA_FILE_SUFFIXES:
                    source = Path(f"{path}{suffix}")
                    if not source.exists():
                        continue
                    backup = _next_stale_replica_backup_path(
                        source, directory_entries
                    )
                    try:
                        source.replace(backup)
                    except FileNotFoundError:
                        continue
                    except OSError:
                        for original, saved in reversed(moved):
                            try:
                                saved.replace(original)
                            except OSError:
                                logger.warning(
                                    "Failed to roll back replica rebuild file %s; "
                                    "backup remains at %s",
                                    original,
                                    saved,
                                    exc_info=True,
                                )
                        raise
                    moved.append((source, backup))
                    cached_parent = directory_entries.get(backup.parent)
                    if cached_parent is not None:
                        cached_parent.append(backup)
            _prune_stale_replica_backups(
                replica_paths,
                keep=keep,
                protected=[backup for _source, backup in moved],
                directory_entries=directory_entries,
            )
    return moved


class SchemaVersionError(RuntimeError):
    """The stored schema version cannot be used by this client.

    Raised when a local snapshot or the authoritative value is newer than
    ``SCHEMA_VERSION``, when a replica's shared schema cannot be verified
    (fail closed), when a remote primary's version cannot be read, or when
    ``schema_meta`` has an unusable shape. ``hint`` carries the cause-specific
    recovery step so the CLI can print it without parsing the message.
    """

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(message)
        self.hint = hint


# ``schema_meta`` に保存するスキーマバージョン。``TURSO_SYNC_URL`` または
# リモート URL 形式の ``DATABASE_URL`` 設定時は Turso と同期される。
# 索引・列を追加・変更したら必ず +1 する。``init_db`` は
# 起動時にまずメモリ DB 以外の各 engine のローカル値を読み、すべて一致して
# いれば ``create_all`` と ``_apply_light_migrations`` をスキップする。
SCHEMA_VERSION = 3

# スキーマバージョンの読み書き SQL。読み取りは書き込み側の UPSERT と同じ
# 数値解釈（``CAST``）に揃え、``"2abc"`` のような値が毎回 migration を
# 誘発しないようにする。UPSERT の比較は NULL 行も昇順に扱う（``COALESCE``）
# ため、値が NULL でも次の書き込みで修復される。
_SCHEMA_VERSION_SELECT = (
    "SELECT CAST(value AS INTEGER) FROM schema_meta WHERE key='version'"
)
_SCHEMA_VERSION_UPSERT = (
    "INSERT INTO schema_meta(key, value) VALUES('version', ?) "
    "ON CONFLICT(key) DO UPDATE SET value=excluded.value "
    "WHERE COALESCE(CAST(schema_meta.value AS INTEGER), 0) "
    "< CAST(excluded.value AS INTEGER)"
)

# 既存テーブルに後から追加されたカラム（create_all はテーブル作成のみで、
# 既存テーブルへのカラム追加は行わないため、init_db で ALTER する）。
_ADDITIONAL_COLUMNS: dict[str, dict[str, str]] = {
    "run_logs": {"hostname": "VARCHAR"},
    "battle_records": {"viewer_role": "VARCHAR(16)"},
    "web_gift": {
        "reward_is_title_fallback": "BOOLEAN NOT NULL DEFAULT 0",
        "expires_explicit": "BOOLEAN NOT NULL DEFAULT 0",
        "explicit_source": "VARCHAR(64)",
    },
}

# 既存 DB にも後から張る索引はモデルの ``Index``（``__table_args__`` /
# ``index=True``）から導出する。索引定義をここや生 SQL で二重管理しない。
#
# モデルから削除した索引は既存 DB に残り続けるため、``init_db`` で明示的に
# 落とす（無駄な書き込みコストを残さない）。
_OBSOLETE_INDEXES: dict[str, tuple[str, ...]] = {
    "battle_records": ("ix_battle_records_lineup",),
}


def _model_index_statements(dialect: Dialect) -> list[tuple[str, Index]]:
    """``CREATE INDEX IF NOT EXISTS`` 文をモデルの ``Index`` から導出する。

    索引定義をモデルとマイグレーションで二重管理しないための仕組み。
    ``IF NOT EXISTS`` は同名・別定義の索引を検出しないため、定義が食い違うと
    新規 DB と既存 DB でスキーマがずれる。文は常にモデルから生成する。
    """
    statements: list[tuple[str, Index]] = []
    for table in Base.metadata.sorted_tables:
        for index in sorted(table.indexes, key=lambda idx: idx.name or ""):
            statement = str(
                CreateIndex(index, if_not_exists=True).compile(dialect=dialect)
            )
            statements.append((statement, index))
    return statements


_SQL_QUOTED_OR_NOT_EQUAL_RE = re.compile(
    r"""'(?:''|[^'])*'|"(?:""|[^"])*"|`(?:``|[^`])*`|\[[^\]]*\]|(?:<>|!=)"""
)


_SQL_PAREN_TOKEN_RE = re.compile(
    r"""'(?:''|[^'])*'|"(?:""|[^"])*"|`(?:``|[^`])*`|\[[^\]]*\]|[()]"""
)


def _has_outer_parens(value: str) -> bool:
    """True when the first ``(`` matches the final ``)`` of ``value``."""
    depth = 0
    for match in _SQL_PAREN_TOKEN_RE.finditer(value):
        token = match.group(0)
        if token == "(":
            depth += 1
        elif token == ")":
            depth -= 1
            if depth == 0:
                return match.end() == len(value)
            if depth < 0:
                return False
    return False


def _normalize_sql_fragment(fragment: str) -> str:
    """Compare SQL fragments ignoring case/whitespace/outer parens.

    ``<>`` outside quoted literals/identifiers is normalized to ``!=`` because
    pyturso may store the latter in ``sqlite_master`` for a model predicate
    written as ``<>``.
    """
    text_value = " ".join(fragment.split()).lower()
    while (
        text_value.startswith("(")
        and text_value.endswith(")")
        and _has_outer_parens(text_value)
    ):
        text_value = text_value[1:-1].strip()
    # Only operators outside quoted literals/identifiers are normalized.
    compact = text_value.replace(" ", "")
    return _SQL_QUOTED_OR_NOT_EQUAL_RE.sub(
        lambda match: "!=" if match.group(0) == "<>" else match.group(0),
        compact,
    )


def _index_predicate(conn: Connection, index_name: str) -> str | None:
    """Return the normalized ``WHERE`` predicate of an index, if it is partial."""
    sql = conn.exec_driver_sql(
        "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?",
        (index_name,),
    ).scalar()
    if not sql:
        return None
    lowered = sql.lower()
    position = lowered.rfind(" where ")
    if position == -1:
        return None
    return _normalize_sql_fragment(sql[position + len(" where ") :])


def _model_index_predicate(conn: Connection, index: Index) -> str | None:
    """Return the normalized ``WHERE`` predicate the model declares, if any."""
    where = index.dialect_options["sqlite"]["where"]
    if where is None:
        return None
    compiled = where.compile(
        dialect=conn.dialect, compile_kwargs={"literal_binds": True}
    )
    return _normalize_sql_fragment(str(compiled))


def _index_definition(
    conn: Connection, table_name: str, index_name: str
) -> tuple[bool, tuple[str, ...], bool, str | None] | None:
    """Return ``(unique, columns, partial, predicate)`` or ``None`` if absent."""
    rows = conn.exec_driver_sql(f"PRAGMA index_list({table_name})").all()
    for row in rows:
        # PRAGMA index_list: (seq, name, unique, origin, partial)
        if row[1] != index_name:
            continue
        columns = tuple(
            info[2]
            for info in conn.exec_driver_sql(
                f"PRAGMA index_info({index_name})"
            ).all()
        )
        partial = bool(row[4]) if len(row) > 4 else False
        predicate = _index_predicate(conn, index_name) if partial else None
        return bool(row[2]), columns, partial, predicate
    return None


def _index_matches_definition(conn: Connection, index: Index) -> bool | None:
    """True/False when the index exists (matching or not), ``None`` if absent.

    ``CREATE INDEX IF NOT EXISTS`` only compares names, so an index that was
    created by an older model with different columns (or without UNIQUE) would
    silently survive. Comparing ``PRAGMA index_info`` column order, the
    ``index_list`` unique/partial flags and the partial-index ``WHERE``
    predicate detects that drift. The predicate matters most: a non-partial
    UNIQUE index left over the same name would reject ``sim`` rows whose
    ``source_record_id`` collides with an observation.
    """
    existing = _index_definition(conn, cast(Table, index.table).name, cast(str, index.name))
    if existing is None:
        return None
    unique, columns, partial, predicate = existing
    expected = tuple(column.name for column in index.columns)
    expected_predicate = _model_index_predicate(conn, index)
    return (
        unique == bool(index.unique)
        and columns == expected
        and partial == (expected_predicate is not None)
        and predicate == expected_predicate
    )


def _index_targets_exist(conn: Connection, index: Index) -> bool:
    """True when the index's table and every indexed column are present.

    ``_apply_light_migrations`` also runs against reduced or legacy schemas
    (tests build a minimal schema, old DBs may predate a table), so a model
    index can reference a table or column that is simply not there. Creating
    the index must then be skipped instead of failing startup; a driver error
    during inspection is treated the same way (not verifiable == not ours to
    enforce).
    """
    table_name = cast(Table, index.table).name
    try:
        if not inspect(conn).has_table(table_name):
            return False
        existing = {
            row[1] for row in conn.exec_driver_sql(f"PRAGMA table_info({table_name})")
        }
    except OperationalError:
        return False
    return all(column.name in existing for column in index.columns)


def _index_has_duplicate_keys(conn: Connection, index: Index) -> bool | None:
    """True when the existing rows already violate ``index``'s UNIQUE key.

    SQLite treats NULLs as distinct in UNIQUE indexes: two rows that share a
    key but hold NULL in one of the indexed columns do not conflict, so such
    rows must not block the index either. Nullable indexed columns are
    therefore excluded from the duplicate check (``<col> IS NOT NULL``), in
    addition to the partial-index predicate when one is defined.

    Returns ``None`` when the check cannot be run at all (missing table or
    column, or a driver ``OperationalError``): callers skip the index rather
    than aborting startup over a schema they cannot validate.
    """
    columns = ", ".join(column.name for column in index.columns)
    conditions: list[str] = []
    where = index.dialect_options["sqlite"]["where"]
    if where is not None:
        conditions.append(
            "("
            + str(
                where.compile(
                    dialect=conn.dialect, compile_kwargs={"literal_binds": True}
                )
            )
            + ")"
        )
    for column in index.columns:
        # ``nullable is not False`` also covers unknown metadata; adding
        # ``IS NOT NULL`` to a NOT NULL column is a no-op, so it never hides
        # a real duplicate.
        if column.nullable is not False:
            conditions.append(f"{column.name} IS NOT NULL")
    statement = f"SELECT 1 FROM {cast(Table, index.table).name}"
    if conditions:
        statement += " WHERE " + " AND ".join(conditions)
    statement += f" GROUP BY {columns} HAVING COUNT(*) > 1 LIMIT 1"
    try:
        return conn.exec_driver_sql(statement).first() is not None
    except OperationalError:
        return None


def _ensure_ddl_transaction(conn: Connection) -> None:
    """Force a driver-level ``BEGIN`` before running index DDL.

    pysqlite's legacy isolation mode defers the real ``BEGIN`` until the first
    DML, so DDL statements (``DROP INDEX`` / ``CREATE INDEX``) are not covered
    by the logical transaction ``engine.begin()`` opens and are committed
    immediately. Without an explicit ``BEGIN`` a failed ``CREATE`` would leave
    a dropped index missing (e.g. the UNIQUE index) with no rollback. Mirrors
    :func:`hw_genie.core.battle_log._ensure_driver_transaction`.
    """
    dbapi_connection = conn.connection.dbapi_connection
    if getattr(dbapi_connection, "in_transaction", True) is False:
        conn.exec_driver_sql("BEGIN")


def _sqlite_uri_local_path(database: str) -> str | None:
    """Extract a local filesystem path from a SQLite ``file:`` URI name.

    SQLite ends the URI at the first ``#`` (fragment) before percent-decoding,
    so ``hash#name.db`` opens ``hash`` while ``hash%23name.db`` opens
    ``hash#name.db``.
    """
    rest = database[len("file:") :]
    if rest.startswith("//"):
        after = rest[2:]
        if "/" in after:
            authority_part, path_part = after.split("/", 1)
            path_part = "/" + path_part
        else:
            authority_part, path_part = after, ""
    else:
        authority_part, path_part = "", rest
    authority = urllib.parse.unquote(authority_part).lower()
    if authority and authority != "localhost":
        return None
    path_part = path_part.split("#", 1)[0]
    path = urllib.parse.unquote(path_part)
    if not path:
        return None
    if os.name == "nt" and re.match(r"^/[A-Za-z]:", path):
        path = path[1:]
    return path


def _local_db_file_path(engine: Engine) -> str | None:
    """Return the absolute path of the engine's local DB file.

    ``None`` for in-memory databases, non-SQLite engines, and objects that do
    not expose a SQLAlchemy URL. Local file engines (plain SQLite and Turso
    Sync replicas) read and sync that file.
    """
    url = getattr(engine, "url", None)
    if url is None:
        return None
    if not url.drivername.startswith(("sqlite", "libsql")):
        return None
    if _is_memory_engine(engine):
        return None
    if url.host:
        return None
    database = url.database
    if not database or database == ":memory:":
        return None
    if database.startswith("file:"):
        uri_pairs: list[tuple[str, str]] = []
        for key, value in url.query.items():
            if isinstance(value, (tuple, list)):
                uri_pairs.extend((key, str(item)) for item in value)
            else:
                uri_pairs.append((key, str(value)))
        if not _sqlite_uri_enabled_query_pairs(uri_pairs):
            return os.path.abspath(database)
        path = _sqlite_uri_local_path(database)
        if path is None:
            return None
        return os.path.abspath(path)
    return os.path.abspath(database)


def _is_memory_engine(engine: Engine) -> bool:
    """True for an in-memory database (no persisted schema or version).

    The check is made on the URL's database component, so a file whose path
    merely contains ``:memory:`` is not misclassified. An absent database
    component (``sqlite://``), ``:memory:``, and URI filenames that select
    shared memory (``file:...?mode=memory&uri=true``) are all in-memory.
    """
    url = getattr(engine, "url", None)
    if url is None:
        return False
    database = url.database or ""
    if not database:
        # ``sqlite://foo.db`` has database=None and host="foo.db"; treat a
        # host-bearing URL as a file path, not as in-memory.
        return not getattr(url, "host", None)
    if database == ":memory:":
        return True
    if not database.startswith("file:"):
        return False
    pairs: list[tuple[str, str]] = []
    for key, value in url.query.items():
        if isinstance(value, (tuple, list)):
            pairs.extend((key, str(item)) for item in value)
        else:
            pairs.append((key, str(value)))
    if not _sqlite_uri_enabled_query_pairs(pairs):
        return False
    path_is_memory = _sqlite_uri_local_path(database) == ":memory:"
    if "#" in database:
        return path_is_memory
    if path_is_memory:
        return True
    return _sqlite_query_mode_is_memory(pairs)


def _ensure_local_db_directory(engine: Engine) -> None:
    """Create the parent directory of a local file database.

    ``init_db`` must do this before the first read: SQLite cannot open a file
    whose parent directory is missing (``unable to open database file``), and
    a fresh clone has no ``data/`` yet. Remote engines have no local file, so
    there is nothing to create.
    """
    path = _local_db_file_path(engine)
    if path is None:
        return
    db_dir = os.path.dirname(path)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)


def _describe_engine(engine: Engine) -> str:
    """Return a safe identifier for ``engine`` for error messages.

    Local file databases are identified by their path; remote engines by
    driver/host/database without credentials.
    """
    path = _local_db_file_path(engine)
    if path is not None:
        return path
    url = getattr(engine, "url", None)
    if url is None:
        return repr(engine)
    return f"{url.drivername}://{url.host or 'local'}/{url.database or ''}"


def _column_affinity(declared: str) -> str:
    """Return SQLite's type affinity for a declared column type.

    Follows SQLite's documented substring rules in order (``INT`` first, then
    ``CHAR``/``CLOB``/``TEXT``, then ``BLOB``, then ``REAL``/``FLOA``/``DOUB``,
    else ``NUMERIC``). Matching whole affinity classes avoids the accidental
    substring hits of a plain type-name search (e.g. ``POINT`` is INTEGER
    affinity, ``STRING`` is NUMERIC, not text).
    """
    normalized = declared.upper()
    if "INT" in normalized:
        return "INTEGER"
    if any(marker in normalized for marker in ("CHAR", "CLOB", "TEXT")):
        return "TEXT"
    if "BLOB" in normalized or not normalized.strip():
        return "BLOB"
    if any(marker in normalized for marker in ("REAL", "FLOA", "DOUB")):
        return "REAL"
    return "NUMERIC"


def _column_accepts_text_key(declared: str) -> bool:
    """True when ``key`` can hold the ``'version'`` text.

    ``key`` must have TEXT affinity or no declared type. An INTEGER-affinity
    ``key`` is a rowid alias (``key INTEGER PRIMARY KEY``), so inserting
    ``'version'`` fails with ``datatype mismatch``; numeric, BLOB and numeric-
    affinity declarations are rejected as well.
    """
    if not declared:
        return True
    return _column_affinity(declared) == "TEXT"


def _column_is_numeric_readable(declared: str) -> bool:
    """True when a declared column type can be read with ``CAST(... AS INTEGER)``.

    SQLite's dynamic typing lets any stored value be cast, so every affinity
    other than BLOB is accepted, as is an untyped column.
    """
    if not declared:
        return True
    return _column_affinity(declared) != "BLOB"


def _schema_meta_shape_error(
    source: str,
    reason: str,
    *,
    shared: bool = False,
    env: Mapping[str, str] | None = None,
) -> SchemaVersionError:
    """Build the error for a ``schema_meta`` table with an unusable shape.

    ``shared`` selects the recovery hint: in remote-only mode
    (``TURSO_REMOTE_ONLY=true``) the shared Turso database is repaired with
    ``turso db shell`` and HW-Genie restarts (there is no local replica to
    sync), a Turso Sync replica pulls the repaired shared database with
    ``hw-genie sync``, and a plain local database must be restored or
    recreated. ``env`` overrides ``os.environ`` for remote-only detection.
    """
    if shared:
        if _is_remote_only_configured(env):
            hint = (
                "Fix schema_meta on the shared Turso database with `turso db "
                "shell <database>` (recreate it as key VARCHAR PRIMARY KEY, "
                "value VARCHAR), then restart HW-Genie (see "
                "docs/db/schema.md#スキーマバージョン)."
            )
        else:
            hint = (
                "Fix schema_meta on the shared database with `turso db shell "
                "<database>` (recreate it as key VARCHAR PRIMARY KEY, value "
                "VARCHAR), run `hw-genie sync`, then restart (see "
                "docs/db/schema.md#スキーマバージョン)."
            )
    else:
        hint = (
            "Restore this local database from a backup, or recreate it (see "
            "docs/db/schema.md#スキーマバージョン). Recreating it drops the "
            "stored version, so the next start re-creates schema_meta and "
            "migrates from scratch."
        )
    return SchemaVersionError(
        f"schema_meta in {source} {reason}; expected "
        "(key ... PRIMARY KEY, value ...) with a numeric-readable value.",
        hint=hint,
    )


def _validate_schema_meta_rows(
    rows: Iterable[Sequence[Any]],
    source: str,
    *,
    shared: bool = False,
    env: Mapping[str, str] | None = None,
) -> None:
    """Reject a ``schema_meta`` shape that cannot store or read a version.

    ``rows`` are ``PRAGMA table_info(schema_meta)`` rows from the same
    connection that reads the version: ``(cid, name, type, notnull,
    default, pk)``. The primary key must be exactly the single column
    ``key`` (``ON CONFLICT(key)`` fails for any other key set, including a
    composite one). ``key``/``value`` are matched case-insensitively. The
    table is unusable without both columns, with a ``key`` that is not TEXT
    affinity or untyped (``INTEGER PRIMARY KEY`` is a rowid alias and the
    version INSERT fails with ``datatype mismatch``), with a
    non-numeric-readable ``value``, or with another ``NOT NULL`` column that
    has no default (the version INSERT would fail). ``shared`` selects the
    recovery hint (Turso Sync replica sync vs remote-only shared DB repair vs
    plain local restore/recreate). ``env`` overrides ``os.environ`` for
    remote-only detection. A table that does not exist yet (empty ``rows``)
    is the normal "not initialised" case and is left to the version query.
    """
    if not rows:
        return
    columns = {}
    for row in rows:
        name = str(row[1])
        columns[name.lower()] = (
            name,
            str(row[2] or "").strip().lower(),
            bool(row[3]) if len(row) > 3 else False,
            row[4] if len(row) > 4 else None,
            int(row[5]) if len(row) > 5 and row[5] else 0,
        )
    key = columns.get("key")
    if key is None:
        raise _schema_meta_shape_error(
            source, "has no 'key' column", shared=shared, env=env
        )
    key_type = key[1]
    if not _column_accepts_text_key(key_type):
        raise _schema_meta_shape_error(
            source,
            f"declares 'key' as {key_type!r}, which cannot hold the "
            "'version' text (use TEXT affinity or leave it untyped)",
            shared=shared,
            env=env,
        )
    pk_columns = sorted(
        (entry[4], entry[0].lower())
        for entry in columns.values()
        if entry[4]
    )
    if pk_columns != [(1, "key")]:
        if not pk_columns or pk_columns[0][1] != "key":
            raise _schema_meta_shape_error(
                source,
                "does not declare 'key' as the PRIMARY KEY",
                shared=shared,
                env=env,
            )
        names = ", ".join(name for _position, name in pk_columns)
        raise _schema_meta_shape_error(
            source,
            f"declares a PRIMARY KEY over ({names}); only (key) is supported",
            shared=shared,
            env=env,
        )
    value = columns.get("value")
    if value is None:
        raise _schema_meta_shape_error(
            source, "has no 'value' column", shared=shared, env=env
        )
    value_type = value[1]
    if not _column_is_numeric_readable(value_type):
        raise _schema_meta_shape_error(
            source,
            f"declares 'value' as a non-numeric type {value_type!r}",
            shared=shared,
            env=env,
        )
    for name, _type, notnull, default, _pk in columns.values():
        if name.lower() in ("key", "value"):
            continue
        if notnull and default is None:
            raise _schema_meta_shape_error(
                source,
                f"has NOT NULL column {name!r} without a default; the "
                "version INSERT would fail",
                shared=shared,
                env=env,
            )



def _is_missing_schema_meta(exc: BaseException) -> bool:
    """True when a query failed because the ``schema_meta`` table is absent.

    The table name is matched with a word boundary so a look-alike table
    (``schema_meta_old``) is not mistaken for ``schema_meta``. ``no such
    column`` is deliberately not matched here; a table without the ``value``
    column is a different (fatal) schema handled by
    :func:`_is_schema_meta_missing_value_column`.
    """
    message = str(exc).lower()
    return (
        re.search(
            r"no such table:\s*(?:[a-z0-9_]+\.)?[\"']?schema_meta\b", message
        )
        is not None
    )


def _is_schema_meta_missing_value_column(exc: BaseException) -> bool:
    """True when ``schema_meta`` exists but has no ``value`` column.

    ``init_db`` cannot read or repair the version in this shape, so it stops
    with ``SchemaVersionError`` instead of running migrations on every start.
    """
    message = str(exc).lower()
    return (
        re.search(
            r"no such column:\s*(?:[a-z0-9_]+\.)*[\"']?value\b", message
        )
        is not None
    )


def _read_version_via(
    read: Callable[[], Any],
    *,
    source: str,
    shared: bool = False,
    env: Mapping[str, str] | None = None,
) -> int | None:
    """Run a version read with transient retries and missing-table handling.

    ``read`` is a zero-arg callable that acquires its own connection and
    returns the raw stored value. A missing ``schema_meta`` table is the normal
    "not initialised yet" case and maps to ``0``; any other failure maps to
    ``None`` (unknown), which the caller resolves per configuration (migrate a
    local file or fail closed for a remote primary). A ``schema_meta`` table
    without the ``value`` column is an unrecoverable shape and raises
    ``SchemaVersionError`` naming ``source``; ``shared`` selects its hint and
    ``env`` overrides ``os.environ`` for remote-only detection.
    """

    def _read() -> int:
        raw = read()
        return 0 if raw is None else int(raw)

    try:
        return retry_on_wal_contention(_read, logger=logger, read_only=True)
    except SchemaVersionError:
        # A shape error cannot be fixed by retrying and must not be downgraded
        # to "unknown" (that would run migrations on every start).
        raise
    except Exception as exc:
        if _is_missing_schema_meta(exc):
            logger.debug("schema_meta is not available yet: %s", exc)
            return 0
        if _is_schema_meta_missing_value_column(exc):
            raise _schema_meta_shape_error(
                source, "has no 'value' column", shared=shared, env=env
            ) from exc
        logger.warning(
            "Failed to read the schema version from %s; the value is unknown, "
            "so migrations may run or the command may fail closed depending "
            "on the configuration.",
            source,
            exc_info=True,
        )
        return None


# Engines whose ``schema_meta`` shape has already been validated. Remote
# connections are a network round-trip per statement, so a healthy database
# is read with the single version SELECT; ``PRAGMA table_info`` runs only when
# the version would trigger a migration (unknown, 0, or older than
# ``SCHEMA_VERSION``), and the result is remembered for the life of the engine
# object.
_validated_schema_meta_engines: "weakref.WeakSet" = weakref.WeakSet()
_schema_meta_shape_lock = threading.Lock()


def _schema_meta_shape_is_cached(engine: Engine) -> bool:
    """True when this engine's ``schema_meta`` shape was already validated."""
    try:
        with _schema_meta_shape_lock:
            return engine in _validated_schema_meta_engines
    except TypeError:
        return False


def _cache_schema_meta_shape(engine: Engine) -> None:
    """Remember that ``engine`` has a usable ``schema_meta`` shape."""
    try:
        with _schema_meta_shape_lock:
            _validated_schema_meta_engines.add(engine)
    except TypeError:
        pass


def _version_triggers_migration(value: int | None) -> bool:
    """True when ``value`` makes ``init_db`` run (or attempt) a migration."""
    return value is None or value == 0 or value < SCHEMA_VERSION


def _ensure_schema_meta_shape(fetch_rows: Callable[[], Iterable[Sequence[Any]]], engine: Engine, source: str) -> None:
    """Validate ``engine``'s ``schema_meta`` shape once, unless already cached."""
    if _schema_meta_shape_is_cached(engine):
        return
    _validate_schema_meta_rows(
        fetch_rows(), source, shared=_engine_uses_shared_database(engine)
    )
    _cache_schema_meta_shape(engine)


def _read_version_with_shape_check(
    read_version: Callable[[], int | None], fetch_rows: Callable[[], Iterable[Sequence[Any]]], engine: Engine, source: str
) -> int | None:
    """Read a version, validating the shape whenever migration may follow.

    Any version that is unknown, 0, or older than ``SCHEMA_VERSION`` can lead
    to DDL and an ``ON CONFLICT(key)`` UPSERT, so the shape is inspected even
    for a stale non-zero value (a bad shape must not turn into a migration loop
    that fails on every start). A current or newer version needs no DDL and is
    read with the single SELECT. A failed SELECT (e.g. a missing ``value``
    column) is inspected as well. A successful validation is cached per engine.
    """
    try:
        value = read_version()
    except Exception:
        _ensure_schema_meta_shape(fetch_rows, engine, source)
        raise
    if _version_triggers_migration(value):
        _ensure_schema_meta_shape(fetch_rows, engine, source)
    return value


def _read_schema_version(engine: Engine) -> int | None:
    """Read the stored schema version for ``engine``'s database.

    Plain local file engines read the row straight from that file. Turso Sync
    replicas read through the sync engine with automatic pull/push suspended so
    the startup check stays local without opening the replica via stdlib
    ``sqlite3`` (mixing SQLite engines can invalidate pyturso's sync WAL).
    Engines without a local file use the engine. The shape check
    (``PRAGMA table_info``) runs on the same
    connection as the version read, so the two cannot disagree, and is
    performed whenever the value would trigger a migration (unknown, ``0``, or
    older than ``SCHEMA_VERSION``).

    The value is read with ``CAST(... AS INTEGER)``, so a non-numeric stored
    value reads as ``0`` and triggers migrations. Returns ``0`` when the
    table or row is absent. A missing local file is ``0`` for plain SQLite
    (the next migration creates it) but ``None`` for a Turso Sync replica: the
    replica must be created by a pull first, so its shared schema is not known
    yet. Returns ``None`` when the value cannot be determined at all
    (e.g. the read failed), which is distinct from a known version of ``0``.

    For an on-connect pull Turso Sync replica, when automatic sync is enabled,
    the connection used for this read under suspended sync is invalidated and
    not returned to the pool, so later database operations in the same process
    that would reuse it open a fresh connection and run the normal on-connect
    pull. When automatic sync is disabled, no on-connect pull runs, so the
    connection is returned to the pool for reuse. Checkout-pull replicas
    refresh on every checkout, so their connection is returned to the pool
    unchanged.
    """
    path = _local_db_file_path(engine)
    if path is not None and not os.path.exists(path):
        if _is_embedded_replica(engine):
            logger.debug(
                "Turso Sync replica %s has not been created yet; sync it before "
                "reading its schema version.",
                path,
            )
            return None
        # 空の DB ファイルを作らずに済ませる（テーブルも無いので 0）。
        return 0

    source = _describe_engine(engine)
    shared = _engine_uses_shared_database(engine)

    def _read() -> int | None:
        if path is not None and not _is_embedded_replica(engine):
            # WAL モードのプレーン SQLite は read-only URI だと読めないこと
            # があるため read-write で開く（このクエリは読み取りのみ）。短い
            # timeout で開き、競合は retry_on_wal_contention に任せる。
            conn = sqlite3.connect(path, timeout=5)
            try:
                try:
                    row = conn.execute(_SCHEMA_VERSION_SELECT).fetchone()
                except sqlite3.OperationalError:
                    rows = conn.execute(
                        "PRAGMA table_info(schema_meta)"
                    ).fetchall()
                    _validate_schema_meta_rows(rows, source, shared=shared)
                    raise
                raw = row[0] if row else None
                value = 0 if raw is None else int(raw)
                if _version_triggers_migration(
                    value
                ) and not _schema_meta_shape_is_cached(engine):
                    rows = conn.execute(
                        "PRAGMA table_info(schema_meta)"
                    ).fetchall()
                    _validate_schema_meta_rows(rows, source, shared=shared)
                    _cache_schema_meta_shape(engine)
            finally:
                conn.close()
            return raw
        # Turso Sync レプリカは pyturso 接続を使う。stdlib sqlite3 で同じ
        # ファイルを開くと pyturso の同期 WAL 状態と競合し、次回プロセスの
        # pull が checkpoint エラーになる。自動同期を抑止して接続し、起動時の
        # 高速チェックをローカル読み取りのまま保つ。
        with _suspend_on_connect_sync():
            with engine.connect() as live_conn:
                try:
                    return _read_version_with_shape_check(
                        lambda: live_conn.exec_driver_sql(
                            _SCHEMA_VERSION_SELECT
                        ).scalar(),
                        lambda: live_conn.exec_driver_sql(
                            "PRAGMA table_info(schema_meta)"
                        ).all(),
                        engine,
                        source,
                    )
                finally:
                    # on-connect pull レプリカの同期抑止中の接続をプールへ
                    # 残すと、同じプロセス内の後続 DB 操作がその接続を再利用
                    # して on-connect pull を受けられなくなる。invalidate で
                    # DBAPI 接続を破棄し、実利用時に新規接続で pull させる。
                    # checkout-pull レプリカは毎 checkout で pull するため
                    # 接続を破棄しない。自動同期が無効なら pull も走らないため
                    # 破棄しない。
                    if (
                        _is_embedded_replica(engine)
                        and not getattr(
                            getattr(engine, "dialect", None),
                            "_checkout_pull",
                            False,
                        )
                        and _env_auto_sync_enabled()
                    ):
                        live_conn.invalidate()

    return _read_version_via(_read, source=source, shared=shared)


_auto_sync_thread_state = threading.local()


def _auto_sync_suppressed() -> bool:
    """True while the current thread is inside ``_suspend_on_connect_sync``."""
    return getattr(_auto_sync_thread_state, "suspend_depth", 0) > 0


def _env_auto_sync_enabled() -> bool:
    """Env setting for automatic sync (``TURSO_SYNC_ON_CONNECT``)."""
    return os.environ.get("TURSO_SYNC_ON_CONNECT", "true").strip().lower() != "false"


def _sync_on_connect_enabled() -> bool:
    """True unless auto sync is disabled in the env or suppressed on this thread."""
    if _auto_sync_suppressed():
        return False
    return _env_auto_sync_enabled()


def _is_embedded_replica(engine: Engine) -> bool:
    """True for a local Turso Sync replica engine (no host)."""
    url = getattr(engine, "url", None)
    if url is None:
        return False
    if getattr(url, "host", None):
        return False
    return getattr(url, "drivername", "") == "sqlite+turso_sync" or bool(
        url.query.get("remote_url") or url.query.get("sync_url")
    )


def _engine_uses_shared_database(engine: Engine) -> bool:
    """True when ``engine``'s schema is owned by a shared/replica database.

    A non-local engine and a Turso Sync replica both mirror or directly use a
    shared Turso database, so a broken ``schema_meta`` must be repaired there
    (and pulled with ``hw-genie sync`` for a sync replica). A plain local file
    has no shared owner and is restored or recreated instead.
    """
    if getattr(engine, "url", None) is None:
        return False
    return _local_db_file_path(engine) is None or _is_embedded_replica(engine)


@contextmanager
def _suspend_on_connect_sync() -> Iterator[None]:
    """Suppress automatic replica sync on the current thread only.

    An explicit ``sync_engine_once`` already pushes and pulls the snapshot;
    keeping automatic pull-on-connect/checkout or push-after-commit enabled on
    the connection it opens would sync twice. The suppression is thread-local
    (reference-counted for nested calls) so background sync threads or other
    workers can still pull/push their own connections. Other threads see the
    user's ``TURSO_SYNC_ON_CONNECT`` setting unchanged.
    """
    depth = getattr(_auto_sync_thread_state, "suspend_depth", 0)
    _auto_sync_thread_state.suspend_depth = depth + 1
    try:
        yield
    finally:
        _auto_sync_thread_state.suspend_depth = depth


def sync_engine_once(
    engine: Engine, *, raise_errors: bool = False, attempts: int = 3
) -> bool:
    """Push local changes and pull remote changes once for a replica engine.

    A non-replica engine with a SQLAlchemy URL returns ``False`` before opening
    a connection (nothing to sync). For a non-empty Turso Sync replica the
    explicit sync runs one ``push()`` followed by one ``pull()`` on a
    connection. For an empty/missing local replica it runs a bootstrap
    ``pull()`` before ``push()`` so the snapshot is created from the remote
    (the empty check is evaluated once before ``connect()`` and fixed across
    retries); automatic pull-on-connect/checkout and push-after-commit are
    suspended for the call so a single invocation cannot sync twice. The
    return value reflects whether this sync succeeded. A failure is logged as a
    warning and returns ``False``; ``raise_errors=True`` re-raises it so a CLI
    caller can print the underlying cause. ``attempts`` controls the
    transient-error retry count (``hw-genie sync`` uses more attempts than the
    startup check).
    """
    if getattr(engine, "url", None) is not None and not _is_embedded_replica(engine):
        return False

    # Decide the bootstrap order before connect() can create the replica file.
    # Keep it fixed across retry attempts too.
    local_path = _local_db_file_path(engine)
    bootstrap_pull = local_path is not None and _empty_local_db_file(local_path)
    method_names = ("pull", "push") if bootstrap_pull else ("push", "pull")

    def _sync() -> None:
        with _suspend_on_connect_sync():
            with engine.connect() as conn:
                raw = conn.connection.dbapi_connection
                for method_name in method_names:
                    method = getattr(raw, method_name, None)
                    if not callable(method):
                        raise RuntimeError(
                            "the Turso Sync connection does not expose "
                            f"{method_name}(); the replica snapshot cannot be "
                            "synchronised"
                        )
                    # WAL への書き込みはプロセス内の他の書き込みと直列化する。
                    # ロックはこの試行内だけ保持し、再試行のバックオフ中は解放する。
                    with _wal_io_lock:
                        method()

    try:
        retry_on_wal_contention(
            _sync, attempts=attempts, base_delay=0.25, logger=logger
        )
    except Exception as exc:
        if is_stale_replica_error(exc):
            message = append_replica_recovery_guidance(
                "local Turso Sync replica is stale: its WAL cannot be "
                f"checkpointed ({exc}).",
                exc,
                assume_replica=True,
            )
            if raise_errors:
                raise StaleReplicaError(message) from exc
            logger.warning("%s", message)
            return False
        if is_corrupt_replica_error(exc):
            message = append_replica_recovery_guidance(
                f"local Turso Sync replica appears corrupt ({exc}).",
                exc,
                assume_replica=True,
            )
            if raise_errors:
                raise CorruptReplicaError(message) from exc
            logger.warning("%s", message)
            return False
        if raise_errors:
            raise
        logger.warning(
            "Failed to sync a local replica; its snapshot may be stale until "
            "the next successful sync.",
            exc_info=True,
        )
        return False
    return True


def pull_engine_once(
    engine: Engine, *, raise_errors: bool = False, attempts: int = 3
) -> bool:
    """Pull remote changes once into a read replica without ever pushing.

    Used after a web_gift write on an isolated writer replica: the read
    replica must observe the pushed write without sending its own (stale)
    local state back to the remote.
    """
    if getattr(engine, "url", None) is not None and not _is_embedded_replica(engine):
        return False

    def _pull() -> None:
        with _suspend_on_connect_sync():
            with engine.connect() as conn:
                raw = conn.connection.dbapi_connection
                method = getattr(raw, "pull", None)
                if not callable(method):
                    raise RuntimeError(
                        "the Turso Sync connection does not expose pull(); "
                        "the replica snapshot cannot be synchronised"
                    )
                with _wal_io_lock:
                    method()

    try:
        retry_on_wal_contention(
            _pull, attempts=attempts, base_delay=0.25, logger=logger
        )
    except Exception as exc:
        if is_stale_replica_error(exc):
            message = append_replica_recovery_guidance(
                "local Turso Sync replica is stale: its WAL cannot be "
                f"checkpointed ({exc}).",
                exc,
                assume_replica=True,
            )
            if raise_errors:
                raise StaleReplicaError(message) from exc
            logger.warning("%s", message)
            return False
        if is_corrupt_replica_error(exc):
            message = append_replica_recovery_guidance(
                f"local Turso Sync replica appears corrupt ({exc}).",
                exc,
                assume_replica=True,
            )
            if raise_errors:
                raise CorruptReplicaError(message) from exc
            logger.warning("%s", message)
            return False
        if raise_errors:
            raise
        logger.warning(
            "Failed to pull a read replica; its snapshot may be stale until "
            "the next successful pull.",
            exc_info=True,
        )
        return False
    return True


def _sync_replica_for_version_check(engine: Engine) -> bool:
    """Sync a replica before the authoritative version is read.

    A replica's local snapshot can lag behind the primary, and the local
    version is what decides whether migrations run. Syncing once per engine
    here keeps the authoritative read from using a stale snapshot. Plain local
    files and non-replica engines have nothing to sync.

    ``TURSO_SYNC_ON_CONNECT=false`` (``--no-sync``) is the explicit
    local-first mode: no sync is performed and the authoritative value is not
    verified for that replica. Returns ``True`` only when an explicit sync was
    performed and succeeded; ``init_db`` treats ``False`` on a stale replica as
    a fail-closed error.
    """
    if not _is_embedded_replica(engine):
        return False
    if not _sync_on_connect_enabled():
        logger.debug(
            "TURSO_SYNC_ON_CONNECT=false: skipping replica sync before the "
            "authoritative schema version check."
        )
        return False
    synced = sync_engine_once(engine)
    if not synced:
        logger.warning(
            "Failed to sync a replica before the authoritative schema version "
            "check; the shared schema cannot be verified from this snapshot."
        )
    return synced


def _read_schema_version_via_engine(engine: Engine) -> int | None:
    """Read ``engine``'s stored schema version through a live connection.

    ``_read_schema_version`` reads a local file directly for the startup fast
    path; this helper always goes through the engine (a pooled connection for
    a local file, or a live/network connection for custom engines without a
    local file). It is used to re-read the authoritative value when the first
    read returned ``None``, and performs the shape check on the same
    connection whenever the version would trigger a migration (unknown, 0, or
    older than ``SCHEMA_VERSION``).

    Returns ``0`` when the table/row is absent and ``None`` when the value
    cannot be determined. A live read whose value stays unknown is a
    fail-closed error in :func:`init_db` for engines without a local file or
    for Turso Sync replicas, because migrating a shared schema without knowing
    its version could apply DDL to a newer schema. A plain local file falls
    back to its local snapshot.
    """
    source = _describe_engine(engine)

    def _read() -> int | None:
        with engine.connect() as live_conn:
            return _read_version_with_shape_check(
                lambda: live_conn.exec_driver_sql(_SCHEMA_VERSION_SELECT).scalar(),
                lambda: live_conn.exec_driver_sql(
                    "PRAGMA table_info(schema_meta)"
                ).all(),
                engine,
                source,
            )

    return _read_version_via(
        _read, source=source, shared=_engine_uses_shared_database(engine)
    )


def _write_schema_version(engine: Engine, version: int) -> bool:
    """Persist ``version`` monotonically to ``schema_meta``; return success.

    The row is written with a plain DML upsert; a Turso Sync replica pushes it
    to the Turso primary on commit and other machines pick it up on their next
    pull, while a remote-only engine writes directly to Turso.
    The upsert only raises the stored value (a NULL value counts as ``0``), so
    an older client cannot roll a newer schema version back. Returns ``True``
    when the value was stored and ``False`` on failure. The next start must
    migrate again when the write failed, so a failure is never treated as a
    successful version update.
    """

    def _write() -> None:
        with engine.begin() as conn:
            conn.exec_driver_sql(_SCHEMA_VERSION_UPSERT, (str(int(version)),))

    def _write_maybe_locked() -> None:
        # ローカルファイル（通常レプリカ・隔離ライターレプリカを含む）は
        # 共有 WAL を持つためプロセス内ロックで直列化する。
        if _local_db_file_path(engine) is not None:
            with _wal_io_lock:
                _write()
        else:
            _write()

    try:
        retry_on_wal_contention(_write_maybe_locked, logger=logger)
    except Exception:
        logger.warning(
            "Failed to persist schema version %d; the stored schema version is "
            "not updated, so the migrations run again on the next start.",
            version,
            exc_info=True,
        )
        return False
    return True


# Migration DDL retries. Shared WAL writers (residual auth-server, parallel
# processes) can make a single ``CREATE INDEX`` / ``DROP INDEX`` / ``ALTER
# TABLE`` fail with ``wal_insert_begin failed``; retry the whole step on the
# same engine with a short backoff before treating it as fatal.
_MIGRATION_DDL_ATTEMPTS = 3
_MIGRATION_DDL_BASE_DELAY = 0.2


def _run_migration_ddl(operation: Callable[[], Any]) -> Any:
    """Run one migration DDL step, retrying transient DB errors.

    ``operation`` is a zero-arg callable that opens its own transaction and is
    idempotent (inspection + ``IF EXISTS`` / ``IF NOT EXISTS``), so retrying
    the whole step after a partially executed failure is safe. Non-transient
    errors, and the last attempt, propagate to the caller unchanged.
    """
    for attempt in range(1, _MIGRATION_DDL_ATTEMPTS + 1):
        try:
            return operation()
        except Exception as exc:
            if attempt == _MIGRATION_DDL_ATTEMPTS or not is_transient_db_error(exc):
                raise
            logger.warning(
                "Retrying migration DDL after transient error (attempt %d/%d): %s",
                attempt,
                _MIGRATION_DDL_ATTEMPTS,
                exc,
            )
            time.sleep(_MIGRATION_DDL_BASE_DELAY * (2 ** (attempt - 1)))


def _apply_light_migrations(engine: Engine) -> None:
    """Add columns/indexes introduced after table creation (idempotent, best-effort).

    ``Base.metadata.create_all`` only creates missing tables, so columns added
    later (e.g. ``run_logs.hostname``, ``battle_records.viewer_role``) must be
    applied with ``ALTER TABLE``, and new indexes with ``CREATE INDEX IF NOT
    EXISTS``. A missing column would otherwise make every related INSERT fail,
    and a missing index would turn ``battle watch``'s periodic prune (and the
    per-chunk comparison delete) into full table scans.

    Index statements are derived from the model ``Index`` objects, and an
    existing index whose columns/unique/partial definition (including the
    partial-index predicate) differs from the model is dropped and recreated
    (a name-only check would silently keep the stale definition, e.g. a
    non-partial UNIQUE index that rejects ``sim`` rows). Indexes removed from
    the model (``_OBSOLETE_INDEXES``) are dropped as well. A ``UNIQUE`` index is
    only applied when the existing rows already satisfy it; otherwise
    duplicates are reported and the index is skipped so startup still succeeds.
    The definition match is checked first and an already-matching index is
    skipped before the (full-table) duplicate scan, which only runs when the
    index is absent or drifted.
    An index whose table or indexed columns are absent (reduced test schema,
    older DB) is skipped silently, as is one whose duplicate check cannot run.

    The inspection, ``DROP INDEX`` and ``CREATE INDEX`` all run inside an
    explicit driver-level transaction (:func:`_ensure_ddl_transaction`) so a
    failed recreate rolls back to the previous index instead of leaving the
    index missing. Each DDL step is retried up to
    :data:`_MIGRATION_DDL_ATTEMPTS` times on transient (WAL) errors. A failed
    ``UNIQUE`` index recreate raises: silently continuing would let duplicate
    observation rows in. A failed non-UNIQUE index is only a performance
    regression, so it stays a warning.
    """
    for table_name, columns in _ADDITIONAL_COLUMNS.items():
        try:
            with engine.connect() as conn:
                existing = {
                    row[1]
                    for row in conn.exec_driver_sql(
                        f"PRAGMA table_info({table_name})"
                    )
                }
        except Exception as exc:  # pragma: no cover - best-effort
            logger.warning(
                "Failed to inspect table %s for migrations: %s", table_name, exc
            )
            continue
        if not existing:
            # PRAGMA table_info returned nothing (table missing or inspection
            # failed); nothing to ALTER, so skip this table.
            continue
        for column, col_type in columns.items():
            if column in existing:
                continue
            # 存在確認と ALTER の間に競合窓がある（別プロセスが同時に ALTER する
            # 可能性）が、失敗時は warning で握りつぶされるだけなので冪等性は保たれる。
            def _add_column(
                table_name: str = table_name, column: str = column, col_type: str = col_type
            ) -> None:
                with engine.begin() as conn:
                    conn.exec_driver_sql(
                        f"ALTER TABLE {table_name} ADD COLUMN {column} {col_type}"
                    )

            try:
                _run_migration_ddl(_add_column)
                logger.info("Migrated %s: added column %s", table_name, column)
            except Exception as exc:  # pragma: no cover - best-effort
                logger.warning(
                    "Failed to add column %s to %s: %s", column, table_name, exc
                )

    index_statements = _model_index_statements(engine.dialect)
    for table_name, names in _OBSOLETE_INDEXES.items():
        for name in names:
            def _drop_obsolete(table_name: str = table_name, name: str = name) -> bool:
                with engine.begin() as conn:
                    _ensure_ddl_transaction(conn)
                    if _index_definition(conn, table_name, name) is None:
                        return False
                    conn.exec_driver_sql(f"DROP INDEX IF EXISTS {name}")
                return True

            try:
                if _run_migration_ddl(_drop_obsolete):
                    logger.info(
                        "Dropped obsolete index %s on %s", name, table_name
                    )
            except Exception as exc:  # pragma: no cover - best-effort
                logger.warning(
                    "Failed to drop obsolete index %s on %s: %s",
                    name,
                    table_name,
                    exc,
                )
    for statement, index in index_statements:
        def _apply_index(statement: str = statement, index: Index = index) -> None:
            with engine.begin() as conn:
                # DROP と CREATE を同じ明示トランザクションに入れ、CREATE が
                # 失敗したら古い定義へロールバックする（索引を失ったまま進めない）。
                _ensure_ddl_transaction(conn)
                if not _index_targets_exist(conn, index):
                    # 縮小スキーマ（テスト）や旧 DB では対象テーブル・列が
                    # 無いことがある。検証も作成もできないので黙って飛ばす。
                    logger.debug(
                        "Skipping index %s on %s: table or columns missing",
                        index.name,
                        cast(Table, index.table).name,
                    )
                    return
                # 定義一致の判定は PRAGMA の読み取りだけで済む。`init_db` は
                # 全 CLI 起動で走るため、既に一致している索引（大多数）では
                # 全行 GROUP BY の重複検査を回さない。
                matches = _index_matches_definition(conn, index)
                if matches is True:
                    # 一致 = UNIQUE 索引が既に存在し、行は当然それを満たして
                    # いる。重複検査は不要。
                    return
                duplicates: bool | None = None
                if index.unique:
                    # 定義不一致（drift）または索引不在のときだけ検査する。
                    duplicates = _index_has_duplicate_keys(conn, index)
                    if duplicates is None:
                        # 重複検査そのものが実行できない: 索引の正当性を
                        # 判断できないため、起動は止めずに適用だけ見送る。
                        logger.debug(
                            "Skipping UNIQUE index %s on %s: duplicate check "
                            "could not run",
                            index.name,
                            cast(Table, index.table).name,
                        )
                        return
                if matches is False:
                    # Same name, but different columns/unique/partial
                    # definition: drop the stale index and recreate it from
                    # the model.
                    if duplicates:
                        logger.warning(
                            "Keeping drifted index %s on %s: existing rows "
                            "contain duplicate keys, so the model's UNIQUE "
                            "definition cannot be enforced. Resolve the "
                            "duplicates and restart.",
                            index.name,
                            cast(Table, index.table).name,
                        )
                        return
                    logger.warning(
                        "Recreating index %s on %s: the existing definition "
                        "does not match the model.",
                        index.name,
                        cast(Table, index.table).name,
                    )
                    conn.exec_driver_sql(f"DROP INDEX IF EXISTS {index.name}")
                if duplicates:
                    logger.warning(
                        "Skipping UNIQUE index %s on %s: existing rows contain "
                        "duplicate keys; resolve them and restart to enforce it.",
                        index.name,
                        cast(Table, index.table).name,
                    )
                    return
                conn.exec_driver_sql(statement)

        try:
            _run_migration_ddl(_apply_index)
        except Exception as exc:
            if index.unique:
                # UNIQUE 索引が無いまま起動すると重複した観測行を受け入れて
                # しまうため、ここは握りつぶさず起動を失敗させる。
                raise RuntimeError(
                    f"Failed to enforce UNIQUE index {index.name} on "
                    f"{cast(Table, index.table).name}: {exc}"
                ) from exc
            logger.warning("Failed to apply index migration (%s): %s", statement, exc)


def _raise_if_newer(engine: Engine, version: int | None) -> None:
    """Stop when ``version`` is newer than this client's ``SCHEMA_VERSION``."""
    if version is not None and version > SCHEMA_VERSION:
        raise SchemaVersionError(
            f"Database schema version {version} in {_describe_engine(engine)} "
            f"is newer than this client's {SCHEMA_VERSION}.",
            hint=(
                "Upgrade HW-Genie to the latest version, or restore a "
                "database that matches this client."
            ),
        )


def _run_locked(operation: Callable[[], Any]) -> None:
    """Run ``operation`` while holding the shared WAL writer lock."""
    with _wal_io_lock:
        operation()


def _migrate_engine(engine: Engine) -> None:
    """Run ``create_all`` and light migrations for one engine with retries.

    ``create_all`` writes to the local WAL too, so the operation is serialised
    with the other WAL writers and retried on transient contention. The lock is
    taken per attempt, so backoff sleeps do not block other threads. A remote
    (host-bearing) engine has no local WAL and runs without the lock.
    """

    def _migrate() -> None:
        Base.metadata.create_all(engine)
        _apply_light_migrations(engine)

    operation = _migrate
    if _local_db_file_path(engine) is not None:
        operation = partial(_run_locked, _migrate)
    retry_on_wal_contention(operation, logger=logger)


def _shared_schema_unverified(
    reason: str, *, hint: str | None = None
) -> SchemaVersionError:
    """Build the fail-closed error for a replica whose shared schema is unknown.

    A stale local replica must not run migrations against the primary: the DDL
    could hit an ``already exists`` / ``duplicate column`` error. Stopping here
    keeps the local and shared schemas untouched until the user syncs. ``hint``
    overrides the default network-focused recovery advice per cause (e.g.
    ``--no-sync`` leaves nothing to check on the network).
    """
    return SchemaVersionError(
        f"Cannot verify the shared schema version: {reason}",
        hint=hint
        or (
            "The Turso Sync replica may be stale, so the shared schema cannot be "
            "confirmed. Check your network, run `hw-genie sync` (or "
            "`hw-genie sync --rebuild` if the replica is stale), then restart."
        ),
    )


def init_db(enforce_version: bool = True) -> None:
    # Ensure the schema exists on the read engine (a local snapshot or an
    # isolated replica) and on the isolated writer replica when
    # ``TURSO_WRITE_REMOTE=true`` (its commit pushes to the Turso primary and
    # the read replica pulls afterwards). In-memory databases always receive
    # the full schema; persisted engines are migrated according to the version
    # stored in ``schema_meta``.
    read_engine = get_engine()
    write_engine = get_write_engine()

    engines = [read_engine]
    if write_engine is not read_engine:
        engines.append(write_engine)

    # ``data/`` is absent in a fresh clone, and SQLite refuses to open a file
    # whose parent directory is missing. Create every local file's directory
    # before ANY read below (the version checks open the engines).
    for eng in engines:
        _ensure_local_db_directory(eng)

    # Pre-warm the session factories on the (single) main thread BEFORE any
    # thread-pool work, so the lazy getters don't race to build competing
    # singletons when ``hw-genie multi`` runs accounts in parallel.
    get_session_local()
    if write_engine is not read_engine:
        get_write_session_local()

    if not enforce_version:
        # ``hw-genie sync`` must stay reachable even when the version check
        # would fail closed (e.g. the database was written by a newer client).
        # It only refreshes the local replica; the next normal start re-checks
        # the schema and runs any required migration.
        logger.debug(
            "Schema version enforcement is disabled; preparing the database "
            "for an explicit sync only."
        )
        return

    # In-memory databases start empty and cannot carry a persisted version, so
    # they always get the full schema. Keep them out of the version-based
    # decision below.
    for eng in engines:
        if _is_memory_engine(eng):
            Base.metadata.create_all(eng)
            _write_schema_version(eng, SCHEMA_VERSION)

    non_memory_engines = [eng for eng in engines if not _is_memory_engine(eng)]
    if not non_memory_engines:
        return

    versions = {eng: _read_schema_version(eng) for eng in non_memory_engines}
    local_file_engines = [
        eng for eng in non_memory_engines if _local_db_file_path(eng) is not None
    ]

    # Fast path: every local file already carries the current version. A remote
    # engine that cannot be read (``None``) is treated as unknown rather than
    # stale, so an unreachable primary does not stop commands while the local
    # replica is current. Without any local file, an unknown remote value is
    # not a fast path: it must be resolved before migrating the remote.
    if local_file_engines:
        fast_path = all(
            versions[eng] == SCHEMA_VERSION for eng in local_file_engines
        ) and all(
            versions[eng] in (SCHEMA_VERSION, None)
            for eng in non_memory_engines
            if eng not in local_file_engines
        )
    else:
        fast_path = all(version == SCHEMA_VERSION for version in versions.values())
    if fast_path:
        for eng in non_memory_engines:
            if eng in local_file_engines or versions[eng] is not None:
                continue
            # The local snapshot is current, so keep running without a network
            # round-trip; the remote value may simply be unreachable.
            logger.warning(
                "Cannot verify the remote schema version for %s; trusting the "
                "local snapshot.",
                _describe_engine(eng),
            )
        logger.debug(
            "Schema version %d is current in every local snapshot; skipping "
            "migrations.",
            SCHEMA_VERSION,
        )
        return

    # A snapshot newer than this client was written by a newer client. Stop
    # before any migration; an unreadable (``None``) value is handled below.
    for eng, version in versions.items():
        _raise_if_newer(eng, version)

    # The authoritative value is the isolated writer replica's stored version
    # when the write engine is distinct (its commit pushes to the primary),
    # else the read engine's. Reuse the value read above: each engine is read
    # once on the normal path.
    # Only that engine is synced before the check; other replicas are refreshed
    # after the write below.
    version_engine = write_engine if write_engine is not read_engine else read_engine
    version_engine_has_local_file = _local_db_file_path(version_engine) is not None
    version_engine_is_replica = _is_embedded_replica(version_engine)
    if version_engine_has_local_file and version_engine_is_replica:
        pre_sync_ok = _sync_replica_for_version_check(version_engine)
        # An explicit sync may have advanced the snapshot; re-read so an engine
        # that is now current skips migrations.
        versions[version_engine] = _read_schema_version(version_engine)
        _raise_if_newer(version_engine, versions[version_engine])
        if not pre_sync_ok and versions[version_engine] != SCHEMA_VERSION:
            # Migrating a stale replica can hit the primary's existing DDL
            # (``already exists`` / ``duplicate column``), so stop instead.
            if not _sync_on_connect_enabled():
                raise _shared_schema_unverified(
                    "sync is disabled (--no-sync) and the Turso Sync replica at "
                    f"{_describe_engine(version_engine)} is not at schema "
                    f"version {SCHEMA_VERSION}.",
                    hint=(
                        "`--no-sync` skips the replica update. Run "
                        "`hw-genie sync` (or `hw-genie sync --rebuild` if the "
                        "replica is stale) to refresh it, then restart."
                    ),
                )
            raise _shared_schema_unverified(
                f"the Turso Sync replica at {_describe_engine(version_engine)} "
                "could not be synced before the schema version was checked."
            )

    authoritative = versions.get(version_engine)
    _raise_if_newer(version_engine, authoritative)

    if authoritative is None:
        # The read failed transiently or the primary is unreachable. Re-read
        # both the local snapshots and the authority once, then apply the same
        # decisions with the refreshed values.
        for eng in non_memory_engines:
            versions[eng] = _read_schema_version(eng)
            _raise_if_newer(eng, versions[eng])
        authoritative = _read_schema_version_via_engine(version_engine)
        if authoritative is None and version_engine_has_local_file:
            # The file re-read above may have recovered even when the live
            # connection read did not.
            authoritative = versions.get(version_engine)
        _raise_if_newer(version_engine, authoritative)
        if authoritative is None and not version_engine_has_local_file:
            # A remote primary must never be migrated without knowing its
            # version; doing so could apply DDL to a newer schema. This holds
            # whether or not a local replica is configured.
            raise SchemaVersionError(
                "Cannot read the authoritative schema version from "
                f"{_describe_engine(version_engine)}; refusing to migrate the "
                "remote database without knowing its version.",
                hint=(
                    "Check the connection to the database, then retry. If the "
                    "database is reachable, repair schema_meta "
                    "(see docs/db/schema.md#スキーマバージョン)."
                ),
            )

    # Use the resolved authority for the migration decision below: the re-read
    # may have succeeded even when the first read returned ``None``.
    versions[version_engine] = authoritative

    # A distinct write engine (the isolated writer replica in configured Turso
    # setups) is migrated alone; the read replica picks the schema up from the
    # post-write sync or must already be current. A stale replica is never migrated
    # locally: without sync there is no way to know the shared schema, so the
    # command fails closed instead.
    isolated_write_engine = (
        write_engine is not read_engine
        and version_engine is write_engine
        and (
            _local_db_file_path(write_engine) is None
            or _is_embedded_replica(write_engine)
        )
    )
    if isolated_write_engine:
        migrate_engines = (
            [version_engine]
            if versions.get(version_engine) != SCHEMA_VERSION
            else []
        )
        stale_replicas = [
            eng
            for eng in non_memory_engines
            if eng is not version_engine
            and _is_embedded_replica(eng)
            and versions.get(eng) != SCHEMA_VERSION
        ]
        if stale_replicas and not _sync_on_connect_enabled():
            raise _shared_schema_unverified(
                "sync is disabled (--no-sync) and the Turso Sync replica at "
                f"{_describe_engine(stale_replicas[0])} is not at schema "
                f"version {SCHEMA_VERSION}.",
                hint=(
                    "`--no-sync` skips the replica update. Run `hw-genie sync` "
                    "(or `hw-genie sync --rebuild` if the replica is stale) "
                    "to refresh it, then restart."
                ),
            )
    else:
        migrate_engines = [
            eng for eng in non_memory_engines if versions.get(eng) != SCHEMA_VERSION
        ]

    # Two engines can point at the same local file (e.g. read and write engines
    # built from one URL). Migrating it twice would run the same DDL twice, so
    # keep only the first engine per local path.
    deduped_engines: list[Engine] = []
    seen_local_paths: set[str] = set()
    for eng in migrate_engines:
        path = _local_db_file_path(eng)
        if path is not None:
            if path in seen_local_paths:
                logger.debug("Skipping duplicate migration target %s.", path)
                continue
            seen_local_paths.add(path)
        deduped_engines.append(eng)
    migrate_engines = deduped_engines

    # Migrate only the selected engines. The same-version DDL is idempotent;
    # an engine whose version already matches (including one refreshed by the
    # pre-read sync) skips it. The re-read here is the TOCTOU guard: another
    # device may have upgraded the stored version since the read above.
    for eng in migrate_engines:
        current = _read_schema_version(eng)
        if current is None and (
            _local_db_file_path(eng) is None or _is_embedded_replica(eng)
        ):
            # A remote engine must never receive DDL while its version is
            # unknown. Re-read once through the live connection, then fail
            # closed rather than guessing.
            current = _read_schema_version_via_engine(eng)
            if current is not None:
                versions[eng] = current
            else:
                raise SchemaVersionError(
                    "Cannot read the schema version of the database at "
                    f"{_describe_engine(eng)} (Turso Sync replica or remote "
                    "database); refusing to apply migrations without knowing "
                    "its version.",
                    hint=(
                        "Check the network connection and the database "
                        "availability, then retry. If the shared database is "
                        "reachable, repair schema_meta (see "
                        "docs/db/schema.md#スキーマバージョン)."
                    ),
                )
        if current == SCHEMA_VERSION:
            logger.debug(
                "Schema version %d is current in this local snapshot; "
                "skipping migrations for it.",
                SCHEMA_VERSION,
            )
            continue
        # ``current > SCHEMA_VERSION`` means another device upgraded first;
        # running the older DDL would corrupt the newer schema. Stop instead
        # of migrating; ``None``/older values are safe to migrate.
        _raise_if_newer(eng, current)

        _migrate_engine(eng)

    # 成功後にのみバージョンを書く（途中失敗なら次回また実行される）。
    # 権威値が既に SCHEMA_VERSION なら UPSERT は no-op なので呼ばない。
    # 別 write engine（隔離ライターレプリカ）がある場合はそちらに書き、
    # commit 時 push 後に読み取りレプリカが pull で追随する。同一なら read
    # engine に書く。
    version_written = True
    if authoritative is None or authoritative < SCHEMA_VERSION:
        version_written = _write_schema_version(version_engine, SCHEMA_VERSION)
    if not version_written:
        # The authoritative value is still stale/unknown, so the next start
        # must migrate again.
        logger.warning(
            "Failed to persist the authoritative schema version; the next "
            "start runs the migrations again."
        )

    # The version now lives on the authoritative engine (an isolated writer
    # replica when TURSO_WRITE_REMOTE=true; its commit pushes to the primary).
    # Pull it into every other local replica once so the next start takes the
    # fast path instead of reading the authority and running the idempotent
    # migrations again. An isolated writer config must confirm the read replica
    # actually caught up: a stale read replica is a fail-closed error so the
    # next command cannot run against it.
    if not _sync_on_connect_enabled():
        return
    for eng in non_memory_engines:
        if eng is version_engine or not _is_embedded_replica(eng):
            continue
        if not sync_engine_once(eng):
            if isolated_write_engine:
                raise _shared_schema_unverified(
                    f"the Turso Sync replica at {_describe_engine(eng)} could "
                    "not be synced after the schema version was written."
                )
            logger.warning(
                "Failed to sync a local replica during init_db; the next start "
                "re-checks the authoritative version (slower, still correct)."
            )
            continue
        synced_version = _read_schema_version(eng)
        _raise_if_newer(eng, synced_version)
        if synced_version is None:
            reason = (
                "the schema version of the Turso Sync replica at "
                f"{_describe_engine(eng)} cannot be read after syncing."
            )
            if isolated_write_engine:
                raise _shared_schema_unverified(reason)
            logger.warning(
                "Cannot read the schema version of the local replica %s after "
                "syncing; the next start re-checks the authoritative version "
                "(slower, still correct).",
                _describe_engine(eng),
            )
            continue
        if synced_version != SCHEMA_VERSION:
            if isolated_write_engine:
                raise _shared_schema_unverified(
                    f"the Turso Sync replica at {_describe_engine(eng)} still "
                    f"reports schema version {synced_version} after syncing."
                )
            logger.warning(
                "Local replica still reports schema version %s after syncing "
                "version %d; the next start re-checks the authoritative version "
                "(slower, still correct).",
                synced_version,
                SCHEMA_VERSION,
            )


# At most one replica sync per window per process. Without this, parallel
# workers calling ``sync_replica`` before every status read serialize on a
# network round-trip (and hammer Turso) even when the local snapshot is fresh.
_REPLICA_SYNC_INTERVAL = 30.0
_last_replica_sync = 0.0


def sync_replica() -> None:
    """Force the Turso Sync replica to re-pull before the next read.

    Standard replicas pull when a new DBAPI connection is created; long-lived
    processes (multi-account workers, live ToE sweeps) reuse pooled connections
    and therefore keep reading the snapshot from process start, so disposing
    the pool forces the next checkout to open a fresh connection and pull.
    Pull-on-checkout engines (``TURSO_READ_REMOTE=true`` / remote
    ``DATABASE_URL``) already pull on every checkout, so disposing is harmless
    but unnecessary for them.

    Rate-limited to at most one dispose/sync per
    :data:`_REPLICA_SYNC_INTERVAL` seconds (30s) per process, so parallel
    workers do not serialize on every call.
    """
    global _last_replica_sync
    if _engine is None:
        return
    now = time.monotonic()
    if now - _last_replica_sync < _REPLICA_SYNC_INTERVAL:
        return
    try:
        with _init_lock:
            if _engine is None:
                return
            _last_replica_sync = now
            _engine.dispose()
    except Exception:  # pragma: no cover - best-effort
        logger.warning("Turso replica sync_replica() dispose failed", exc_info=True)
