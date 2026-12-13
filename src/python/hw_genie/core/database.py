import logging
import os
import random
import re
import signal
import sqlite3
import threading
import time
import weakref
from contextlib import contextmanager
from datetime import datetime
from functools import partial
from pathlib import Path
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from typing import Any, NotRequired, TypedDict, TypeVar, cast
import urllib.parse
from sqlalchemy import create_engine
from sqlalchemy import util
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
from sqlalchemy_libsql.libsql import SQLiteDialect_libsql

class Base(DeclarativeBase):
    pass

# `TURSO_SYNC_URL` 設定時に Turso と同期される key-value メタデータ。
# `key='version'` 行にスキーマバージョンを保存する。
schema_meta = Table(
    "schema_meta",
    Base.metadata,
    Column("key", String, primary_key=True, nullable=False),
    Column("value", String, nullable=False),
)

# Substrings that identify SQLite WAL single-writer contention. When multiple
# SEPARATE processes share the same libSQL Embedded Replica file (e.g. a
# long-running auth-server plus a CLI command), they race to write the single
# local WAL. libSQL fails fast with these errors instead of waiting, so the
# call sites retry with exponential backoff.
_WAL_CONTENTION_MARKERS = (
    "wal_insert_begin failed",
    "database is locked",
)

# Substrings that identify a dead/closed Turso Hrana stream (the libsql client
# emits several variants: HTTP 404 "stream not found", server-initiated stream
# close, closed/broken HTTP connection). All are resolved by opening a fresh
# connection, so they are retried like WAL contention. Matches are
# case-insensitive on the lowercased message; keep markers lowercase.
_HRANA_STREAM_MARKERS = (
    # Hrana v1/v2 HTTP API: stream unknown to the server (long-idle death)
    "stream not found",
    "client stream has been closed by the server",
    "unexpected empty response from server",
    "unexpected multiple responses from server",
    "stream closed",
    "streamclosed",  # HranaError::StreamClosed variant (e.g. "StreamClosed")
    "baton not found",
    "connection closed because of a broken pipe",
    # HTTP/2 connection death that takes the Hrana stream down with it
    # (extracted from the libsql client's own message strings)
    "connection was not ready",
    "connection keep-alive timed out",
    "connection closed",
    "no result has been returned",
    "connection error protocol_error",
    "stream error protocol_error",
)


def is_hrana_stream_error(exc: BaseException) -> bool:
    """True when ``exc`` indicates a dead/closed Turso Hrana stream.

    A stream that died while idle cannot be revived in place: the pooled
    connection must be discarded so the next checkout opens a fresh stream.
    """
    msg = str(exc).lower()
    return any(marker in msg for marker in _HRANA_STREAM_MARKERS)


# Substrings that identify transient DNS resolution failures (e.g. Docker
# bridge DNS on WSL right after container start: the first lookup can fail
# while later ones succeed). Worth retrying like any transient network
# error; persistent misconfiguration still surfaces after attempts are
# exhausted. Keep markers lowercase; matches are case-insensitive.
# NOTE: no generic "dns error" marker — it over-matches unrelated messages
# (e.g. Hrana "dns error" wrappers are already covered by the specific
# lookup/resolution strings below).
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
    ``database is locked``), Turso Hrana stream death (``stream not
    found`` / server-initiated closes), and transient DNS resolution
    failures. All are resolved by retrying with a fresh connection.
    """
    return is_wal_contention(exc) or is_hrana_stream_error(exc) or is_dns_error(exc)


def is_wal_contention(exc: BaseException) -> bool:
    """True when ``exc`` indicates SQLite WAL single-writer contention."""
    msg = str(exc).lower()
    return any(marker in msg for marker in _WAL_CONTENTION_MARKERS)


@contextmanager
def defer_sigint() -> Iterator[None]:
    """Defer SIGINT delivery across blocking native (Rust) DB calls.

    CPython runs signal handlers on the main thread only, so a SIGINT that
    arrives while the main thread is inside the libsql/Turso Rust extension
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


def retry_on_wal_contention(
    fn: Callable[[], T],
    *,
    attempts: int = 5,
    base_delay: float = 0.2,
    logger: logging.Logger | None = None,
) -> T:
    """Call ``fn`` (no args), retrying transient DB errors with backoff.

    NOTE: the name is historical — this helper no longer retries only WAL
    contention. It retries any transient DB error: WAL single-writer
    contention (``wal_insert_begin failed`` / ``database is locked``),
    Turso Hrana stream death (``stream not found`` / server-initiated
    closes), and transient DNS resolution failures (``temporary failure in
    name resolution`` / ``name or service not known`` / ...). Backoff is ``base_delay * 2 ** (attempt - 1)`` with random
    jitter (0.5x-1.5x) so multiple processes sharing the replica do not
    retry in lockstep and re-collide. Non-transient exceptions propagate
    immediately; the last exception is re-raised when all attempts are
    exhausted. Returns ``fn()``'s value on success.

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
            if not is_transient_db_error(exc) or attempt == attempts:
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
# any transient DB error, not just WAL contention).
retry_on_transient_db_error = retry_on_wal_contention

# Reentrant lock serialising every operation that WRITES frames into the
# shared local replica WAL: the on-connect ``sync()`` (see
# ``TursoReplicaDialect.on_connect``) and the ``update_config`` write
# transaction. Without it, threads inside ONE process (``auth --list --fresh``
# refreshes accounts in parallel, ``hw-genie multi`` runs accounts in a thread
# pool) race each other for the single WAL writer and raise
# ``wal_insert_begin failed``. RLock so the write path may re-enter it while
# opening its own connection (whose on-connect sync() also needs the lock).
_wal_io_lock = threading.RLock()

# ``create_connect_args`` records here whether the engine URL opens the local
# file as a Turso embedded replica (i.e. carries a ``sync_url``). ``on_connect``
# consults it to decide whether to force an explicit ``sync()``. A plain
# instance attribute (NOT threading.local) is used: SQLAlchemy may build the
# connect args once (e.g. on the main thread at engine creation) and reuse them
# for every connection, so a per-thread flag would be unset in worker threads
# and their connections would never sync explicitly -- libSQL then performs an
# implicit lazy sync at the first statement, outside our process-wide WAL lock,
# racing other threads' writes and raising ``wal_insert_begin failed``.


class TursoReplicaDialect(SQLiteDialect_libsql):
    """libSQL dialect with Embedded Replica (Syncs) support for local files.

    ``sqlalchemy-libsql`` 0.2.0's stock dialect drops ``sync_url`` /
    ``auth_token`` / ``sync_interval`` when the URL points at a local file
    (it only forwards them in remote/ws mode), so the replica never syncs and
    opens in plain "File mode". This subclass re-reads those parameters from the
    URL query string and passes them straight to ``libsql_experimental.connect``,
    which *does* support embedded replicas.
    """

    # Enable SQLAlchemy's SQL compilation cache for this dialect (libSQL is
    # safe to cache statements). Silences the "will not make use of SQL
    # compilation caching" SAWarning emitted on every connection.
    supports_statement_cache = True

    @classmethod
    def import_dbapi(cls) -> Any:
        import libsql_experimental as libsql

        return libsql

    def on_connect(self) -> Callable[[Any], None]:
        """Force a blocking ``sync()`` on every replica connection.

        libSQL's background sync (``sync_interval``) only runs while the
        process is alive, so a short-lived CLI command (e.g. ``auth --list``)
        may query its local replica *before* any background pull completes,
        returning stale data even though the remote was updated from another
        client. Forcing an explicit ``sync()`` on connect guarantees the
        replica is up to date before any statement runs.

        This can be disabled by setting ``TURSO_SYNC_ON_CONNECT=false`` (the
        always-on container auth-server relies on ``sync_interval`` instead).
        """
        super_on_connect = super().on_connect()
        libsql = self.import_dbapi()

        def connect(conn: Any) -> None:
            if super_on_connect is not None:
                super_on_connect(conn)
            # Only sync a real Turso replica connection that was opened with a
            # sync_url (tracked via the per-thread flag set in
            # create_connect_args). Remote (ws) connections and plain local
            # sqlite connections are skipped.
            if isinstance(conn, libsql.Connection) and getattr(self, "_replica_mode", False):
                if os.environ.get("TURSO_SYNC_ON_CONNECT", "true").lower() != "false":
                    try:
                        # sync() writes frames into the shared local WAL, so
                        # concurrent syncs/writes (even within this process,
                        # e.g. the parallel --fresh refreshes) can transiently
                        # fail with ``wal_insert_begin failed``. Serialise each
                        # attempt with the shared lock, then retry the remaining
                        # cross-process races a few times. The lock is taken per
                        # attempt so backoff sleeps don't block other threads.
                        def _sync(conn: Any = conn) -> None:
                            with _wal_io_lock:
                                conn.sync()

                        retry_on_wal_contention(
                            _sync, attempts=3, base_delay=0.25, logger=logger
                        )
                    except (libsql.Error, ValueError):  # pragma: no cover - best-effort
                        logger.warning(
                            "Turso replica sync() failed on connect; "
                            "continuing with locally cached data.",
                            exc_info=True,
                        )

        return connect

    def connect(self, *cargs: Any, **cparams: Any) -> Any:
        """Open a DBAPI connection (the pool's default creator).

        Opening a replica file performs an internal blocking sync that writes
        WAL frames. Serialise the open with the other WAL-writing operations
        (on-connect ``sync()``, ``update_config``) so that connections opened
        from parallel threads cannot race them (``wal_insert_begin failed``).
        """
        if getattr(self, "_replica_mode", False):

            def _open(cargs: Any = cargs, cparams: Any = cparams) -> Any:
                with _wal_io_lock:
                    return super(TursoReplicaDialect, self).connect(*cargs, **cparams)

            # 他プロセス (常駐 auth-server / hwda 等) が WAL ライターロックを
            # 保持していると接続オープン自体が wal_insert_begin failed を
            # 送出するため、リトライする (プロセス内競合はロックで直列化済み)。
            return retry_on_wal_contention(
                _open,
                attempts=3,
                base_delay=0.25,
                logger=logger,
            )
        return super().connect(*cargs, **cparams)

    def create_connect_args(self, url: URL) -> tuple[list[Any], dict[str, Any]]:
        pysqlite_args = (
            ("uri", bool),
            ("timeout", float),
            ("isolation_level", str),
            ("detect_types", int),
            ("check_same_thread", bool),
            ("cached_statements", int),
            ("secure", bool),
        )
        opts = dict(url.query)
        connect_args: dict[str, Any] = {}
        for key, type_ in pysqlite_args:
            util.coerce_kw_type(opts, key, type_, dest=connect_args)

        # Reset replica flag; it is only set below when a sync_url is attached.
        self._replica_mode = False

        if url.host:
            # Remote (ws/wss) mode: keep stock behaviour.
            connect_args["uri"] = True
            filtered = {
                k: v for k, v in opts.items() if k not in dict(pysqlite_args)
            }
            query_str = urllib.parse.urlencode(sorted(filtered.items()))
            secure = connect_args.pop("secure", False)
            scheme = "https" if secure else "http"
            netloc = url.host
            if url.port:
                netloc += f":{url.port}"
            connect_url = urllib.parse.urlunsplit(
                (scheme, netloc, url.database or "", query_str, "")
            )
            return ([connect_url], connect_args)

        # Local file: open as an embedded replica and forward sync params.
        database = url.database or ":memory:"
        if database != ":memory:":
            database = os.path.abspath(database)
        connect_url = database

        sync_url = opts.get("sync_url")
        if sync_url:
            connect_args["sync_url"] = sync_url
            self._replica_mode = True
            auth_token = opts.get("auth_token")
            if auth_token:
                connect_args["auth_token"] = auth_token
            sync_interval = opts.get("sync_interval")
            if sync_interval:
                try:
                    connect_args["sync_interval"] = float(cast(Any, sync_interval))
                except (ValueError, TypeError):
                    logger.warning(
                        "Invalid sync_interval=%r ignored; using libSQL default.",
                        sync_interval,
                    )

        connect_args.setdefault("check_same_thread", False)
        return ([connect_url], connect_args)


# Override the stock ``sqlite.libsql`` dialect so that ANY ``sqlite+libsql://``
# URL (including the one built by build_database_config) gains replica support.
registry.register("sqlite.libsql", __name__, "TursoReplicaDialect")


# Matches an auth_token (or authToken) query parameter anywhere in a logged
# string (e.g. a SQLAlchemy connection URL) so it can be masked. Tokens are
# long base64url/JWT-like strings with no whitespace or '&'.
_TOKEN_RE = re.compile(r"(auth_token=|authToken=)\S+", re.IGNORECASE)


def mask_sensitive(value: str) -> str:
    """Mask auth_token / authToken values in a string (e.g. a DB URL)."""
    if not value:
        return value
    return _TOKEN_RE.sub(r"\1***", value)


class TokenMaskingFilter(logging.Filter):
    """Redacts auth_token / authToken query params from any log record.

    The Turso auth token is embedded in the SQLAlchemy connection URL (query
    string). SQLAlchemy may log the URL on connect errors / debug, so this
    filter masks the token before it reaches the handler output.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        if "auth" in msg.lower() and _TOKEN_RE.search(msg):
            record.msg = mask_sensitive(str(record.msg))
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


# プロジェクトルートの絶対パスを基点に DB パスを確定させる。
# 開発環境では src/python/hw_genie/core/database.py、コンテナでは
# /app/hw_genie/core/database.py のようにネスト深さが異なるため、固定の
# ".." 数ではなく「hw_genie パッケージを直接含むディレクトリ」を探索する。
def _find_pkg_root(start: str) -> str:
    current = os.path.dirname(os.path.abspath(start))
    # プロジェクトルートを特定する。
    # 1) .git がある階層（開発環境のリポジトリルート）を優先。
    # 2) .git が無い環境（コンテナ等）は、hw_genie パッケージを直接含む階層
    #    (/app 等) をルートとする。
    # 開発環境(src/python/hw_genie/...)でもコンテナ(/app/hw_genie/...)でも
    # data/ や .env の位置が正しく解決される。
    while True:
        # git worktree では .git がディレクトリではなく「gitdir: ...」への
        # ポインタを持つファイルになるため、ディレクトリ/ファイル両方を
        # 検出できる exists で判定する。
        if os.path.exists(os.path.join(current, ".git")):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            # ルートまで到達しても .git が無い場合は、hw_genie パッケージの
            # 親ディレクトリ（/app など）を返す。
            # start = .../hw_genie/core/database.py -> 3階層上がパッケージの親。
            pkg_parent = os.path.dirname(
                os.path.dirname(os.path.dirname(os.path.abspath(start)))
            )
            return pkg_parent
        current = parent


PKG_ROOT = _find_pkg_root(__file__)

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

    Turso Syncs-specific keys are optional and only present when
    ``TURSO_SYNC_URL`` is configured.
    """

    sync_url: NotRequired[str]
    auth_token: NotRequired[str]
    sync_interval: NotRequired[float]
    check_same_thread: bool
    timeout: NotRequired[int]


def build_database_config(env: Mapping[str, str] | None = None) -> tuple[str, DatabaseConfig]:
    """
    Build the database connection URL and SQLAlchemy connect_args.

    Reads the relevant environment variables (or ``os.environ`` when ``env`` is
    omitted, loading ``.env`` on first use) and resolves the final ``db_url`` /
    ``connect_args`` pair. Passing an explicit ``env`` mapping keeps the call
    side-effect free and safe to use from tests instead of ``os.environ``.

    Turso Embedded Replicas (Syncs) are enabled by setting ``TURSO_SYNC_URL``.
    In that mode the local SQLite file (from ``DATABASE_URL``) becomes a replica
    that is synchronised with the remote database.

    Returns:
        tuple: ``(db_url, connect_args)``.
    """
    if env is None:
        ensure_env_loaded()
        env = os.environ

    # 環境変数 DATABASE_URL で接続先を切り替え可能に
    db_url = env.get("DATABASE_URL", DEFAULT_DB_URL)

    # 接続時の引数
    connect_args: dict[str, Any] = {}

    turso_sync_url = env.get("TURSO_SYNC_URL")
    turso_auth_token = env.get("TURSO_AUTH_TOKEN")
    turso_sync_interval = env.get("TURSO_SYNC_INTERVAL")

    # A remote libSQL URL (e.g. sqlite+libsql://host/db) cannot be turned into a
    # local embedded replica, so TURSO_SYNC_URL is ignored in that case and the
    # remote connection is used as-is.
    # A relative local URL like ``sqlite://foo.db`` parses with hostname="foo.db"
    # but an empty path; a real remote libSQL URL always carries a non-empty db
    # path, so require both hostname AND path to avoid misclassifying relatives.
    _parsed = urllib.parse.urlparse(db_url)
    is_remote_libsql = bool(
        turso_sync_url
        and ("libsql" in db_url)
        and _parsed.hostname
        and _parsed.path
    )
    del _parsed

    if env.get("TURSO_READ_REMOTE", "false").lower() == "true":
        if not turso_sync_url:
            # 設定漏れ: read remote を希望しているのに sync URL が無い。
            # サイレントにローカル replica へフォールバックせず警告する。
            logger.warning(
                "TURSO_READ_REMOTE=true but TURSO_SYNC_URL is not set; "
                "falling back to local file mode."
            )
        else:
            # Read directly from the remote Turso primary instead of a local
            # embedded replica. This avoids wal_insert_begin failed contention
            # that occurs when multiple parallel hw-genie processes each open the
            # SAME local replica file and race to write its WAL during sync().
            # Reads stay fresh because they hit the primary directly. Pair with
            # TURSO_WRITE_REMOTE=true for a fully remote (no local file) setup.
            #
            # NOTE: built inline (not via build_write_database_config) so that
            # TURSO_READ_REMOTE=true without TURSO_WRITE_REMOTE does not recurse
            # infinitely (build_write_database_config's fallback re-enters this
            # function). In that case writes also go remote because the write
            # engine reuses the (remote) read engine.
            return _build_remote_libsql_url(env)

    if turso_sync_url and not is_remote_libsql:
        # Determine the local database file path to act as the replica.
        # Use pathlib for OS-agnostic, robust path normalisation.
        if db_url.startswith(("sqlite+libsql:///", "sqlite:///")):
            parsed = urllib.parse.urlparse(db_url)
            # urlparse keeps the URL's leading "/" (the authority delimiter of
            # the sqlite:/// scheme) in the path. A leading "./" marks a path
            # *relative to the project root* (PKG_ROOT): this lets the same
            # .env work both inside the Docker container (PKG_ROOT=/app ->
            # /app/data) and on a host machine (PKG_ROOT=<repo root> ->
            # <repo>/data). Any other (absolute) path is used verbatim; an
            # explicit absolute path may also use the 4-slash form
            # (sqlite+libsql:////abs/path).
            path_str = parsed.path or "."
            if path_str.startswith("/."):
                local_path = Path(PKG_ROOT) / path_str[2:].lstrip("/")
            else:
                local_path = Path(path_str)
        elif "libsql" in db_url or "sqlite" in db_url:
            # Triple-slash でないローカル/相対指定 (例: sqlite+libsql://my.db,
            # sqlite://my.db) の場合はユーザー指定のパスを尊重し、DEFAULT で
            # 上書きしてデータ場所が意図せず変わるのを防ぐ。
            parsed = urllib.parse.urlparse(db_url)
            local_path = Path(parsed.path or DEFAULT_DB_PATH)
        else:
            local_path = Path(DEFAULT_DB_PATH)

        # Normalise to an absolute path. Use absolute() (not resolve()) so that
        # symlink-based paths like /tmp stay as the user specified, while still
        # resolving relative-to-cwd paths. Handles Windows drive paths too.
        local_path = local_path.absolute()

        # Build a libSQL Embedded Replica URL pointing at the LOCAL file.
        # The TursoReplicaDialect (registered for ``sqlite.libsql``) reads the
        # sync_url/auth_token/sync_interval query parameters and forwards them to
        # libsql_experimental.connect so the local file is opened as a synced
        # replica rather than a plain "File mode" database.
        # Normalise to exactly one leading slash so absolute paths render as
        # "sqlite+libsql:////abs/path" (4 slashes) and relative paths as
        # "sqlite+libsql:///rel/path" (3 slashes).
        local_uri = "/" + local_path.as_posix().lstrip("/")
        query = {"sync_url": turso_sync_url}
        if turso_auth_token:
            query["auth_token"] = turso_auth_token
        if turso_sync_interval:
            try:
                query["sync_interval"] = str(float(turso_sync_interval))
            except (ValueError, TypeError):
                logger.warning(
                    "Invalid TURSO_SYNC_INTERVAL=%r ignored; falling back to the "
                    "default sync interval.",
                    turso_sync_interval,
                )
        db_url = (
            f"sqlite+libsql:///{local_uri}?"
            f"{urllib.parse.urlencode(query)}"
        )
        connect_args["check_same_thread"] = False

    elif "libsql" in db_url:
        # URLに認証トークンが含まれている場合、sqlalchemy-libsql のバグ/制限を回避するため、
        # クエリ文字列からトークンを抽出して connect_args["auth_token"] に設定する
        parsed = urllib.parse.urlparse(db_url)
        query_params = urllib.parse.parse_qs(parsed.query)

        token = None
        if "auth_token" in query_params:
            token = query_params["auth_token"][0]
        elif "authToken" in query_params:
            token = query_params["authToken"][0]

        if token:
            connect_args["auth_token"] = token

            # クエリパラメータからトークンを除去し、重複エラーを防ぐ
            new_query_params = {k: v for k, v in query_params.items() if k not in ("auth_token", "authToken")}
            # secure=true がない場合は付加して強制的に SSL 接続にする（308 リダイレクト回避）
            if "secure" not in new_query_params:
                new_query_params["secure"] = ["true"]

            new_query = urllib.parse.urlencode(new_query_params, doseq=True)
            # 末尾スラッシュ付きのパスにしてパースエラーを防ぐ
            path = parsed.path if parsed.path else "/"
            db_url = urllib.parse.urlunparse(parsed._replace(path=path, query=new_query))

    elif "sqlite" in db_url:
        # ローカル SQLite の場合は書き込みロックを防止する設定を付与
        connect_args["check_same_thread"] = False
        connect_args["timeout"] = 30  # 30秒まで待機（並列アクセス対策）

    # libsql ブランチで check_same_thread が未設定の場合の安全なデフォルトを保証。
    # TypedDict の必須キー check_same_thread を常に満たすため。
    connect_args.setdefault("check_same_thread", False)


    return db_url, cast(DatabaseConfig, connect_args)


def _build_remote_libsql_url(
    env: Mapping[str, str],
) -> tuple[str, DatabaseConfig]:
    """Build a direct remote libSQL connection URL from ``TURSO_SYNC_URL``.

    ``TURSO_SYNC_URL`` may be expressed either as:
      - libsql://host            (canonical form, per AGENTS.md)
      - https://host(?secure=...)  (already https; the ?secure=true query is
        just stripped and re-appended as a dialect hint)
    In every case we end up with an https remote connection so the dialect uses
    TLS instead of defaulting to http://, which triggers a 308 Permanent
    Redirect from Turso. The full netloc (user:pass@host:port) is preserved so
    that token-in-URL forms (e.g. libsql://<token>@host) are not dropped.
    """
    turso_sync_url = env.get("TURSO_SYNC_URL")
    turso_auth_token = env.get("TURSO_AUTH_TOKEN")
    if not turso_sync_url:
        raise ValueError("TURSO_SYNC_URL is required")
    parsed = urllib.parse.urlparse(turso_sync_url)
    netloc = parsed.netloc or turso_sync_url
    # urlparse on a non-standard scheme (libsql://) may leave the scheme in
    # netloc; strip a stray "libsql://" prefix so only host[:port] (and any
    # userinfo) remains. userinfo (token@host) is preserved as-is.
    if netloc.startswith("libsql://"):
        netloc = netloc[len("libsql://"):]
    remote_url = f"sqlite+libsql://{netloc}/?secure=true"
    connect_args: DatabaseConfig = {"check_same_thread": False}
    if turso_auth_token:
        connect_args["auth_token"] = turso_auth_token
    return remote_url, connect_args


def build_write_database_config(env: Mapping[str, str] | None = None) -> tuple[str, DatabaseConfig]:
    """Build the DB config used for WRITE operations.

    When ``TURSO_WRITE_REMOTE=true`` (and ``TURSO_SYNC_URL`` is configured),
    writes go **directly to the remote Turso primary** instead of through the
    local embedded replica. This avoids replica-vs-replica write conflicts when
    the same database is written from multiple machines (e.g. Windows writes,
    Mac reads): every writer talks straight to the single primary, and readers
    pull the latest via their replica's ``sync()``.

    With the flag off (default), writes use the same replica config as reads
    (backwards compatible).
    """
    if env is None:
        ensure_env_loaded()
        env = os.environ

    if (
        env.get("TURSO_WRITE_REMOTE", "false").lower() == "true"
        and env.get("TURSO_SYNC_URL")
    ):
        return _build_remote_libsql_url(env)

    # Fall back to the standard (replica) config for writes.
    return build_database_config(env)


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


def get_engine() -> Engine:
    """Return the SQLAlchemy engine, creating it on first access (lazy init)."""
    global _engine
    if _engine is None:
        with _init_lock:
            if _engine is None:
                db_url, connect_args = build_database_config()
                # pool_pre_ping: チェックアウト前に疎通確認し、死んだコネクション
                # （例: Turso 側でアイドル切断された Hrana ストリーム）を自動破棄して
                # 新規接続に切り替える。これがないと remote モードで
                # "stream not found" (ValueError) が再発する。
                _engine = create_engine(
                    db_url, connect_args=connect_args, pool_pre_ping=True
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
                if env.get("TURSO_WRITE_REMOTE", "false").lower() != "true":
                    # No remote writes configured: reuse the (replica) read engine.
                    _write_engine = get_engine()
                else:
                    db_url, connect_args = build_write_database_config()
                    # get_engine と同じ理由で pool_pre_ping=True（リモート Hrana
                    # ストリームのアイドル切断対策）
                    _write_engine = create_engine(
                        db_url, connect_args=connect_args, pool_pre_ping=True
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


# ``schema_meta`` に保存するスキーマバージョン。``TURSO_SYNC_URL`` 設定時は
# Turso と同期される。索引・列を追加・変更したら必ず +1 する。``init_db`` は
# 起動時にまずメモリ DB 以外の各 engine のローカル値を読み、すべて一致して
# いれば ``create_all`` と ``_apply_light_migrations`` をスキップする。
SCHEMA_VERSION = 2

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


def _normalize_sql_fragment(fragment: str) -> str:
    """Compare SQL fragments by ignoring case, whitespace and outer parens."""
    text_value = " ".join(fragment.split()).lower()
    while text_value.startswith("(") and text_value.endswith(")"):
        text_value = text_value[1:-1].strip()
    return text_value.replace(" ", "")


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


def _local_db_file_path(engine: Engine) -> str | None:
    """Return the absolute path of the engine's local DB file.

    ``None`` for remote (host-bearing) libSQL connections, in-memory
    databases, and objects that do not expose a SQLAlchemy URL. Local file
    engines (plain SQLite and Turso embedded replicas) read and sync that
    file.
    """
    url = getattr(engine, "url", None)
    if url is None:
        return None
    if not url.drivername.startswith(("sqlite", "libsql")):
        return None
    if url.host:
        return None
    database = url.database
    if not database or database == ":memory:":
        return None
    return os.path.abspath(database)


def _is_memory_engine(engine: Engine) -> bool:
    """True for an in-memory database (no persisted schema or version).

    The check is made on the URL's database component, so a file whose path
    merely contains ``:memory:`` is not misclassified. An absent database
    component (``sqlite://``), ``:memory:``, and URI filenames that select
    shared memory (``file:...?mode=memory``) are all in-memory.
    """
    url = getattr(engine, "url", None)
    if url is None:
        return False
    database = url.database or ""
    if not database or database == ":memory:":
        return True
    if database.startswith("file::memory:"):
        return True
    if not database.startswith("file:"):
        return False
    return "mode=memory" in database or url.query.get("mode") == "memory"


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
    source: str, reason: str, *, shared: bool = False
) -> SchemaVersionError:
    """Build the error for a ``schema_meta`` table with an unusable shape.

    ``shared`` selects the recovery hint: a replica/remote database is fixed on
    the shared Turso primary and then pulled with ``hw-genie sync``, whereas a
    plain local database must be restored or recreated.
    """
    if shared:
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


def _validate_schema_meta_rows(rows: Iterable[Sequence[Any]], source: str, *, shared: bool = False) -> None:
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
    recovery hint. A table that does not exist yet (empty ``rows``) is the
    normal "not initialised" case and is left to the version query.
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
        raise _schema_meta_shape_error(source, "has no 'key' column", shared=shared)
    key_type = key[1]
    if not _column_accepts_text_key(key_type):
        raise _schema_meta_shape_error(
            source,
            f"declares 'key' as {key_type!r}, which cannot hold the "
            "'version' text (use TEXT affinity or leave it untyped)",
            shared=shared,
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
            )
        names = ", ".join(name for _position, name in pk_columns)
        raise _schema_meta_shape_error(
            source,
            f"declares a PRIMARY KEY over ({names}); only (key) is supported",
            shared=shared,
        )
    value = columns.get("value")
    if value is None:
        raise _schema_meta_shape_error(
            source, "has no 'value' column", shared=shared
        )
    value_type = value[1]
    if not _column_is_numeric_readable(value_type):
        raise _schema_meta_shape_error(
            source,
            f"declares 'value' as a non-numeric type {value_type!r}",
            shared=shared,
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


def _read_version_via(read: Callable[[], Any], *, source: str, shared: bool = False) -> int | None:
    """Run a version read with transient retries and missing-table handling.

    ``read`` is a zero-arg callable that acquires its own connection and
    returns the raw stored value. A missing ``schema_meta`` table is the normal
    "not initialised yet" case and maps to ``0``; any other failure maps to
    ``None`` (unknown), which the caller resolves per configuration (migrate a
    local file or fail closed for a remote primary). A ``schema_meta`` table
    without the ``value`` column is an unrecoverable shape and raises
    ``SchemaVersionError`` naming ``source``; ``shared`` selects its hint.
    """

    def _read() -> int:
        raw = read()
        return 0 if raw is None else int(raw)

    try:
        return retry_on_wal_contention(_read, logger=logger)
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
                source, "has no 'value' column", shared=shared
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

    Local file engines (including a Turso embedded replica) read the row
    straight from that file: the replica's on-connect ``sync()`` would turn
    this fast startup check into a network round-trip. Remote connections use
    the engine. The shape check (``PRAGMA table_info``) runs on the same
    connection as the version read, so the two cannot disagree, and is
    performed whenever the value would trigger a migration (unknown, ``0``, or
    older than ``SCHEMA_VERSION``).

    The value is read with ``CAST(... AS INTEGER)``, so a non-numeric stored
    value reads as ``0`` and triggers migrations. Returns ``0`` when the
    table or row is absent. A missing local file is ``0`` for plain SQLite
    (the next migration creates it) but ``None`` for an embedded replica: the
    replica must be created by ``sync()`` first, so its shared schema is not
    known yet. Returns ``None`` when the value cannot be determined at all
    (e.g. the read failed), which is distinct from a known version of ``0``.
    """
    path = _local_db_file_path(engine)
    if path is not None and not os.path.exists(path):
        if _is_embedded_replica(engine):
            logger.debug(
                "Embedded replica %s has not been created yet; sync it before "
                "reading its schema version.",
                path,
            )
            return None
        # 空の DB ファイルを作らずに済ませる（テーブルも無いので 0）。
        return 0

    source = _describe_engine(engine)
    shared = _engine_uses_shared_database(engine)

    def _read() -> int | None:
        if path is not None:
            # WAL モードのレプリカは read-only URI だと読めないことがあるため
            # read-write で開く（このクエリは読み取りのみ）。短い timeout で
            # 開き、競合は retry_on_wal_contention に任せる。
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
        with engine.connect() as live_conn:
            return _read_version_with_shape_check(
                lambda: live_conn.exec_driver_sql(_SCHEMA_VERSION_SELECT).scalar(),
                lambda: live_conn.exec_driver_sql(
                    "PRAGMA table_info(schema_meta)"
                ).all(),
                engine,
                source,
            )

    return _read_version_via(_read, source=source, shared=shared)


def _sync_on_connect_enabled() -> bool:
    """True unless ``TURSO_SYNC_ON_CONNECT=false`` (the ``--no-sync`` mode)."""
    return os.environ.get("TURSO_SYNC_ON_CONNECT", "true").lower() != "false"


def _is_embedded_replica(engine: Engine) -> bool:
    """True for a local libSQL embedded replica (``sync_url`` and no host)."""
    url = getattr(engine, "url", None)
    if url is None:
        return False
    return not url.host and bool(url.query.get("sync_url"))


def _engine_uses_shared_database(engine: Engine) -> bool:
    """True when ``engine``'s schema is owned by a shared/replica database.

    A remote engine and an embedded replica both mirror a shared Turso
    database, so a broken ``schema_meta`` must be repaired there and pulled
    with ``hw-genie sync``. A plain local file has no shared owner and is
    restored or recreated instead.
    """
    if getattr(engine, "url", None) is None:
        return False
    return _local_db_file_path(engine) is None or _is_embedded_replica(engine)


_on_connect_sync_suspend_depth = 0
_on_connect_sync_suspended_previous: str | None = None


@contextmanager
def _suspend_on_connect_sync() -> Iterator[None]:
    """Disable the dialect's on-connect sync for the duration of an explicit sync.

    An explicit ``sync()`` already pulls the snapshot once; keeping the
    on-connect sync enabled would make ``engine.connect()`` pull it a second
    time. The flag is process-global, so entry/exit is reference-counted under
    :data:`_wal_io_lock`: the first entrant remembers the previous value and
    sets ``false``, nested or concurrent entrants only bump the depth, and the
    last exit restores the remembered value. Without the count, an inner exit
    would re-enable sync while an outer explicit sync is still running. The
    lock is only held for the switch: the caller's body (including retry
    backoff sleeps) runs unlocked so other threads are not blocked.
    """
    global _on_connect_sync_suspend_depth, _on_connect_sync_suspended_previous
    with _wal_io_lock:
        if _on_connect_sync_suspend_depth == 0:
            _on_connect_sync_suspended_previous = os.environ.get(
                "TURSO_SYNC_ON_CONNECT"
            )
            os.environ["TURSO_SYNC_ON_CONNECT"] = "false"
        _on_connect_sync_suspend_depth += 1
    try:
        yield
    finally:
        with _wal_io_lock:
            _on_connect_sync_suspend_depth -= 1
            if _on_connect_sync_suspend_depth == 0:
                previous = _on_connect_sync_suspended_previous
                _on_connect_sync_suspended_previous = None
                if previous is None:
                    os.environ.pop("TURSO_SYNC_ON_CONNECT", None)
                else:
                    os.environ["TURSO_SYNC_ON_CONNECT"] = previous


def sync_engine_once(
    engine: Engine, *, raise_errors: bool = False, attempts: int = 3
) -> bool:
    """Sync ``engine``'s embedded replica once and report whether it succeeded.

    A non-replica engine with a SQLAlchemy URL returns ``False`` before opening
    a connection (nothing to sync). For an embedded replica the snapshot is
    refreshed with exactly one explicit ``sync()`` on a connection; the
    dialect's on-connect sync is suspended for the call so a single invocation
    cannot pull twice. The return value therefore reflects whether this sync
    succeeded. A failure is logged as a warning and returns ``False``;
    ``raise_errors=True`` re-raises it so a CLI caller can print the underlying
    cause. ``attempts`` controls the transient-error retry count (``hw-genie
    sync`` uses more attempts than the startup check).
    """
    if getattr(engine, "url", None) is not None and not _is_embedded_replica(engine):
        return False

    def _sync() -> None:
        with _suspend_on_connect_sync():
            with engine.connect() as conn:
                raw = conn.connection.dbapi_connection
                sync = getattr(raw, "sync", None)
                if sync is None:
                    raise RuntimeError(
                        "the libSQL connection does not expose sync(); the replica "
                        "snapshot cannot be refreshed"
                    )
                # WAL への書き込みはプロセス内の他の書き込みと直列化する。
                # ロックはこの試行内だけ保持し、再試行のバックオフ中は解放する。
                with _wal_io_lock:
                    sync()

    try:
        retry_on_wal_contention(
            _sync, attempts=attempts, base_delay=0.25, logger=logger
        )
    except Exception:
        if raise_errors:
            raise
        logger.warning(
            "Failed to sync a local replica; its snapshot may be stale until "
            "the next successful sync.",
            exc_info=True,
        )
        return False
    return True


def _sync_replica_for_version_check(engine: Engine) -> bool:
    """Sync an embedded replica before the authoritative version is read.

    A replica's local snapshot can lag behind the primary, and the local
    version is what decides whether migrations run. Pulling once per engine
    here keeps the authoritative read from using a stale snapshot. Plain local
    files and remote (host-bearing) connections have nothing to sync.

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
    path; this helper always goes through the engine (a network read for a
    remote primary, a pooled connection for a local file). It is used to
    re-read the authoritative value when the first read returned ``None``,
    and performs the shape check on the same connection whenever the version
    would trigger a migration (unknown, 0, or older than ``SCHEMA_VERSION``).

    Returns ``0`` when the table/row is absent and ``None`` when the value
    cannot be determined. A remote call whose value stays unknown is a
    fail-closed error in :func:`init_db`, because migrating a remote primary
    without knowing its version could apply DDL to a newer schema.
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

    The row is written with a plain DML upsert, so an embedded replica forwards
    it to the Turso primary and other machines pick it up on their next sync.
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
        # ローカルファイル（レプリカ含む）だけが共有 WAL を持つ。リモート
        # 直結の write engine はプロセス内ロックを必要としない。
        if _local_db_file_path(engine) is not None:
            with _wal_io_lock:
                _write()
        else:
            _write()

    try:
        retry_on_wal_contention(_write_maybe_locked, logger=logger)
    except Exception:
        logger.warning(
            "Failed to persist schema version %d; the local snapshot is not "
            "updated, so the migrations run again on the next start.",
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
            "The embedded replica may be stale, so the shared schema cannot be "
            "confirmed. Check your network, run `hw-genie sync`, then restart."
        ),
    )


def init_db(enforce_version: bool = True) -> None:
    # Ensure the schema exists on the read engine (a local snapshot or a remote
    # connection) and on the write engine when ``TURSO_WRITE_REMOTE=true``
    # connects to the primary directly. In-memory databases always receive the
    # full schema; persisted engines are migrated according to the version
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

    # The authoritative value is the write engine's stored version when it is
    # distinct (it talks to the primary directly), else the read engine's.
    # Reuse the value read above: each engine is read once on the normal path.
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
                    "sync is disabled (--no-sync) and the embedded replica at "
                    f"{_describe_engine(version_engine)} is not at schema "
                    f"version {SCHEMA_VERSION}.",
                    hint=(
                        "`--no-sync` skips the replica update. Run "
                        "`hw-genie sync` to refresh it, then restart."
                    ),
                )
            raise _shared_schema_unverified(
                f"the embedded replica at {_describe_engine(version_engine)} "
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

    # A distinct remote write engine is migrated alone; the read replica picks
    # the schema up from the post-write sync or must already be current. A
    # stale replica is never migrated locally: without sync there is no way to
    # know the shared schema, so the command fails closed instead.
    remote_write_engine = (
        version_engine is not read_engine and not version_engine_has_local_file
    )
    if remote_write_engine:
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
                "sync is disabled (--no-sync) and the embedded replica at "
                f"{_describe_engine(stale_replicas[0])} is not at schema "
                f"version {SCHEMA_VERSION}.",
                hint=(
                    "`--no-sync` skips the replica update. Run `hw-genie sync` "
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
        if current is None and _local_db_file_path(eng) is None:
            # A remote engine must never receive DDL while its version is
            # unknown. Re-read once through the live connection, then fail
            # closed rather than guessing.
            current = _read_schema_version_via_engine(eng)
            if current is not None:
                versions[eng] = current
            else:
                raise SchemaVersionError(
                    "Cannot read the schema version of the remote database at "
                    f"{_describe_engine(eng)}; refusing to apply migrations "
                    "without knowing its version.",
                    hint=(
                        "Check the connection to the database, then retry. If "
                        "the database is reachable, repair schema_meta (see "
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
    # 別 write engine がある場合はそちら（primary 直結）に書き、レプリカの
    # write を避ける。同一なら read engine に書く。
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

    # The version now lives on the authoritative engine (a remote write engine
    # when TURSO_WRITE_REMOTE=true). Pull it into every other local replica
    # once so the next start takes the fast path instead of reading the
    # authority and running the idempotent migrations again. A remote write
    # config must confirm the replica actually caught up: a stale read replica
    # is a fail-closed error so the next command cannot run against it.
    if not _sync_on_connect_enabled():
        return
    for eng in non_memory_engines:
        if eng is version_engine or not _is_embedded_replica(eng):
            continue
        if not sync_engine_once(eng):
            if remote_write_engine:
                raise _shared_schema_unverified(
                    f"the embedded replica at {_describe_engine(eng)} could "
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
                "the schema version of the embedded replica at "
                f"{_describe_engine(eng)} cannot be read after syncing."
            )
            if remote_write_engine:
                raise _shared_schema_unverified(reason)
            logger.warning(
                "Cannot read the schema version of the local replica %s after "
                "syncing; the next start re-checks the authoritative version "
                "(slower, still correct).",
                _describe_engine(eng),
            )
            continue
        if synced_version != SCHEMA_VERSION:
            if remote_write_engine:
                raise _shared_schema_unverified(
                    f"the embedded replica at {_describe_engine(eng)} still "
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
    """Force the embedded Turso replica to re-sync before the next read.

    ``TURSO_SYNC_ON_CONNECT`` only syncs when a *new* DBAPI connection is
    created. Long-lived processes (multi-account workers, live ToE sweeps) reuse
    pooled connections and therefore keep reading the snapshot from process
    start. Disposing the pool makes the next checkout open a fresh connection,
    which triggers the on-connect ``sync()`` in :class:`TursoReplicaDialect`.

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
            _last_replica_sync = now
            _engine.dispose()
    except Exception:  # pragma: no cover - best-effort
        logger.warning("Turso replica sync_replica() dispose failed", exc_info=True)
