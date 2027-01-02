"""Single-process multi-account execution with mode-specific concurrency.

This module powers ``hw-genie multi <mode>`` bulk runs without
spawning one OS process per account. Running every account's routine inside a
single Python process means all Turso Sync connections share one process, so the
Turso Sync replica (local file + Turso Sync) can be opened concurrently without
the ``wal_insert_begin failed`` WAL contention that occurs when multiple
*separate* processes race to write the same local replica file (see issue #47).

The workload is I/O bound (network waits dominate), so a thread pool is enough
for good concurrency and keeps each account's work isolated behind its own
``try/except`` so one account's failure cannot abort the others. The runner
itself resolves ``max_parallel``; ``main.cmd_multi`` decides each mode's
default and validation policy (real runs are parallel by default except
``multi asgard-raid``, dry-run runs in dry-run-capable modes other than
``arena-watch`` force ``max_parallel=1``, and ``asgard-raid`` rejects
``--parallel < 1`` with exit 2).
"""

import functools
import logging
import re
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Iterable, Iterator, Sequence

from hw_genie.battle.engine import DEFAULT_AUTH_SERVER_URL
from hw_genie.core.client import (
    Emojis,
    HWAuthError,
    HWClient,
    PlayerStatus,
    get_header,
    load_session_headers,
    session_not_found_message,
    strip_session_not_found_prefix,
)
from hw_genie.core.library import format_reward_key, id_label
from hw_genie.core.session_manager import SessionManager
from hw_genie.core.utils import (
    display_width,
    get_log_account,
    pad,
    rank_color,
    reset_log_account,
    set_log_account,
    style,
    truncate_display,
)

if TYPE_CHECKING:
    from hw_genie.commands.hero_shopping import ShopId
    from hw_genie.core.battle_log import ImportStats

# Auth-expiry recovery for opt-in long-running routines (ToE live / Invasion):
# wait for the auth-capture userscript to re-sync the stored session, then retry.
_AUTH_RETRY_ATTEMPTS = 3
_AUTH_REFRESH_POLLS = 30
_AUTH_REFRESH_WAIT = 2.0

logger = logging.getLogger(__name__)

_INTERRUPTED_BY_USER_MESSAGE = "interrupted by user"


class _PendingInterruptError(InterruptedError):
    """Runner-generated marker for a cancelled future or account left pending."""

    def __init__(self) -> None:
        super().__init__(_INTERRUPTED_BY_USER_MESSAGE)


_cancel_event = threading.Event()


def request_cancel() -> None:
    """Signal cooperative cancellation (Ctrl+C) to running workers."""
    _cancel_event.set()


def is_cancelled() -> bool:
    """True when a Ctrl+C cancellation has been requested."""
    return _cancel_event.is_set()


def reset_cancel() -> None:
    """Clear the cancellation flag (call before starting a new run)."""
    _cancel_event.clear()


_quiet_event = threading.Event()


def set_quiet(quiet: bool) -> None:
    """Set whether progress/step display from this module is suppressed.

    Result summaries and errors/warnings are not affected. Step logs
    printed inside routines (single-command output) are not suppressed.
    """
    if quiet:
        _quiet_event.set()
    else:
        _quiet_event.clear()


def is_quiet() -> bool:
    """True when progress/step display is suppressed."""
    return _quiet_event.is_set()


def wait_for_cancel(timeout: float) -> bool:
    """Wait up to ``timeout`` seconds for a cancellation request.

    Returns True when cancelled during the wait, False when the timeout
    elapsed without a request.
    """
    return _cancel_event.wait(timeout)


def list_account_aliases() -> list[str]:
    """Return all registered account aliases in registration order.

    ``list_accounts`` already orders by id (the rowid alias), so multi runs
    execute accounts in the order they were registered.
    """
    return SessionManager.list_accounts()


_MULTI_REQUIRED_HEADER_PREFIX = "x-auth-"


def multi_headers_ready(headers: object) -> bool:
    """True when stored headers exist and carry at least one ``x-auth-*`` key.

    Presence gate only (not validity): the full contract lives in
    ``auth_server.REQUIRED_HEADER_KEYS`` and expiry surfaces later as
    :class:`HWAuthError` at the first API call (see :func:`run_for_account`).
    Non-dict / empty-dict headers are never ready.
    """
    if not isinstance(headers, dict) or not headers:
        return False
    return any(str(k).lower().startswith(_MULTI_REQUIRED_HEADER_PREFIX) for k in headers)


def preflight_multi_accounts(
    accounts: Sequence[str] | Iterable[str] | None,
) -> tuple[list[str], dict[str, tuple[object | None, BaseException | None]]]:
    """Split ``accounts`` into ``(ready, prefailed)`` without any network I/O.

    Only the presence of stored session headers (via
    :func:`load_session_headers`) and of required ``x-auth-*`` keys is
    checked; no API call is made, so no extra rate-limit cost or worker is
    spent on accounts that cannot run. Missing accounts become failure
    entries with the same message the per-account runner reports
    (``session_not_found_message(acc)``) so summaries and run-logs
    stay consistent. A stored-but-expired session (dead signature) is
    *not* detectable here — expiry only surfaces at the first API call as
    :class:`HWAuthError` (see :func:`run_for_account`).

    Duplicate aliases collapse to first-seen order (dict result semantics);
    callers should dedupe before spawning workers.
    """
    ready: list[str] = []
    prefailed: dict[str, tuple[object | None, BaseException | None]] = {}
    for acc in accounts or []:
        if acc in ready or acc in prefailed:
            continue
        try:
            headers = load_session_headers(acc)
        except Exception as exc:  # noqa: BLE001 - unresolvable alias counts as missing
            logger.warning("Preflight: cannot load session for '%s': %s", acc, type(exc).__name__)
            headers = None
        if multi_headers_ready(headers):
            ready.append(acc)
        else:
            prefailed[acc] = (
                None,
                RuntimeError(session_not_found_message(acc)),
            )
    return ready, prefailed


def resolve_max_parallel(
    max_parallel: int | None, account_count: int
) -> int:
    """Compute the effective worker count.

    ``HW_MAX_PARALLEL`` (and callers passing ``max_parallel``) control the
    concurrency ceiling. A value <= 0 means "unbounded" (clamped to the number
    of accounts). At least one worker is always returned.
    """
    if max_parallel is None:
        max_parallel = int(_env_int("HW_MAX_PARALLEL", 0))
    if max_parallel <= 0:
        return max(account_count, 1)
    return min(max_parallel, max(account_count, 1))


def _env_int(name: str, default: int) -> int:
    try:
        return int(__import__("os").environ.get(name, default))
    except (TypeError, ValueError):
        return default


# --- Compact ToE progress: per-account status dashboard --------------------
# Multi ToE runs fan out across threads; without coordination their
# per-attempt lines interleave. The dashboard gives each worker one
# lock-guarded status line keyed by account
# (`[acc] rival X [a/b] wins w pace ...`). TTY: ``\r`` in-place update;
# non-TTY: plain throttled lines. The lock only guards printing — API
# parallelism and result ordering are untouched.

TOE_PROGRESS_THROTTLE_SECS = 5.0


def sanitize_progress_log(text: str | None) -> str | None:
    """Collapse ``\\r`` in-place updates for stored run logs.

    Keeps only the text after the last ``\\r`` on each line (the final
    visible status), so :class:`OutputCapture` buffers never persist bare
    carriage returns. ``None`` passes through; text without ``\\r`` is
    returned unchanged.
    """
    if text is None or "\r" not in text:
        return text
    return "\n".join(
        line.rsplit("\r", 1)[-1] if "\r" in line else line
        for line in text.split("\n")
    )


class ToeProgressDashboard:
    """Thread-safe per-account one-line status display for multi ToE runs."""

    def __init__(self, throttle_secs: float = TOE_PROGRESS_THROTTLE_SECS) -> None:
        self._lock = threading.Lock()
        try:
            self._throttle = float(throttle_secs)
        except (TypeError, ValueError):
            self._throttle = TOE_PROGRESS_THROTTLE_SECS
        self._last_emit: dict[str, float] = {}

    def update(self, account: str, message: str, force: bool = False) -> None:
        """Render ``message`` as ``account``'s status line (thread-safe)."""
        if is_quiet():
            return
        import sys
        import time as _time

        acc = str(account or "?")
        text = message if message.startswith(f"[{acc}]") else f"[{acc}] {message}"
        try:
            is_tty = bool(sys.stdout.isatty())
        except Exception:
            is_tty = False
        with self._lock:
            if is_tty:
                try:
                    sys.stdout.write("\r" + text)
                    sys.stdout.flush()
                except Exception:
                    pass
                return
            now = _time.monotonic()
            last = self._last_emit.get(acc, 0.0)
            if force or (now - last) >= self._throttle:
                self._last_emit[acc] = now
                try:
                    print(text, flush=True)
                except Exception:
                    pass

    def finish(self, account: str | None = None) -> None:
        """Terminate an active TTY status line (newline); no-op otherwise."""
        import sys

        try:
            is_tty = bool(sys.stdout.isatty())
        except Exception:
            is_tty = False
        if not is_tty:
            return
        with self._lock:
            try:
                sys.stdout.write("\n")
                sys.stdout.flush()
            except Exception:
                pass


class _AccountPrefixStream:
    """Thread-aware stdout proxy that prefixes worker lines with ``[account]``.

    Each worker buffers a partial line in thread-local state and emits complete
    lines atomically under a lock, so concurrent accounts never interleave
    mid-line. Writes from threads without a log-account context (for example
    the main thread's summary) pass straight through untouched.
    """

    def __init__(self, target: Any) -> None:
        self._target = target
        self._lock = threading.RLock()
        self._local = threading.local()

    def _state(self) -> dict[str, str]:
        state = getattr(self._local, "state", None)
        if state is None:
            state = {"buf": ""}
            self._local.state = state
        return state

    @staticmethod
    def _prefix_line(account: str, line: str) -> str:
        if not line:
            return "\n"
        if f"[{account}]" in line:
            return f"{line}\n"
        return f"[{account}] {line}\n"

    def write(self, data: str) -> int:
        with self._lock:
            account = get_log_account()
            if not account:
                return self._target.write(data)
            state = self._state()
            buf = state["buf"] + data
            if "\n" not in buf:
                state["buf"] = buf
                return len(data)
            complete, _, remainder = buf.rpartition("\n")
            state["buf"] = remainder
            text = "".join(
                self._prefix_line(account, line)
                for line in complete.split("\n")
            )
            self._target.write(text)
            return len(data)

    def writelines(self, lines: Iterable[str]) -> None:
        for line in lines:
            self.write(line)

    def flush_account(self, account: str) -> None:
        """Emit any buffered partial line for the current thread."""
        with self._lock:
            state = self._state()
            if not state["buf"]:
                return
            buffered = state["buf"]
            state["buf"] = ""
            self._target.write(self._prefix_line(account, buffered))

    def flush(self) -> None:
        with self._lock:
            self._target.flush()

    def isatty(self) -> bool:
        try:
            return bool(self._target.isatty())
        except Exception:
            return False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._target, name)


@contextmanager
def _account_prefixed_stdout() -> Iterator[_AccountPrefixStream]:
    """Install :class:`_AccountPrefixStream` for the duration of a multi run."""
    stream = sys.stdout
    if isinstance(stream, _AccountPrefixStream):
        yield stream
        return
    proxy = _AccountPrefixStream(stream)
    sys.stdout = proxy
    try:
        yield proxy
    finally:
        try:
            proxy.flush()
        finally:
            sys.stdout = stream


def _run_for_account_entry(
    account: str,
    routine: Callable[[HWClient, str], object],
) -> tuple[str, object | None, BaseException | None]:
    token = set_log_account(account)
    try:
        return run_for_account(account, routine)
    finally:
        try:
            flush_account = getattr(sys.stdout, "flush_account", None)
            if callable(flush_account):
                flush_account(account)
        finally:
            reset_log_account(token)


def run_for_account(
    account: str,
    routine: Callable[[HWClient, str], object],
) -> tuple[str, object | None, BaseException | None]:
    """Execute ``routine(client, account)`` for a single account.

    Returns ``(account, result, error)``. Any ``Exception`` is captured (not
    raised) so callers can decide how to report failures while keeping the
    other accounts running; ``KeyboardInterrupt`` / ``SystemExit`` propagate
    to the future handler.
    """
    if getattr(routine, "requires_session", True):
        headers = load_session_headers(account)
        if not multi_headers_ready(headers) or headers is None:
            err = RuntimeError(session_not_found_message(account))
            logger.error("%s: %s", account, err)
            return account, None, err
    else:
        headers = {}

    # Long ToE sweeps can outlive a session token. The auth-capture userscript
    # re-syncs the stored session on its next API call, so routines that opt in
    # (idempotent, score-max-held) reload headers and retry instead of failing
    # the whole account.
    retry_on_auth = bool(getattr(routine, "retry_on_auth", False))
    attempts = _AUTH_RETRY_ATTEMPTS if retry_on_auth else 1
    auth_exc: HWAuthError | None = None
    for attempt in range(attempts):
        try:
            client = HWClient(headers)
            result = routine(client, account)
            return account, result, None
        except HWAuthError as exc:
            auth_exc = exc
            if attempt + 1 >= attempts:
                break
            prev_token = get_header(headers or {}, "x-auth-token")
            refreshed = None
            try:
                for _ in range(_AUTH_REFRESH_POLLS):
                    time.sleep(_AUTH_REFRESH_WAIT)
                    refreshed = load_session_headers(account, fresh=True)
                    if refreshed and get_header(refreshed, "x-auth-token") != prev_token:
                        break
            except Exception:  # never let a refresh failure escape the account
                logger.warning("%s: session refresh failed", account, exc_info=True)
                refreshed = None
            # Fail fast when the userscript has not written a new token: sleeping
            # through the full poll budget and re-running with the same headers
            # would just burn another expiry.
            if (
                not refreshed
                or not multi_headers_ready(refreshed)
                or get_header(refreshed, "x-auth-token") == prev_token
            ):
                logger.warning(
                    "%s: session expired and no refreshed token is available yet; not retrying",
                    account,
                )
                break
            headers = refreshed
            logger.warning(
                "%s: session expired; reloading the userscript-refreshed session and retrying (%d/%d)",
                account,
                attempt + 2,
                attempts,
            )
            continue
        except Exception as exc:  # noqa: BLE001 - isolate per-account failures
            logger.error(
                "Account '%s' failed: %s\n%s",
                account,
                exc,
                "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)),
            )
            return account, None, exc

    # Auth retries exhausted (or retries disabled). Reshape to one line so the
    # account, cause and remediation stay visible in summaries/run-logs.
    assert auth_exc is not None
    first_line = str(auth_exc).strip().splitlines()
    detail = first_line[0].strip() if first_line and first_line[0].strip() else type(auth_exc).__name__
    reshaped = (
        f"Session expired for '{account}': {detail}. "
        "Re-sync via auth-server/curl, then retry"
    )
    logger.error("%s: %s", account, reshaped)
    new_err = HWAuthError(reshaped)
    try:
        new_err.__cause__ = auth_exc
    except Exception:  # pragma: no cover - defensive
        pass
    return account, None, new_err


def _record_future_result(
    fut: Future[tuple[str, object | None, BaseException | None]],
    account: str,
    results: dict[str, tuple[object | None, BaseException | None]],
    pool: ThreadPoolExecutor | None = None,
) -> None:
    """Store one future's ``(result, error)`` under ``account``.

    Shared by normal completion (worker ``KeyboardInterrupt``), the done and
    cooperative-wait paths of the Ctrl+C handler so cancel/interrupt handling
    cannot drift between them. A ``CancelledError``
    maps to the runner's dedicated ``_PendingInterruptError`` marker; a
    worker-raised ``KeyboardInterrupt`` maps to a plain
    ``InterruptedError("interrupted by user")`` (kept separate from the pending
    marker); other exceptions are preserved for reporting.
    The worker-raised ``KeyboardInterrupt`` decision uses the future state
    (``done()``, ``cancelled()`` and the stored exception) rather than
    ``is_cancelled()``. This helper is also called from the cancellation
    handler after ``request_cancel()`` for futures that already completed with
    a worker ``KeyboardInterrupt``, and the same contract applies to futures
    that finish with a worker ``KeyboardInterrupt`` during the cooperative
    wait; those must stay plain account errors.
    The normal completion path checks ``is_cancelled()`` first only to route a
    main-thread SIGINT raised near ``future.result()`` into the cancellation
    handler, which cancels pending futures and performs the cooperative wait.
    ``SystemExit`` (2nd Ctrl+C from the main signal handler) force-aborts:
    cooperative cancellation is requested, the pool is shut down, and the
    exit propagates. On the 2nd press the main
    SIGINT handler restores ``SIG_DFL`` and raises ``SystemExit(130)`` so any
    further Ctrl+C during interpreter/ThreadPoolExecutor shutdown terminates
    via the OS signal instead of raising KeyboardInterrupt inside atexit.
    Worker threads are still joined at interpreter shutdown (atexit), so a
    long in-flight API call is not abandoned instantly.
    """
    from concurrent.futures import CancelledError as _CancelledError

    try:
        _res_acc, res, err = fut.result()
    except KeyboardInterrupt:
        if (
            not fut.done()
            or fut.cancelled()
            or not isinstance(fut.exception(), KeyboardInterrupt)
        ):
            request_cancel()
            if pool is not None:
                try:
                    pool.shutdown(wait=False, cancel_futures=True)
                except TypeError:  # pragma: no cover - Python < 3.9
                    pool.shutdown(wait=False)
            raise
        # The worker itself raised (no summary produced): log the original
        # exception and record a plain interrupted error, not the pending marker.
        logger.warning(
            "Account '%s' worker raised KeyboardInterrupt",
            account,
            exc_info=True,
        )
        results[account] = (None, InterruptedError(_INTERRUPTED_BY_USER_MESSAGE))
        return
    except SystemExit:
        request_cancel()
        if pool is not None:
            try:
                pool.shutdown(wait=False, cancel_futures=True)
            except TypeError:  # pragma: no cover - Python < 3.9
                pool.shutdown(wait=False)
        raise
    except _CancelledError:
        results[account] = (None, _PendingInterruptError())
        return
    except Exception as exc:  # noqa: BLE001 - preserve per-account failure
        results[account] = (None, exc)
        return
    results[account] = (res, err)


def run_all_accounts(
    routine: Callable[[HWClient, str], object],
    accounts: Sequence[str] | None = None,
    max_parallel: int | None = None,
    cooperative_wait: bool = False,
) -> dict[str, tuple[object | None, BaseException | None]]:
    """Run ``routine`` for every registered account inside one process.

    Args:
        routine: Callable taking ``(client, account_alias)``.
        accounts: Explicit account list. When ``None`` every registered account
            is used.
        max_parallel: Concurrency limit. Defaults to ``HW_MAX_PARALLEL`` /
            unbounded.
        cooperative_wait: When True, a still-running worker is awaited after
            a user cancel so its partial result is preserved. Only enable for
            routines that poll the cooperative cancel flag (ToE tier loop /
            hybrid engine, asgard-raid, arena-watch, and Invasion's emblem /
            shop / boss loop, which returns an ``InvasionResult`` with
            ``interrupted=True`` and partial wins/buys/cycles); other routines
            would block until they finish. Prefix-output routines (daily/full)
            are always awaited on interrupt even when this is False so the
            stdout prefix proxy stays installed until in-flight workers finish;
            their completed results are absorbed rather than replaced with
            the dedicated pending-interrupt marker. Pending futures stay
            ``Interrupted`` with the runner's ``_PendingInterruptError`` marker.

    Returns:
        Mapping of ``account -> (result, error)``. Entries with an error may
        still be displayed/recorded as interrupted/ok depending on mode and
        error origin (see ``summarize_*`` and ``_run_log_account_failure``);
        other errors are failed accounts (the exception object is provided for
        reporting).
    """
    if accounts is None:
        accounts = list_account_aliases()
    # 下記の dict comprehension で 2 回反復するため、ジェネレータ混入を防御
    accounts = list(accounts)

    if not accounts:
        logger.warning("No accounts found; nothing to run.")
        return {}

    workers = resolve_max_parallel(max_parallel, len(accounts))
    if workers == 1:
        logger.info("Running routine for %d account(s) (sequential)...", len(accounts))
    else:
        logger.info(
            "Running routine for %d account(s) (parallel, max %d)...",
            len(accounts),
            workers,
        )

    results: dict[str, tuple[object | None, BaseException | None]] = {}
    prefix_enabled = _prefix_output_enabled(routine)
    prefix_context = (
        _account_prefixed_stdout() if prefix_enabled else nullcontext()
    )
    with prefix_context:
        pool = ThreadPoolExecutor(max_workers=workers)
        futures = {
            pool.submit(_run_for_account_entry, acc, routine): acc for acc in accounts
        }
        try:
            for fut in as_completed(futures):
                try:
                    acc, res, err = fut.result()
                except KeyboardInterrupt:
                    # Only a future whose stored exception is KeyboardInterrupt
                    # is a worker failure; a main-thread SIGINT near result()
                    # re-raises to the user-cancel handler below.
                    if (
                        is_cancelled()
                        or not fut.done()
                        or fut.cancelled()
                        or not isinstance(fut.exception(), KeyboardInterrupt)
                    ):
                        raise
                    _record_future_result(fut, futures[fut], results, pool)
                    continue
                results[acc] = (res, err)
        except SystemExit:
            request_cancel()
            try:
                pool.shutdown(wait=False, cancel_futures=True)
            except TypeError:  # pragma: no cover - Python < 3.9
                pool.shutdown(wait=False)
            raise
        except KeyboardInterrupt:
            request_cancel()
            for fut in futures:
                if not fut.done():
                    try:
                        fut.cancel()
                    except Exception:  # pragma: no cover - defensive
                        pass
            # Cooperative wait: a still-running worker was signalled via
            # request_cancel() and, when it polls the cancel flag (ToE tier loop /
            # Invasion boss loop), returns its partial summary/result after the
            # current attempt. Waiting keeps that progress (wins/total, buys/cycles)
            # instead of a dashes-only row; pending and non-cooperative accounts
            # are recorded with the dedicated _PendingInterruptError marker
            # (summaries apply mode-specific ok/failed semantics; a worker plain
            # InterruptedError is not this marker). Prefix-output routines are
            # always waited for so the stdout prefix proxy stays installed
            # until workers finish, and their completed results are absorbed
            # normally. A 2nd Ctrl+C raises SystemExit here and force-aborts.
            wait_for_workers = cooperative_wait or prefix_enabled
            waiting_printed = False
            wait_completed = False
            try:
                for fut, acc in futures.items():
                    if acc in results:
                        continue
                    if fut.cancelled():
                        results.setdefault(
                            acc, (None, _PendingInterruptError())
                        )
                        continue
                    if fut.done():
                        _record_future_result(fut, acc, results, pool)
                        continue
                    if not wait_for_workers:
                        results.setdefault(
                            acc, (None, _PendingInterruptError())
                        )
                        continue
                    if not waiting_printed:
                        if not is_quiet():
                            print(
                                "waiting for running account(s) to stop "
                                "after the current attempt...",
                                flush=True,
                            )
                        waiting_printed = True
                    _record_future_result(fut, acc, results, pool)
                wait_completed = True
            finally:
                wait_on_shutdown = prefix_enabled and wait_completed
                try:
                    if wait_on_shutdown:
                        # Keep the prefix stream installed until in-flight workers
                        # finish so residual output keeps its account prefix.
                        pool.shutdown(wait=True, cancel_futures=True)
                    else:
                        pool.shutdown(wait=False, cancel_futures=True)
                except TypeError:  # pragma: no cover - Python < 3.9
                    pool.shutdown(wait=wait_on_shutdown)
            return {acc: results.get(acc, (None, _PendingInterruptError())) for acc in accounts}
        else:
            pool.shutdown(wait=True)
            # 完了順ではなく投入順（= 登録順）で返す。dict は挿入順を保持するため、
            # summarize などの呼び出し側はそのまま並び順を表示に使える。
            return {acc: results[acc] for acc in accounts}


# --- Convenience routines usable with run_all_accounts / run_for_account ---


@dataclass(frozen=True)
class DailyRunResult:
    """Result of one multi daily/full worker (status fetched after daily raid/shop + quest counts)."""

    status: PlayerStatus | None
    quests_succeeded: int = 0
    quests_failed: int = 0


def _quest_counts(result: object) -> tuple[int, int]:
    """Extract ``(succeeded, failed)`` counts from a quest execution result."""
    if not isinstance(result, tuple) or len(result) != 3:
        raise ValueError(
            "quest execution result must be a (succeeded, failed, skipped) 3-tuple"
        )
    for value in result:
        if not isinstance(value, (list, tuple)):
            raise TypeError("quest execution result elements must be lists or tuples")
    succeeded, failed, _ = result
    return len(succeeded), len(failed)


def _run_daily_pipeline(
    client: HWClient,
    account: str,
    item_max_iterations: int = 9999,
    *,
    hero_mission_ids: Sequence[int] | None = None,
    hero_allow_recovery: bool = False,
    hero_shop_ids: "list[ShopId] | None" = None,
) -> DailyRunResult | None:
    """Run daily steps in compact multi-account mode and return a :class:`DailyRunResult`.

    The status is fetched once after the daily raid/shop and reused for the
    quest guild-boundary guard and the consolidated summary table, with no
    status fetch inside individual steps. Quests then run, and soul stones are
    exchanged once at the end.
    The item-raid payload comes from the stored mission id
    (``SessionManager.build_item_raid_payload``); quest failures are printed
    by the command without failing the routine. The returned
    :class:`DailyRunResult` carries the status and quest success/failure counts
    for the summary table.
    """
    from hw_genie.commands.daily_raid import run_daily_raid
    from hw_genie.commands.hero_raid import exchange_soul_stones
    from hw_genie.commands.quests import run_quest_execute
    from hw_genie.core.session_manager import SessionManager

    item_payload = SessionManager.build_item_raid_payload(account=account)

    run_daily_raid(
        client,
        item_payload=item_payload,
        account_alias=account,
        item_max_iterations=item_max_iterations,
        hero_mission_ids=hero_mission_ids,
        hero_allow_recovery=hero_allow_recovery,
        hero_shop_ids=hero_shop_ids,
        exchange=False,
        status_check=False,
        verbose=False,
    )
    if is_cancelled():
        return None
    status: PlayerStatus | None
    try:
        status = client.fetch_player_status()
    except HWAuthError:
        raise
    except Exception as exc:  # best-effort, never abort summary
        logger.error("Failed to fetch status for account '%s': %s", account, exc)
        status = None
    if is_cancelled():
        return None
    # Quest auto-completion: non-interactive (confirm=True), gated per account
    # by quest_defaults enabled flags. Failures are printed by the command, not
    # raised, so a quest hiccup never fails the whole daily run. The status
    # fetched above is reused for the guild recipe cycle guard.
    quest_result = run_quest_execute(
        client,
        account_alias=account,
        dry_run=False,
        confirm=True,
        verbose=False,
        player_status=status,
    )
    quests_succeeded, quests_failed = _quest_counts(quest_result)
    if is_cancelled():
        return None
    exchange_soul_stones(client, verbose=False)
    if is_cancelled():
        return None
    return DailyRunResult(
        status=status, quests_succeeded=quests_succeeded, quests_failed=quests_failed
    )


def daily_routine(
    client: HWClient, account: str, item_max_iterations: int = 9999
) -> DailyRunResult | None:
    """Run the full daily routine for ``account`` in compact multi mode."""
    return _run_daily_pipeline(client, account, item_max_iterations)


def quests_routine(dry_run: bool = False) -> Callable[[HWClient, str], object]:
    """Build a routine that completes the daily quests for any account.

    Wraps :func:`hw_genie.commands.quests.run_quest_execute` with
    ``confirm=True`` so multi-account runs stay non-interactive; the
    account-level ``quest_defaults`` ``enabled`` flags are the safety gate
    (accounts are initialized disabled, see ``ensure_quest_defaults``).

    Args:
        dry_run: Show the per-account execution plan without running anything.

    Returns:
        A routine whose result per account is the ``(succeeded, failed,
        skipped)`` triple returned by ``run_quest_execute``.
    """
    from hw_genie.commands.quests import run_quest_execute

    def run(client: HWClient, account: str) -> object:
        return run_quest_execute(
            client, account_alias=account, dry_run=dry_run, confirm=True
        )

    return run


def asgard_shop_routine(gold_buffs: bool | None = None) -> Callable[[HWClient, str], object]:
    """Build a routine that runs the Asgard Guild Raid shop auto-buy for any account.

    Osh 週は固定優先度、Maestro 週は優先度 S→A→B の組み合わせ最適化で購入し、
    その他のラインナップはスキップする（判定と購入ロジックは
    :mod:`hw_genie.commands.asgard_shop` に集約）。``gold_buffs`` は
    ``run_asgard_shop`` にそのまま伝播する（None = 週依存: Osh 週は購入しない、
    Maestro 週は購入する）。

    Returns:
        A routine whose result per account is the ``AsgardRunResult``
        returned by ``run_asgard_shop``.
    """
    from hw_genie.commands.asgard_shop import run_asgard_shop

    def run(client: HWClient, account: str) -> object:
        return run_asgard_shop(
            client, dry_run=False, account_alias=account, gold_buffs=gold_buffs
        )

    return run


def asgard_raid_routine(dry_run: bool = False) -> Callable[[HWClient, str], object]:
    """Build a routine that runs the Asgard boss teams for any account.

    Team storage / week detection / start+auto-end live in
    :mod:`hw_genie.commands.asgard_raid`. ``dry_run`` only reads
    ``clanRaid_getInfo`` and the stored teams; it never starts a battle.
    """
    from hw_genie.commands.asgard_raid import run_asgard_raid

    def run(client: HWClient, account: str) -> object:
        return run_asgard_raid(client, account_alias=account, dry_run=dry_run)

    return run


def power_tournament_routine(
    top: int | None = None, dry_run: bool = False
) -> Callable[[HWClient, str], object]:
    """Build a routine that reads the Power Tournament state and claims rewards."""
    from hw_genie.commands.power_tournament import DEFAULT_TOP, run_power_tournament

    resolved_top = DEFAULT_TOP if top is None else top

    def run(client: HWClient, account: str) -> object:
        return run_power_tournament(
            client, account_alias=account, top=resolved_top, dry_run=dry_run
        )

    return run


def seers_game_routine(
    client: HWClient,
    account: str,
    pick: int = 2,
    max_games: int | None = None,
    dry_run: bool = False,
) -> object:
    """Run the Seer's Game loop for ``account`` until the coins run out.

    Thin wrapper over :func:`hw_genie.commands.seers_game.run_seers_game`
    so it can be used directly as a ``run_all_accounts`` routine (the
    ``multi`` command binds the extra args with :func:`functools.partial`).

    Returns:
        The ``SeersGameResult`` returned by ``run_seers_game``.
    """
    from hw_genie.commands.seers_game import run_seers_game

    return run_seers_game(
        client,
        pick=pick,
        max_games=max_games,
        dry_run=dry_run,
        account_alias=account,
    )


def fates_wish_routine(
    client: HWClient,
    account: str,
    dry_run: bool = False,
) -> object:
    """Run Fate's Wish spins and Treasure of Fate games for ``account``.

    Thin wrapper over :func:`hw_genie.commands.fates_wish.run_fates_wish`
    so it can be used directly as a ``run_all_accounts`` routine (the
    ``multi`` command binds ``dry_run`` with :func:`functools.partial`).

    Returns:
        The ``FatesWishResult`` returned by ``run_fates_wish``.
    """
    from hw_genie.commands.fates_wish import run_fates_wish

    return run_fates_wish(client, dry_run=dry_run, account_alias=account)


def invasion_routine(
    client: HWClient,
    account: str,
    dry_run: bool = False,
    chapter_id: int | None = None,
    engine: str = "hybrid",
    auth_server_url: str = DEFAULT_AUTH_SERVER_URL,
    stop_before_last: bool = False,
    surrender_before_last: bool = False,
    farm: bool = False,
    max_wins: int | None = None,
    battle_delay: float | None = None,
) -> object:
    """Run Invasion for ``account`` (optionally farming the resolved chapter repeatedly until the win target).

    ``dry_run`` only reads ``invasion_getInfo`` / ``shopGetAll`` /
    ``inventoryGet`` / ``shopGet`` (and ``heroGetAll`` for Hero events, plus
    ``questGetAll`` when resolving the farm target) and never starts a battle,
    buys items, or changes chapters. A real run uses the userscript bridge
    (``hybrid``, same as ToE) or the headless Chromium engine (``playwright``)
    so the server-valid ``progress`` is generated by the game engine.
    ``chapter_id=None`` auto-resolves the active/event chapter and fails
    without ``--chapter-id`` when unresolved.

    ``farm=True`` re-enters the chapter after chapter completion, lives
    exhaustion, the configured consecutive-loss threshold for the same boss,
    insufficient units, or stop/surrender before the last boss, and repeats
    until the remaining event quest wins (from ``questGetAll`` progress) or the
    ``--max-wins`` target are reached. It stops immediately when the win quest
    is already complete; the configured fallback target applies only when
    quest progress cannot be determined (``invasion_getInfo`` / ``questGetAll``
    read or parse failure, unknown event id, etc.).

    Returns:
        The ``InvasionResult`` returned by ``run_invasion`` or
        ``run_invasion_farm``.
    """
    from hw_genie.commands.invasion import (
        DEFAULT_BATTLE_DELAY_SECONDS,
        attach_auth_refresher,
        build_invasion_engine,
        run_invasion,
        run_invasion_farm,
    )

    attach_auth_refresher(client, account)
    resolved_chapter = int(chapter_id) if chapter_id else None
    effective_battle_delay = (
        DEFAULT_BATTLE_DELAY_SECONDS
        if battle_delay is None
        else float(battle_delay)
    )
    headers = getattr(client, "headers", {}) or {}
    battle_engine = None
    if not dry_run:
        battle_engine = build_invasion_engine(
            dict(headers),
            engine_mode=engine,
            auth_server_url=auth_server_url,
            account_alias=account,
            client=client,
        )
    if farm:
        return run_invasion_farm(
            client,
            dry_run=dry_run,
            chapter_id=resolved_chapter,
            engine=battle_engine,
            account_alias=account,
            stop_before_last=stop_before_last,
            surrender_before_last=surrender_before_last,
            max_wins=max_wins,
            battle_delay=effective_battle_delay,
        )
    return run_invasion(
        client,
        dry_run=dry_run,
        chapter_id=resolved_chapter,
        engine=battle_engine,
        account_alias=account,
        stop_before_last=stop_before_last,
        surrender_before_last=surrender_before_last,
        battle_delay=effective_battle_delay,
    )


def challenge_routine(
    user_id: str | None = None,
    challenge_type: str | None = None,
    wait_seconds: float = 10.0,
    dry_run: bool = False,
) -> Callable[[HWClient, str], object]:
    """Build a routine that sends + battles one challenge per account.

    Each account uses ``challenge_defaults`` unless ``user_id`` / ``challenge_type``
    are given (shared override for every account). The sender-side flow is used:
    send a 1-unit target challenge, then battle it on the same account.

    Returns:
        A routine whose per-account result is ``ChallengeRunResult``.
    """
    from hw_genie.commands.challenge import (
        ChallengeRunResult,
        resolve_challenge_target,
        run_challenge_self_battle,
    )

    def run(client: HWClient, account: str) -> object:
        target, resolved_type = resolve_challenge_target(account, user_id, challenge_type)
        battle = run_challenge_self_battle(
            client,
            account,
            target,
            challenge_type=resolved_type,
            dry_run=dry_run,
            wait_seconds=wait_seconds,
        )
        return ChallengeRunResult(
            peer_id=target,
            challenge_type=resolved_type,
            dry_run=dry_run,
            battle=battle,
        )

    return run


def arena_watch_routine(
    client: HWClient,
    account: str,
    *,
    team_name: str | None = None,
    target_heroes: list[int] | None = None,
    interval: int = 60,
    max_polls: int | None = None,
    once: bool = False,
    execute: bool = False,
    capture: bool = False,
) -> dict:
    """Watch this account's saved Arena candidates for one out-of-band attack.

    Thin wrapper over :func:`hw_genie.commands.arena.run_multi_arena_watch`.
    ``execute=False`` is a dry-run (no ``arenaAttack``). ``capture=True``
    captures and saves the candidates once before the watch starts; polling
    never re-fetches. ``team_name=None`` resolves per account (stored default
    preset, else the only preset). A setup error (missing preset/snapshot, no
    usable candidate) becomes the account's ``error`` row instead of raising,
    so one account never stops the others.
    """
    from hw_genie.commands.arena import run_multi_arena_watch

    try:
        return run_multi_arena_watch(
            client,
            account,
            team_name=team_name,
            target_heroes=target_heroes,
            interval=interval,
            max_polls=max_polls,
            once=once,
            execute=execute,
            capture=capture,
        )
    except Exception as exc:  # noqa: BLE001 - one account's error must not stop the run
        message = str(exc).strip().splitlines()
        text = message[0] if message else type(exc).__name__
        return {
            "account": account,
            "state": "error",
            "target_user_id": None,
            "target_place": None,
            "gap": None,
            "win": None,
            "dry_run": not execute,
            "message": text,
            "error": text,
        }


def web_gift_status_routine(client: HWClient, account: str) -> object:
    """Read pending Web Gift links for one account (no game API call)."""
    from hw_genie.commands.web_gifts import build_status_result
    from hw_genie.core.client import resolve_registered_account

    return build_status_result(resolve_registered_account(account))


setattr(web_gift_status_routine, "requires_session", False)


def web_gift_claim_routine(
    dry_run: bool = False,
) -> Callable[[HWClient, str], object]:
    """Claim pending Web Gift links for one account via direct RPCs."""
    from hw_genie.commands.web_gifts import run_web_gift_claim
    from hw_genie.core.client import resolve_registered_account

    def run(client: HWClient, account: str) -> object:
        return run_web_gift_claim(
            client,
            account_alias=resolve_registered_account(account),
            dry_run=dry_run,
        )

    if dry_run:
        setattr(run, "requires_session", False)
    return run


def full_routine(
    client: HWClient, account: str, item_max_iterations: int = 9999
) -> DailyRunResult | None:
    """Run the full routine (all default hero missions + item raid + shop + quests)."""
    from hw_genie.commands.hero_raid import DEFAULT_HERO_MISSION_IDS
    from hw_genie.commands.hero_shopping import TARGET_SHOP_IDS

    return _run_daily_pipeline(
        client,
        account,
        item_max_iterations,
        hero_mission_ids=DEFAULT_HERO_MISSION_IDS,
        hero_allow_recovery=True,
        hero_shop_ids=TARGET_SHOP_IDS,
    )


def _mark_prefix_output(routine: Callable[..., object]) -> None:
    """Mark ``routine`` so ``run_all_accounts`` prefixes its worker output."""
    setattr(routine, "prefix_output", True)


_mark_prefix_output(daily_routine)
_mark_prefix_output(full_routine)


def _prefix_output_enabled(routine: Callable[..., object]) -> bool:
    """True when ``routine`` or a wrapped/partial target requests prefixes."""
    seen: set[int] = set()
    current: Any = routine
    while True:
        if getattr(current, "prefix_output", False):
            return True
        marker = id(current)
        if marker in seen:
            return False
        seen.add(marker)
        if isinstance(current, functools.partial):
            current = current.func
            continue
        wrapped = getattr(current, "__wrapped__", None)
        if wrapped is not None:
            current = wrapped
            continue
        return False


def battle_import_routine(
    client: HWClient,
    account: str,
    *,
    types: tuple[str, ...] = ("arena", "grand"),
    limit: int = 20,
) -> "ImportStats":
    """Import the account's latest battle replays into the corpus.

    One ``battleGetByType`` pass per requested type. Safe to run repeatedly:
    duplicate replay ids are skipped. A fetch (API) failure for one type is
    recorded in the returned stats (``errors``) while the remaining types
    still run, so a partial outage does not throw away the replays already
    imported. ``RuntimeError`` is raised only when every requested type
    failed (nothing was imported). Used by ``multi battle``, whose prune gate
    counts partial successes too.
    """
    from hw_genie.commands.battle import validate_battle_limit
    from hw_genie.core.battle_log import (
        ImportStats,
        import_battles,
        parse_battle_get_response,
    )
    from hw_genie.core.client import ResponseStatus

    limit = validate_battle_limit(limit)
    total = ImportStats()
    failures: list[str] = []
    succeeded = 0
    for battle_type in types:
        res = client.battle_get_by_type(battle_type, limit=limit)
        client.sleep()
        if not res.is_success:
            # Same status guard as commands.battle._payload: the status is a
            # ResponseStatus on real responses and a plain string in fakes.
            status = (
                res.status.value
                if isinstance(res.status, ResponseStatus)
                else str(res.status)
            )
            failures.append(f"{battle_type}: {res.error_name or status}")
            continue
        succeeded += 1
        errs: list[str] = []
        parsed = parse_battle_get_response(
            res.detail, battle_type, on_error=errs.append
        )
        result = import_battles(
            account,
            parsed,
            source="api_import",
            engine="game-server",
        )
        if errs:
            result.merge(ImportStats(skipped=len(errs), errors=errs))
        total.merge(result)
    if failures:
        total.errors.extend(f"fetch {failure}" for failure in failures)
        if succeeded == 0:
            # No type succeeded, so nothing was fetched at all: report that
            # plainly instead of a misleading "imported N battle(s)" (N is
            # always 0 and there is no "remaining type" that imported them).
            raise RuntimeError(
                f"no replay could be imported: fetching replays failed for "
                f"{len(failures)} of {len(types)} requested type(s) "
                f"({'; '.join(failures)}). If the session expired, re-sync it "
                "via auth-server/curl, then retry."
            )
    return total


def _probe_host_label(auth_server_url: str) -> str:
    """Host[:port] of ``auth_server_url`` without path/query (for warnings)."""
    try:
        parsed = urllib.parse.urlparse(auth_server_url or "")
        if parsed.hostname:
            port = f":{parsed.port}" if parsed.port else ""
            return f"{parsed.hostname}{port}"
    except Exception:  # pragma: no cover - defensive
        pass
    fallback = (auth_server_url or "").split("?", 1)[0].split("#", 1)[0].strip().rstrip("/")
    if not fallback:
        return "auth-server"
    try:
        reparsed = urllib.parse.urlparse(
            fallback if "://" in fallback else f"http://{fallback}"
        )
        if reparsed.hostname:
            try:
                port = f":{reparsed.port}" if reparsed.port else ""
            except ValueError:  # pragma: no cover - defensive (out-of-range port)
                port = ""
            return f"{reparsed.hostname}{port}"
    except Exception:  # pragma: no cover - defensive
        pass
    if "://" in fallback:
        fallback = fallback.split("://", 1)[1]
    if "@" in fallback:  # strip userinfo like _probe_health_url rebuilds netloc
        fallback = fallback.rsplit("@", 1)[1]
    return fallback.split("/", 1)[0].strip() or "auth-server"


def _probe_health_url(auth_server_url: str) -> str:
    """Build the ``/health`` probe URL from ``auth_server_url``.

    Only scheme + host[:port] + path survive: any query/fragment (which
    may carry secrets such as ``?token=...``) is dropped, and userinfo is
    stripped by rebuilding the netloc from hostname/port. A path that
    already ends in ``/health`` is kept as-is (no doubling).
    """
    base = (auth_server_url or "").strip()
    if not base:
        return "/health"
    try:
        parsed = urllib.parse.urlparse(base if "://" in base else f"http://{base}")
    except Exception:  # pragma: no cover - defensive
        parsed = None
    if parsed is None or not parsed.hostname:
        clean = base.split("?", 1)[0].split("#", 1)[0].rstrip("/")
        if clean.endswith("/health"):
            return clean
        return clean + "/health"
    try:
        port = f":{parsed.port}" if parsed.port else ""
    except ValueError:  # pragma: no cover - defensive (out-of-range port)
        port = ""
    path = (parsed.path or "").rstrip("/")
    health_path = path if path.endswith("/health") else path + "/health"
    return urllib.parse.urlunparse(
        (parsed.scheme or "http", f"{parsed.hostname}{port}", health_path, "", "", "")
    )


def _warn_if_bridge_unreachable(auth_server_url: str) -> None:
    """Probe the auth server once with a lightweight GET (warning only).

    Called once per :func:`toe_routine` factory invocation (i.e. once per
    ``multi toe`` run, not per account/worker) when the hybrid engine is
    selected. Runs synchronously with a 2s timeout *before* workers/signal
    handlers start, so worst case it delays startup by ~2s; it never aborts
    the run — any failure only prints a warning and hybrid battles still
    start, falling back to estimate-only per attempt if the bridge is down.
    ``/health`` proves connectivity only (the server is reachable), not that
    a userscript job will succeed. An HTTP error response still proves the
    server is up, so only connection-level failures warn. The warning names
    the exception *type* (not its full text, which may embed URLs/queries).
    """
    url = _probe_health_url(auth_server_url)
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=2):
            return
    except Exception as exc:  # noqa: BLE001 - probe must never abort the run
        try:
            if isinstance(exc, urllib.error.HTTPError):
                return
        except Exception:  # pragma: no cover - defensive
            pass
        try:
            print(
                "⚠️  auth-server unreachable at "
                f"{_probe_host_label(auth_server_url)} ({type(exc).__name__}). "
                "Hybrid battles will fall back to estimate-only per attempt; "
                "ensure `hw-genie auth-server` is running and the browser has "
                "the game open with the userscript active.",
                flush=True,
            )
        except Exception:  # pragma: no cover - defensive
            pass


def toe_routine(
    engine: str = "hybrid",
    seeds_per_team: int = 10,
    threshold: int = 250,
    auth_server_url: str = DEFAULT_AUTH_SERVER_URL,
    max_total_attempts: int | None = None,
    end_on_loss: bool | None = None,
    bank_best_loss: bool = True,
    live_rounds: int = 1,
    progress: str = "verbose",
    probe_bridge: bool = True,
) -> Callable[[HWClient, str], object]:
    """Build a routine that clears the Titan Arena tier for any account.

    Runs :func:`hw_genie.commands.titan_arena.run_titan_arena_tier` with the
    saved-team-first rotation (``--titans`` omitted). ``engine`` selects the
    battle engine (``hybrid`` delegates offline sims to the userscript via the
    auth server for raid tiers, ``live`` drives real solo/wall battles in each
    account's game tab, ``playwright`` drives headless Chromium, ``estimate``
    only plans). Live requires the matching game tab to stay visible/rendered;
    it returns early on ``canRaid`` tiers with an instruction to clear the raid
    with ``--engine hybrid`` first. Per-account ``x-auth-user-id`` headers
    select the bridge job queue entry (the server enforces exact account
    matches for live jobs), so parallel runs behave like the other modes:
    ``--parallel`` wins, otherwise the ``HW_MAX_PARALLEL`` environment
    variable applies. Live runs also reload the userscript-refreshed session
    and retry once the game rotates ``x-auth-token``.
    Loss banking follows ``end_on_loss``: ``None`` (CLI default) banks every
    verified loss, ``False`` (``--no-end-on-loss``) abandons every
    non-improving loss (faster sweeps, ``--no-bank-best-loss`` also disables
    the improving-loss banking), ``True`` (``--end-on-loss``) banks them all.
    A pass with no wins keeps sweeping while any banked EndBattle raised a
    rival's attackScore (``earned`` > 0) and stops once a full pass makes no
    progress. After each account the bridge's per-job timing breakdown is
    printed (hybrid
    only, ``quiet`` suppresses).

    ``progress`` selects output compactness (``quiet``/``line``/``verbose``;
    unknown values fall back to ``verbose``). The live engine prints its
    per-battle progress unconditionally and ignores ``progress``. In ``line`` mode all workers
    share one :class:`ToeProgressDashboard` so per-account status lines
    stay lock-guarded without affecting API parallelism or result order.

    ``probe_bridge`` gates the one-shot startup ``/health`` probe (hybrid
    only): ``cmd_multi`` passes ``False`` and probes explicitly *after*
    preflight so an all-missing/empty run never blocks ~2s on a socket;
    direct callers keep the default ``True`` (probe once at build time).

    Returns:
        A routine whose result per account is the tier summary dict
        returned by ``run_titan_arena_tier``.
    """
    from hw_genie.battle.engine import get_default_engine
    from hw_genie.commands.titan_arena import report_bridge_timing, run_titan_arena_tier

    _mode = progress if isinstance(progress, str) and progress in ("quiet", "line", "verbose") else "verbose"
    _dashboard = ToeProgressDashboard() if _mode == "line" else None
    if engine in ("hybrid", "live") and probe_bridge:
        _warn_if_bridge_unreachable(auth_server_url)

    def run(client: HWClient, account: str) -> object:
        headers = getattr(client, "headers", {}) or {}
        if engine == "live":
            from hw_genie.commands.toe_live import run_live_tier

            user_id = str(get_header(headers, "x-auth-user-id"))
            return run_live_tier(
                client,
                auth_server_url=auth_server_url,
                user_id=user_id,
                threshold=threshold,
                max_team_attempts=max_total_attempts,
                rounds=live_rounds,
                account_alias=account,
            )
        if engine == "playwright":
            eng = get_default_engine(mode=engine, headers=dict(headers))
        elif engine != "estimate":
            user_id = str(get_header(headers, "x-auth-user-id"))
            eng = get_default_engine(
                mode=engine,
                auth_server_url=auth_server_url,
                user_id=user_id,
            )
        else:
            eng = get_default_engine(mode=engine)
        try:
            try:
                return run_titan_arena_tier(
                    client,
                    titans=None,
                    engine=eng,
                    attack_score_threshold=threshold,
                    seeds_per_team=seeds_per_team,
                    end_on_loss=end_on_loss,
                    bank_best_loss=bank_best_loss,
                    max_total_attempts=max_total_attempts,
                    account_label=account,
                    progress=_mode,
                    dashboard=_dashboard,
                )
            except TypeError:
                # Backward compat: older/stubbed run_titan_arena_tier without
                # progress/dashboard/bank_best_loss/end_on_loss kwargs (e.g. test
                # doubles). The retry intentionally omits the new kwargs so old
                # doubles keep working; the production path above already passes
                # them (with the current defaults: banking enabled).
                return run_titan_arena_tier(
                    client,
                    titans=None,
                    engine=eng,
                    attack_score_threshold=threshold,
                    seeds_per_team=seeds_per_team,
                    max_total_attempts=max_total_attempts,
                    account_label=account,
                )
        finally:
            report_bridge_timing(eng, account, _mode)

    run.dashboard = _dashboard  # type: ignore[attr-defined]
    # Live sweeps are long and idempotent (GetStatus + max-held scores), so a
    # mid-run token refresh can safely resume the tier instead of aborting.
    run.retry_on_auth = engine == "live"  # type: ignore[attr-defined]
    return run


def consumable_routine(
    lib_ids: list[int] | None = None,
    method_override: str | None = None,
    dry_run: bool = False,
) -> Callable[[HWClient, str], object]:
    """Build a routine that consumes the registered consumables for any account.

    ``CONSUMABLE_USE_TARGETS``（core/consumables.py のレジストリ）に登録された
    consumable を在庫全量消費する。対象・メソッドは実行時に ``--lib`` /
    ``--method`` で上書きできる。dry_run なら計画表示のみ。

    Returns:
        A routine whose result per account is the list of
        ``ConsumableUseResult`` returned by ``run_consumable_use``.
    """
    from hw_genie.commands.consumables import run_consumable_use

    def run(client: HWClient, account: str) -> object:
        return run_consumable_use(
            client,
            lib_ids=lib_ids,
            method_override=method_override,
            dry_run=dry_run,
            account_alias=account,
        )

    return run


def gift_up_routine(limit: int | None = None, dry_run: bool = False) -> Callable[[HWClient, str], object]:
    """Build a routine that maxes the element gift for any account.

    Wraps :func:`hw_genie.commands.element_gift.run_gift_up` with
    ``confirm=True`` (multi is non-interactive). The explicit ``--yes`` on the
    ``multi gift-up`` command is the safety gate instead of a stored
    ``enabled`` flag, because the gift level is server-side state and is
    re-read before every plan.

    Args:
        limit: Upgrade at most this many heroes per account.
        dry_run: Show the per-account plan without sending gift operations.

    Returns:
        A routine whose result per account is the ``GiftRunResult`` returned
        by ``run_gift_up``.
    """
    from hw_genie.commands.element_gift import run_gift_up

    def run(client: HWClient, account: str) -> object:
        return run_gift_up(
            client, account_alias=account, dry_run=dry_run, confirm=True, limit=limit
        )

    return run


def skill_up_routine(
    limit: int | None = None, dry_run: bool = False
) -> Callable[[HWClient, str], object]:
    """Build a routine that spends leftover skill points on unmaxed skills.

    Wraps :func:`hw_genie.commands.hero_skill.run_skill_up` with
    ``confirm=True`` (multi is non-interactive). ``multi skill-up`` requires
    ``--yes`` as the explicit write gate; skill points are re-read at run time
    and the purchase APIs are never called.
    """
    from hw_genie.commands.hero_skill import run_skill_up

    def run(client: HWClient, account: str) -> object:
        return run_skill_up(
            client,
            account_alias=account,
            dry_run=dry_run,
            confirm=True,
            limit=limit,
        )

    return run


def skill_up_watch_routine(
    limit: int | None = None,
    *,
    interval_minutes: int | None = None,
    max_runs: int | None = None,
) -> Callable[[HWClient, str], object]:
    """Build a routine that keeps spending skill points on an interval.

    Wraps :func:`hw_genie.commands.hero_skill.run_skill_up_watch`. Before each
    round the stored session headers are reloaded with ``fresh=True`` so a
    long-running watch follows ``x-auth-token`` rotation. Reload exceptions
    propagate to ``run_skill_up_watch``: ``HWAuthError`` ends the watch as
    ``session expired`` without retrying, and other exceptions are recorded
    as a failed round while the watch continues to the next round.
    """
    from hw_genie.commands.hero_skill import (
        SKILL_WATCH_DEFAULT_INTERVAL_MINUTES,
        run_skill_up_watch,
    )

    effective_interval = (
        SKILL_WATCH_DEFAULT_INTERVAL_MINUTES
        if interval_minutes is None
        else interval_minutes
    )

    def run(client: HWClient, account: str) -> object:
        def refresh_headers() -> dict[str, str] | None:
            return load_session_headers(account, fresh=True)

        return run_skill_up_watch(
            client,
            account_alias=account,
            limit=limit,
            interval_minutes=effective_interval,
            max_runs=max_runs,
            refresh_headers=refresh_headers,
        )

    return run


def gift_reset_routine(
    max_power: int | None = None, limit: int | None = None, dry_run: bool = False
) -> Callable[[HWClient, str], object]:
    """Build a routine that drops low-power heroes' gifts to refund the coins.

    ``max_power`` が None の場合は ``element_gift.DEFAULT_MAX_POWER``（10 万）を
    使う。drop は消費コインを全額返すので 1 体の失敗も資源を消費せず、他の体を
    続行できる（``multi gift-reset`` は実行時に ``--yes`` を要求する）。

    Returns:
        A routine whose result per account is the ``GiftRunResult`` returned
        by ``run_gift_reset``.
    """
    from hw_genie.commands.element_gift import DEFAULT_MAX_POWER, run_gift_reset

    threshold = DEFAULT_MAX_POWER if max_power is None else max_power

    def run(client: HWClient, account: str) -> object:
        return run_gift_reset(
            client,
            account_alias=account,
            dry_run=dry_run,
            confirm=True,
            max_power=threshold,
            limit=limit,
        )

    return run


def _status_cells(account: str, result: object) -> list[str] | None:
    """Return the column cells for one account, or None if status is unavailable."""
    from hw_genie.core.utils import format_number_with_suffix

    if not isinstance(result, DailyRunResult):
        return None
    status = result.status
    if not isinstance(status, PlayerStatus) or not status.is_valid:
        return None
    return [
        account,
        status.energy_text,
        str(status.arena_rank),
        str(status.grand_rank),
        format_number_with_suffix(status.gold),
        format_number_with_suffix(status.gems),
        f"{result.quests_succeeded}/{result.quests_failed}",
    ]


# Column headers (emoji-prefixed so each column is self-labeling and compact).
_SUMMARY_HEADERS = ["Account", "⚡️Energy", "🏆Arena", "👑GA", "💰Gold", "💎Gems", "Quest ✅/❌"]
_SUMMARY_COL_ACCOUNT = _SUMMARY_HEADERS.index("Account")
_SUMMARY_COL_ENERGY = _SUMMARY_HEADERS.index("⚡️Energy")
_SUMMARY_COL_ARENA = _SUMMARY_HEADERS.index("🏆Arena")
_SUMMARY_COL_GRAND = _SUMMARY_HEADERS.index("👑GA")
_SUMMARY_COL_QUEST = _SUMMARY_HEADERS.index("Quest ✅/❌")

# Display-width-aware padding shared with ``auth --list`` (utils.py). The old
# fixed emoji set (_WIDE_CHARS, all EAW-wide) is replaced by the East Asian
# Width classification, which additionally counts Japanese full-width as 2 and
# combining/format chars (VS16, ZWJ) as 0 instead of 1 — those aliases keep the
# renderer and its tests source-compatible.
_display_width = display_width
_pad = pad


def _energy_over_max(cell: str) -> bool:
    """True when an ``E / MAX`` energy cell shows energy above the cap."""
    m = re.match(r"(\d+)\s*/\s*(\d+)", cell)
    if m is None:
        return False
    return int(m.group(1)) > int(m.group(2))


def _cell_int(cell: str) -> int | None:
    """Parse an int cell; None for placeholder cells like ``-``."""
    try:
        return int(cell)
    except ValueError:
        return None


def _quest_cell_counts(cell: str) -> tuple[int, int] | None:
    """Parse a ``succeeded/failed`` quest cell; None when malformed."""
    ok_text, sep, fail_text = cell.partition("/")
    if not sep:
        return None
    ok_count = _cell_int(ok_text.strip())
    fail_count = _cell_int(fail_text.strip())
    if ok_count is None or fail_count is None:
        return None
    return ok_count, fail_count


def _cell_lines(cell: str) -> list[str]:
    """Split a table cell into physical lines (single-line cells stay as-is)."""
    return cell.split("\n")


def _cell_display_width(cell: str) -> int:
    """Widest physical line in a table cell (supports multi-line cells)."""
    return max((_display_width(line) for line in _cell_lines(cell)), default=0)


def _table_layout(
    headers: Sequence[str], rows: list[list[str]]
) -> tuple[list[int], int]:
    """Shared column layout: ``(widths, rule_width)`` for a table.

    Widths are display-width based (emoji double-width, combining chars 0).
    Multi-line cells size their column to the widest line. ``rule_width`` is
    the plain-text width of the header row, used to align separator lines
    with the table borders.
    """
    widths = [
        max([_display_width(headers[i]), *(_cell_display_width(r[i]) for r in rows)])
        for i in range(len(headers))
    ]
    plain_header = " | ".join(_pad(h, widths[i]) for i, h in enumerate(headers))
    return widths, _display_width(plain_header)


def _summary_table_layout(rows: list[list[str]]) -> tuple[list[int], int]:
    """Column layout for the player-status summary table."""
    return _table_layout(_SUMMARY_HEADERS, rows)


def _render_table(
    headers: Sequence[str],
    rows: list[list[str]],
    cell_styler: Callable[[int, str, str, bool], str] | None = None,
    *,
    row_styler: Callable[[int, int, str, str, bool], str] | None = None,
) -> str:
    """Render a display-width-aligned table with zebra striping.

    Multi-line cells are rendered one physical line at a time. ``cell_styler``
    is invoked per physical line as
    ``cell_styler(index, raw_line, padded_line, dim_row)``: ``raw_line`` is
    that line's text (not the full multi-line cell), ``padded_line`` is the
    line padded to the column width, and ``dim_row`` marks zebra-striped rows.
    When ``row_styler`` is given it is used instead and additionally receives
    ``row_index`` as its first argument. When both are ``None`` only zebra
    dimming is applied.
    """
    if not rows:
        return ""
    widths, rule_width = _table_layout(headers, rows)
    # 幅計算はプレーン文字列で行い、パディング後にスタイルを後付けする
    plain_header = " | ".join(_pad(h, widths[i]) for i, h in enumerate(headers))
    header_line = style(plain_header, bold=True, fg="cyan")
    body_lines = []
    for row_idx, row in enumerate(rows):
        # アカウント行のゼブラ: 偶数番目の行を全体 dim にして行を区切る
        dim_row = row_idx % 2 == 1
        cell_lines = [_cell_lines(cell) for cell in row]
        row_height = max((len(lines) for lines in cell_lines), default=1)
        for line_idx in range(row_height):
            cells = []
            for i, lines in enumerate(cell_lines):
                raw_line = lines[line_idx] if line_idx < len(lines) else ""
                padded = _pad(raw_line, widths[i])
                if row_styler is not None:
                    padded = row_styler(row_idx, i, raw_line, padded, dim_row)
                elif cell_styler is None:
                    padded = style(padded, dim=dim_row)
                else:
                    padded = cell_styler(i, raw_line, padded, dim_row)
                cells.append(padded)
            body_lines.append(" | ".join(cells))
    sep = style("=" * rule_width, dim=True)
    rule = style("-" * rule_width, dim=True)
    return "\n".join([sep, header_line, rule, *body_lines, sep])


def _player_cell_styler(i: int, cell: str, padded: str, dim: bool) -> str:
    """Cell styling for the player-status summary table."""
    if i == _SUMMARY_COL_ACCOUNT:
        return style(padded, bold=True, dim=dim)
    if i == _SUMMARY_COL_ENERGY:
        return (
            style(padded, fg="red")
            if _energy_over_max(cell)
            else style(padded, dim=dim)
        )
    if i in (_SUMMARY_COL_ARENA, _SUMMARY_COL_GRAND):
        color = rank_color(_cell_int(cell))
        # 色付きセルはゼブラでも dim しない（色を保つ）
        return style(padded, fg=color, dim=dim and not color)
    if i == _SUMMARY_COL_QUEST:
        counts = _quest_cell_counts(cell)
        if counts is not None:
            if counts[1] > 0:
                return style(padded, fg="red")
            if counts[0] > 0:
                return style(padded, fg="green")
    return style(padded, dim=dim)


def _render_summary_table(rows: list[list[str]]) -> str:
    """Render the per-account status table with widths derived from content."""
    return _render_table(_SUMMARY_HEADERS, rows, _player_cell_styler)


def summarize(results: Iterable[tuple[str, tuple[object | None, BaseException | None]]]) -> int:
    """Print a per-account status table to stdout and return failed count."""
    ok = 0
    failed: list[str] = []
    rows: list[list[str]] = []
    for account, (res, err) in results:
        if err is None:
            cells = _status_cells(account, res)
            if cells is not None:
                ok += 1
                rows.append(cells)
            else:
                failed.append(f"{account} (status unavailable)")
        else:
            failed.append(account)

    # テーブルと同じ幅で見出し・失敗一覧の罫線を引く（rows が無い場合は固定幅）
    width = _summary_table_layout(rows)[1] if rows else 48

    # Separator so the table stands out from the per-account progress logs.
    print("\n" + "=" * width)
    print("📊 --- Multi-account summary ---")
    if rows:
        print(_render_summary_table(rows))
    if failed:
        print("-" * width)
        print(f"❌ Failed ({len(failed)}): {', '.join(failed)}")
    print("=" * width)
    print(f"✅ {ok} account(s) completed, ❌ {len(failed)} failed.\n")
    return len(failed)


# Consumable use summary table (per-account consumed / skipped / failed).
_CONSUMABLE_HEADERS = ["Account", "✅ Consumed", "⏭️ Skipped", "❌ Failed"]


def _consumable_cell_styler(i: int, cell: str, padded: str, dim: bool) -> str:
    """Cell styling for the consumable use summary table."""
    if i == 0:
        return style(padded, bold=True, dim=dim)
    return style(padded, dim=dim)


def _render_consumable_table(rows: list[list[str]]) -> str:
    """Render the per-account consumable use summary table."""
    return _render_table(_CONSUMABLE_HEADERS, rows, _consumable_cell_styler)


def summarize_consumable(
    results: Iterable[tuple[str, tuple[object | None, BaseException | None]]],
    dry_run: bool = False,
) -> int:
    """Print a per-account consumable use table and return the failed count.

    Results come from routines built by :func:`consumable_routine`: per account
    a list of ``ConsumableUseResult`` (see ``run_consumable_use``). Accounts
    whose routine errored or whose results contain any ERROR/UNEXPECTED item
    count as failed; ``ok`` counts only accounts that consumed (or planned)
    without errors. With ``dry_run=True`` the footer says "planned" instead of
    "consumed" since nothing was executed.
    """
    from hw_genie.core.client import ResponseStatus

    ok = 0
    failed: list[str] = []
    rows: list[list[str]] = []
    for account, (res, err) in results:
        if err is None and isinstance(res, list):
            succeeded = sum(1 for r in res if r.status == ResponseStatus.SUCCESS)
            skipped = sum(1 for r in res if r.status == ResponseStatus.SKIPPED)
            errors = sum(
                1
                for r in res
                if r.status in (ResponseStatus.ERROR, ResponseStatus.UNEXPECTED)
            )
            rows.append([account, str(succeeded), str(skipped), str(errors)])
            if errors:
                failed.append(account)
            else:
                ok += 1
        elif err is None:
            failed.append(f"{account} (consumable result unavailable)")
        else:
            failed.append(account)

    width = _table_layout(_CONSUMABLE_HEADERS, rows)[1] if rows else 48

    print("\n" + "=" * width)
    print("📊 --- Multi consumable summary ---")
    if rows:
        print(_render_consumable_table(rows))
    if failed:
        print("-" * width)
        print(f"❌ Failed ({len(failed)}): {', '.join(failed)}")
    print("=" * width)
    verb = "planned" if dry_run else "consumed"
    print(f"✅ {ok} account(s) {verb}, ❌ {len(failed)} failed.\n")
    return len(failed)


_GIFT_HEADERS = ["Account", "✅ Done", "💰 Coins", "🪙 Left", "⏭️ Blocked", "❌ Failed", "ℹ️ Note"]


def _gift_cell_styler(i: int, cell: str, padded: str, dim: bool) -> str:
    """Cell styling for the element gift summary table."""
    if i == 0:
        return style(padded, bold=True, dim=dim)
    return style(padded, dim=dim)


def _render_gift_table(rows: list[list[str]]) -> str:
    """Render the per-account element gift summary table."""
    return _render_table(_GIFT_HEADERS, rows, _gift_cell_styler)


def summarize_gift(
    results: Iterable[tuple[str, tuple[object | None, BaseException | None]]],
    mode: str,
    dry_run: bool = False,
) -> int:
    """Print a per-account element gift table and return the failed count.

    Results come from routines built by :func:`gift_up_routine` /
    :func:`gift_reset_routine`: per account a ``GiftRunResult``. ``mode`` is
    the multi mode label (``"up"`` / ``"reset"``); it is required because it
    names the table and picks the verb (``maxed`` / ``reset``) — a neutral
    default would print a label no mode ever uses.
    "Coins" is the spent amount for ``up`` and the refunded amount for
    ``reset``; "Blocked" only counts the heroes ``up`` could not afford (reset
    has no such gate). Accounts whose routine errored, or whose result reports
    an error or any failed hero, count as failed. The account name comes from
    the ``results`` key (``GiftRunResult`` intentionally does not carry it).
    Reason strings go to the dedicated "Note" column (``GiftRunResult.details``
    last entry, else ``error``) so the "Failed" column stays a plain count —
    same column split as ``summarize_seers_game``'s Note column, and it keeps
    the table narrow.
    With ``dry_run`` the result holds the *plan* (planned heroes in Done,
    planned coins in Coins), mirroring ``multi consumable --dry-run``.
    """
    from hw_genie.commands.element_gift import GiftRunResult
    from hw_genie.core.utils import format_number_with_suffix

    ok = 0
    failed: list[str] = []
    rows: list[list[str]] = []
    for account, (res, err) in results:
        if err is None and isinstance(res, GiftRunResult):
            note = (res.details[-1] if res.details else res.error) or "-"
            rows.append(
                [
                    account,
                    str(res.changed),
                    format_number_with_suffix(res.coins),
                    format_number_with_suffix(res.balance) if res.balance is not None else "-",
                    str(res.blocked) if res.mode == "up" else "-",
                    str(res.failed),
                    note,
                ]
            )
            if res.is_failure:
                failed.append(account)
            else:
                ok += 1
        elif err is None:
            failed.append(f"{account} (gift result unavailable)")
        else:
            failed.append(account)

    width = _table_layout(_GIFT_HEADERS, rows)[1] if rows else 48

    print("\n" + "=" * width)
    print(f"📊 --- Multi gift {mode} summary ---")
    if rows:
        print(_render_gift_table(rows))
    if failed:
        print("-" * width)
        print(f"❌ Failed ({len(failed)}): {', '.join(failed)}")
    print("=" * width)
    verb = "planned" if dry_run else ("maxed" if mode == "up" else "reset")
    print(f"✅ {ok} account(s) {verb}, ❌ {len(failed)} failed.\n")
    return len(failed)


_SKILL_HEADERS = [
    "Account",
    "✅ Done",
    "🧩 Deficit",
    "🔮 Points",
    "💰 Gold",
    "❌ Failed",
    "ℹ️ Note",
]

#: Note 列の最大表示幅。超えた分は表下に全文を出す。
_SKILL_NOTE_MAX_WIDTH = 32

_SKILL_STATUS_COLORS = {
    "ok": "green",
    "partial": "yellow",
    "failed": "red",
}


def _skill_row_styler(
    statuses: Sequence[str],
) -> Callable[[int, int, str, str, bool], str]:
    """Row-aware styling: Account and Done carry the row status color."""

    def styler(row_idx: int, i: int, cell: str, padded: str, dim: bool) -> str:
        color = _SKILL_STATUS_COLORS.get(statuses[row_idx])
        if color is not None and i in (0, 1):
            return style(padded, bold=(i == 0), fg=color, dim=False)
        if i == 0:
            return style(padded, bold=True, dim=dim)
        return style(padded, dim=dim)

    return styler


def _render_skill_table(rows: list[list[str]], statuses: Sequence[str]) -> str:
    """Render the per-account hero skill summary table."""
    return _render_table(
        _SKILL_HEADERS, rows, row_styler=_skill_row_styler(statuses)
    )


def summarize_skill(
    results: Iterable[tuple[str, tuple[object | None, BaseException | None]]],
    dry_run: bool = False,
    *,
    allow_pending_interrupt: bool = False,
) -> int:
    """Print a per-account hero skill summary table and return failed count.

    ``Done`` shows the measured upgraded levels (the plan in dry-run),
    ``Deficit`` shows remaining level deficits including locked tiers as
    ``before -> after``, ``Points`` shows ``N/20`` points as ``before -> after``
    (``?`` for an unknown side such as a state-read or final re-read failure),
    and ``Gold`` shows measured spend (``?`` if unknown, ``-`` in dry-run).
    Accounts whose routine raised, whose result reports an error, or whose
    result has failed RPCs count as failed. When ``allow_pending_interrupt``
    is True (``multi skill-up --watch``), the runner's cooperative-cancel
    pending marker is counted as ok with note ``interrupted``. ``Account`` and
    ``Done`` are colored green (success), yellow (partial: some levels
    upgraded and the account failed), or red (failed). ``Note`` is truncated to
    :data:`_SKILL_NOTE_MAX_WIDTH` display columns; the full text is printed
    under the table when truncated.
    """
    from hw_genie.commands.hero_skill import SkillRunResult, format_skill_points
    from hw_genie.core.utils import format_number_with_suffix

    ok = 0
    failed: list[str] = []
    rows: list[list[str]] = []
    statuses: list[str] = []
    truncated_notes: list[tuple[str, str]] = []
    for account, (res, err) in results:
        if allow_pending_interrupt and _is_pending_interrupt_exc(err):
            ok += 1
            rows.append([account, "0", "-", "-", "-", "0", "interrupted"])
            statuses.append("ok")
        elif err is None and isinstance(res, SkillRunResult):
            raw_note = (
                (res.details[-1] if res.details else None)
                or res.error
                or res.stop_reason
                or res.summary
                or "-"
            )
            full_note = " ".join(str(raw_note).split()) or "-"
            note = truncate_display(full_note, _SKILL_NOTE_MAX_WIDTH)
            if note != full_note:
                truncated_notes.append((account, full_note))
            deficit_before = (
                "?" if res.deficit_before is None else str(res.deficit_before)
            )
            deficit_after = "?" if res.deficit_after is None else str(res.deficit_after)
            points_before = (
                "?" if res.points_before is None else format_skill_points(res.points_before)
            )
            points_after = (
                "?" if res.points_after is None else format_skill_points(res.points_after)
            )
            if dry_run:
                gold_cell = "-"
            elif res.gold_spent is not None:
                gold_cell = format_number_with_suffix(res.gold_spent)
            else:
                gold_cell = "?"
            rows.append(
                [
                    account,
                    str(res.upgrades),
                    f"{deficit_before} -> {deficit_after}",
                    f"{points_before} -> {points_after}",
                    gold_cell,
                    str(res.failed),
                    note,
                ]
            )
            if res.is_failure:
                failed.append(account)
                statuses.append("partial" if res.upgrades > 0 else "failed")
            else:
                ok += 1
                statuses.append("ok")
        elif err is None:
            failed.append(f"{account} (skill result unavailable)")
        else:
            failed.append(account)

    width = _table_layout(_SKILL_HEADERS, rows)[1] if rows else 48

    print("\n" + "=" * width)
    print("📊 --- Multi skill-up summary ---")
    if rows:
        print(_render_skill_table(rows, statuses))
    if truncated_notes:
        print("-" * width)
        for account, full_note in truncated_notes:
            print(f"ℹ️ {account}: {full_note}")
    if failed:
        print("-" * width)
        print(f"❌ Failed ({len(failed)}): {', '.join(failed)}")
    print("=" * width)
    verb = "planned" if dry_run else "upgraded"
    print(f"✅ {ok} account(s) {verb}, ❌ {len(failed)} failed.\n")
    return len(failed)


_QUEST_SUMMARY_HEADERS = ["Account", "✅ Completed", "⏭️ Skipped", "❌ Failed"]


def _quest_cell_styler(i: int, cell: str, padded: str, dim: bool) -> str:
    """Cell styling for the quest summary table."""
    if i == 0:
        return style(padded, bold=True, dim=dim)
    return style(padded, dim=dim)


def _render_quest_table(rows: list[list[str]]) -> str:
    """Render the per-account quest summary table."""
    return _render_table(_QUEST_SUMMARY_HEADERS, rows, _quest_cell_styler)


_BATTLE_HEADERS = ["Account", "Fetched", "New", "Dup", "Upgraded", "Errors"]


def _battle_cell_styler(i: int, cell: str, padded: str, dim: bool) -> str:
    """Cell styling for the battle import summary table."""
    if i == 0:
        return style(padded, bold=True, dim=dim)
    if i == len(_BATTLE_HEADERS) - 1 and cell not in ("0", ""):
        return style(padded, fg="red", dim=False)
    return style(padded, dim=dim)


# Reasons printed per account under the battle summary (the rest are only
# counted; ``--json``/the run log still carry every entry).
_BATTLE_WARNING_PREVIEW = 3


def _print_battle_warnings(errors: list[str], limit: int = _BATTLE_WARNING_PREVIEW) -> None:
    """Print the first ``limit`` warning reasons, then how many were hidden.

    Mirrors ``commands.battle._print_skips`` so the multi-account summary shows
    *why* an import was partial (unparseable replay, per-type fetch failure)
    instead of only a count.
    """
    for error in errors[:limit]:
        print(f"    ⚠️  {error}")
    hidden = len(errors) - limit
    if hidden > 0:
        print(f"    ℹ️  ... and {hidden} more warning(s)")


def summarize_battle(
    results: Iterable[tuple[str, tuple[object | None, BaseException | None]]],
) -> int:
    """Print a per-account battle import table and return the failed count.

    Only API/worker failures (``err`` set, or no ``ImportStats`` result) count
    as failed, matching the single-account commands: unparseable replays,
    per-battle import errors and *partial* per-type fetch failures (recorded
    in ``ImportStats.errors`` by ``battle_import_routine``) are warnings, not
    failures. Such accounts still count as imported, and their rows show the
    processed counts; the ``Errors`` column lists the warning count and the
    first few reasons are printed under the table so the cause is visible.
    """
    from hw_genie.core.battle_log import ImportStats

    ok = 0
    failed: list[str] = []
    warned: list[tuple[str, list[str]]] = []
    rows: list[list[str]] = []
    for account, (res, err) in results:
        if err is None and isinstance(res, ImportStats):
            rows.append(
                [
                    account,
                    str(res.total),
                    str(res.inserted),
                    str(res.duplicates),
                    str(res.upgraded),
                    str(len(res.errors)),
                ]
            )
            if res.errors:
                warned.append((account, [str(e) for e in res.errors]))
            ok += 1
        elif err is None:
            failed.append(f"{account} (battle result unavailable)")
        else:
            failed.append(account)

    width = _table_layout(_BATTLE_HEADERS, rows)[1] if rows else 48
    print("\n" + "=" * width)
    print("📊 --- Multi battle import summary ---")
    if rows:
        print(_render_table(_BATTLE_HEADERS, rows, _battle_cell_styler))
    if warned:
        print("-" * width)
        print(
            f"⚠️  Warnings ({len(warned)}): "
            + ", ".join(f"{account} ({len(errors)} warning(s))" for account, errors in warned)
        )
        for account, errors in warned:
            print(f"  {account}:")
            _print_battle_warnings(errors)
    if failed:
        print("-" * width)
        print(f"❌ Failed ({len(failed)}): {', '.join(failed)}")
    print("=" * width)
    print(f"✅ {ok} account(s) imported, ❌ {len(failed)} failed.\n")
    return len(failed)


def summarize_quests(
    results: Iterable[tuple[str, tuple[object | None, BaseException | None]]],
    dry_run: bool = False,
) -> int:
    """Print a per-account quest completion table and return the failed count.

    Results come from routines built by :func:`quests_routine`: per account a
    ``(succeeded, failed, skipped)`` triple (see ``run_quest_execute``).
    Accounts whose routine errored or reported any failed quest count as
    failed, mirroring ``quests --execute`` exiting non-zero on failure; ``ok``
    counts only accounts that completed without quest failures. ``skipped``
    are quests excluded because ``quest_defaults`` / ``quest_guild_defaults``
    disabled them. With ``dry_run=True`` the footer says "planned" instead of
    "completed" since nothing was executed.
    """
    ok = 0
    failed: list[str] = []
    rows: list[list[str]] = []
    for account, (res, err) in results:
        if err is None and isinstance(res, tuple) and len(res) == 3:
            succeeded, failures, skipped = res
            rows.append([account, str(len(succeeded)), str(len(skipped)), str(len(failures))])
            if failures:
                failed.append(account)
            else:
                ok += 1
        elif err is None:
            failed.append(f"{account} (quest result unavailable)")
        else:
            failed.append(account)

    # テーブルと同じ幅で見出し・失敗一覧の罫線を引く（rows が無い場合は固定幅）
    width = _table_layout(_QUEST_SUMMARY_HEADERS, rows)[1] if rows else 48

    # Separator so the table stands out from the per-account progress logs.
    print("\n" + "=" * width)
    print("📊 --- Multi-quest summary ---")
    if rows:
        print(_render_quest_table(rows))
    if failed:
        print("-" * width)
        print(f"❌ Failed ({len(failed)}): {', '.join(failed)}")
    print("=" * width)
    verb = "planned" if dry_run else "completed"
    print(f"✅ {ok} account(s) {verb}, ❌ {len(failed)} failed.\n")
    return len(failed)


# Asgard shop summary table (per-account bought / spent / remaining / gold buffs).
_ASGARD_HEADERS = ["Account", "✅ Bought", "💰 Spent", "🪙 Left", "💰 Gold", "⏭️ Skipped"]


def _asgard_cell_styler(i: int, cell: str, padded: str, dim: bool) -> str:
    """Cell styling for the Asgard shop summary table."""
    if i == 0:
        return style(padded, bold=True, dim=dim)
    return style(padded, dim=dim)


def _render_asgard_table(rows: list[list[str]]) -> str:
    """Render the per-account Asgard shop summary table."""
    return _render_table(_ASGARD_HEADERS, rows, _asgard_cell_styler)


def summarize_asgard_shop(
    results: Iterable[tuple[str, tuple[object | None, BaseException | None]]],
) -> int:
    """Print a per-account Asgard shop table and return the failed count.

    Results come from :func:`asgard_shop_routine`: per account an
    ``AsgardRunResult``. Accounts whose routine errored, whose shop fetch
    failed (``result.error`` set), or with any purchase error count as
    failed; accounts skipped because the shop is not a supported lineup
    (Osh / Maestro) are shown in the "Skipped" column and do not fail.
    The "Gold" column shows gold buff purchases as ``bought / spent``
    (spent formatted with a K/M/T suffix) when any occurred.
    """
    from hw_genie.commands.asgard_shop import AsgardRunResult
    from hw_genie.core.utils import format_number_with_suffix

    ok = 0
    failed: list[str] = []
    rows: list[list[str]] = []
    for account, (res, err) in results:
        if err is None and isinstance(res, AsgardRunResult) and res.error is None:
            gold_cell = (
                f"{res.gold_bought} / {format_number_with_suffix(res.gold_spent)}"
                if res.gold_bought
                else "-"
            )
            rows.append(
                [
                    account,
                    str(res.bought),
                    str(res.spent),
                    str(res.remaining),
                    gold_cell,
                    "⏭️" if res.skipped else "-",
                ]
            )
            if res.failed_count:
                failed.append(f"{account} ({res.failed_count} purchase error(s))")
            else:
                ok += 1
        elif err is None and isinstance(res, AsgardRunResult):
            failed.append(f"{account} (shop fetch failed: {res.error})")
        elif err is None:
            failed.append(f"{account} (asgard-shop result unavailable)")
        else:
            failed.append(account)

    width = _table_layout(_ASGARD_HEADERS, rows)[1] if rows else 48

    print("\n" + "=" * width)
    print("📊 --- Multi asgard-shop summary ---")
    if rows:
        print(_render_asgard_table(rows))
    if failed:
        print("-" * width)
        print(f"❌ Failed ({len(failed)}): {', '.join(failed)}")
    print("=" * width)
    print(f"✅ {ok} account(s) completed, ❌ {len(failed)} failed.\n")
    return len(failed)


# Asgard raid summary table (per-account boss / teams / run + account score / rewards).
_ASGARD_RAID_HEADERS = [
    "Account",
    "Boss",
    "✅ Teams",
    "💥 Damage",
    "📈 Score",
    "🎯 Attempts",
    "🎁 Reward",
    "ℹ️ Note",
]


def _asgard_raid_cell_styler(i: int, cell: str, padded: str, dim: bool) -> str:
    """Cell styling for the Asgard raid summary table."""
    if i == 0:
        return style(padded, bold=True, dim=dim)
    return style(padded, dim=dim)


def _render_asgard_raid_table(rows: list[list[str]]) -> str:
    """Render the per-account Asgard raid summary table."""
    return _render_table(_ASGARD_RAID_HEADERS, rows, _asgard_raid_cell_styler)


def summarize_asgard_raid(
    results: Iterable[tuple[str, tuple[object | None, BaseException | None]]],
    dry_run: bool = False,
) -> int:
    """Print a per-account Asgard raid table and return the failed count.

    A normal dry-run result is not a failure; pending-interrupt markers are
    handled as ok with note ``interrupted`` (below), while other exceptions
    and result-fetch errors still fail. Base Note: ``dry-run`` / ``dry-run; no teams registered``
    for dry-run, ``week not detected`` for empty non-dry-run teams with
    ``boss is None``, ``no teams registered`` for other empty teams, ``no
    attempts left`` for zero-attempt starts with an enabled no-attempts skip,
    or ``-``. ``res.error`` or failed teams replace it and mark the account
    failed; otherwise ok increments. Skip notes append with ``; `` in fixed
    order: skipped already used -> no attempts left -> disabled -> cancelled ->
    unknown reason. Enabled SKIPPED teams with ``is_cancelled`` (``cancelled``
    flag or ``skip_reason == cancelled``) go to cancelled unless their reason
    is disabled; disabled teams and the disabled reason count under disabled.
    Skip notes are omitted entirely for dry-run (either argument or
    ``res.dry_run``). ``no attempts left: slot N`` suppression applies only
    while the Note still represents a zero-attempt/cancelled suppression;
    failure replacement disables suppression. Pending-interrupt markers are ok
    with note ``interrupted`` (``dry-run; interrupted`` in dry-run); plain
    worker ``InterruptedError`` and other exceptions stay failed. Full rules:
    ``.agents/skills/asgard-raid/SKILL.md``.
    """
    from hw_genie.commands.asgard_raid import (
        BOSS_LABELS,
        KNOWN_SKIP_REASONS,
        REWARD_KIND_BOSS,
        REWARD_KIND_DAMAGE,
        REWARD_KIND_STANDING,
        REWARD_STANDING_CLAN,
        SKIP_REASON_ALREADY_USED,
        SKIP_REASON_CANCELLED,
        SKIP_REASON_DISABLED,
        SKIP_REASON_NO_ATTEMPTS,
        SKIP_REASON_UNKNOWN,
        AsgardRaidRunResult,
    )
    from hw_genie.core.client import ResponseStatus
    from hw_genie.core.utils import format_number_with_suffix

    ok = 0
    failed: list[str] = []
    rows: list[list[str]] = []
    for account, (res, err) in results:
        if err is not None:
            if _is_pending_interrupt_exc(err):
                ok += 1
                pending_note = "dry-run; interrupted" if dry_run else "interrupted"
                rows.append([account, "-", "0", "-", "-", "-", "-", pending_note])
                continue
            failed.append(account)
            note = str(err).splitlines()[0] if str(err) else type(err).__name__
            rows.append([account, "-", "0", "-", "-", "-", "-", note])
            continue
        if not isinstance(res, AsgardRaidRunResult):
            failed.append(f"{account} (asgard-raid result unavailable)")
            rows.append([account, "-", "0", "-", "-", "-", "-", "result unavailable"])
            continue
        label = BOSS_LABELS.get(res.boss or "", res.boss or "-")
        executed = sum(1 for team in res.teams if team.status == ResponseStatus.SUCCESS)
        attempts = "-"
        if res.attempts_before is not None:
            attempts = str(res.attempts_before)
            if res.attempts_after is not None:
                attempts = f"{res.attempts_before}->{res.attempts_after}"
        score = "-" if res.dry_run else format_number_with_suffix(res.damage_after)
        rewards = []
        if res.dry_run:
            if res.claim_targets.boss_levels:
                rewards.append(f"boss{len(res.claim_targets.boss_levels)}?")
            if res.claim_targets.damage_thresholds:
                rewards.append(f"dmg{len(res.claim_targets.damage_thresholds)}?")
        else:
            for reward in res.rewards:
                if reward.kind != REWARD_KIND_STANDING:
                    continue
                name = "clan" if reward.target == REWARD_STANDING_CLAN else "user"
                mark = "✓" if reward.status == ResponseStatus.SUCCESS else "⏭"
                rewards.append(f"{name}{mark}")
            for name, kind in (
                ("boss", REWARD_KIND_BOSS),
                ("dmg", REWARD_KIND_DAMAGE),
            ):
                items = [reward for reward in res.rewards if reward.kind == kind]
                if not items:
                    continue
                claimed = sum(
                    1 for reward in items if reward.status == ResponseStatus.SUCCESS
                )
                skipped = len(items) - claimed
                if claimed and skipped:
                    text = f"{name}{claimed}✓{skipped}⏭"
                elif claimed:
                    text = f"{name}{claimed}✓"
                else:
                    text = f"{name}{skipped}⏭"
                rewards.append(text)
        reward_cell = " ".join(rewards) or "-"
        note = "dry-run" if dry_run or res.dry_run else "-"
        if not res.teams:
            if res.boss is None and not (dry_run or res.dry_run):
                note = "week not detected"
            else:
                note = (
                    "dry-run; no teams registered"
                    if dry_run or res.dry_run
                    else "no teams registered"
                )
        has_cancelled_skip = any(
            team.status == ResponseStatus.SKIPPED and team.is_cancelled
            for team in res.teams
        )
        suppress_zero_attempt_notes = (
            res.attempts_before is not None
            and res.attempts_before <= 0
            and has_cancelled_skip
        )
        base_zero_attempts_note = (
            not res.dry_run
            and not dry_run
            and res.attempts_before is not None
            and res.attempts_before <= 0
            and not suppress_zero_attempt_notes
            and any(
                team.enabled
                and team.status == ResponseStatus.SKIPPED
                and team.skip_reason == SKIP_REASON_NO_ATTEMPTS
                for team in res.teams
            )
        )
        if base_zero_attempts_note:
            note = SKIP_REASON_NO_ATTEMPTS
        note_overridden_by_failure = False
        if res.error:
            note = res.error
            failed.append(f"{account} ({res.error})")
            note_overridden_by_failure = True
        elif res.failed_count:
            note = f"{res.failed_count} team(s) failed"
            failed.append(f"{account} ({res.failed_count} team(s) failed)")
            note_overridden_by_failure = True
        else:
            ok += 1
        suppress_no_attempts_skip = (
            base_zero_attempts_note or suppress_zero_attempt_notes
        ) and not note_overridden_by_failure
        skip_notes: list[str] = []
        skip_reasons: list[tuple[str, str]] = []
        if not (res.dry_run or dry_run):
            skip_reasons = [
                (
                    SKIP_REASON_ALREADY_USED,
                    f"skipped {SKIP_REASON_ALREADY_USED}",
                ),
                (SKIP_REASON_NO_ATTEMPTS, SKIP_REASON_NO_ATTEMPTS),
                (SKIP_REASON_DISABLED, SKIP_REASON_DISABLED),
                (SKIP_REASON_CANCELLED, SKIP_REASON_CANCELLED),
                (SKIP_REASON_UNKNOWN, SKIP_REASON_UNKNOWN),
            ]
        for reason, skip_label in skip_reasons:
            if reason == SKIP_REASON_UNKNOWN:
                skip_teams = [
                    team
                    for team in res.teams
                    if team.enabled
                    and team.status == ResponseStatus.SKIPPED
                    and not team.is_cancelled
                    and team.skip_reason not in KNOWN_SKIP_REASONS
                ]
            elif reason == SKIP_REASON_DISABLED:
                skip_teams = [
                    team
                    for team in res.teams
                    if team.status == ResponseStatus.SKIPPED
                    and (not team.enabled or team.skip_reason == reason)
                ]
            elif reason == SKIP_REASON_CANCELLED:
                skip_teams = [
                    team
                    for team in res.teams
                    if team.status == ResponseStatus.SKIPPED and team.is_cancelled
                ]
            else:
                skip_teams = [
                    team
                    for team in res.teams
                    if team.enabled
                    and team.status == ResponseStatus.SKIPPED
                    and not team.is_cancelled
                    and team.skip_reason == reason
                ]
            if not skip_teams:
                continue
            if reason == SKIP_REASON_NO_ATTEMPTS and suppress_no_attempts_skip:
                continue
            if reason == SKIP_REASON_ALREADY_USED and res.all_enabled_not_available:
                continue
            slots_text = ", ".join(f"slot {team.slot}" for team in skip_teams)
            skip_notes.append(f"{skip_label}: {slots_text}")
        if skip_notes:
            suffix = "; ".join(skip_notes)
            note = suffix if note == "-" else f"{note}; {suffix}"
        rows.append(
            [
                account,
                label,
                str(executed),
                format_number_with_suffix(res.total_damage),
                score,
                attempts,
                reward_cell,
                note,
            ]
        )

    width = _table_layout(_ASGARD_RAID_HEADERS, rows)[1] if rows else 48

    print("\n" + "=" * width)
    print("📊 --- Multi asgard-raid summary ---")
    if rows:
        print(_render_asgard_raid_table(rows))
    if failed:
        print("-" * width)
        print(f"❌ Failed ({len(failed)}): {', '.join(failed)}")
    print("=" * width)
    verb = "planned" if dry_run else "completed"
    print(f"✅ {ok} account(s) {verb}, ❌ {len(failed)} failed.\n")
    return len(failed)


# Seer's Game summary table (per-account games played / failed / note).
def _reward_note_lines(
    rewards: dict[str, int],
    *,
    per_line: int = 2,
    max_width: int = 60,
) -> list[str]:
    """Format reward totals as compact multi-line Note cell entries.

    Items are sorted deterministically and packed at most ``per_line`` per
    physical line. A line is also split before exceeding ``max_width`` display
    columns. A single item whose formatted text alone exceeds ``max_width`` is
    kept intact on its own physical line (never split mid-item), so the table
    column widens to at most that item's display width.
    """
    items = [
        f"{format_reward_key(key)} x{amount}"
        for key, amount in sorted(rewards.items())
    ]
    if not items:
        return []
    lines: list[str] = []
    current: list[str] = []
    current_prefix = "🎁 "
    for item in items:
        candidate = ", ".join([*current, item])
        candidate_line = f"{current_prefix}{candidate}"
        if current and (
            len(current) >= per_line or display_width(candidate_line) > max_width
        ):
            lines.append(f"{current_prefix}{', '.join(current)}")
            current_prefix = "   "
            current = [item]
        else:
            current.append(item)
    if current:
        lines.append(f"{current_prefix}{', '.join(current)}")
    return lines


def _format_reward_note(base: str | None, rewards: dict[str, int]) -> str:
    """Build a multi-line Note cell: base status/error line plus reward lines."""
    lines = [base] if base else []
    lines.extend(_reward_note_lines(rewards))
    return "\n".join(lines) if lines else "-"


_SEERS_HEADERS = ["Account", "🎮 Played", "❌ Failed", "ℹ️ Note"]


def _account_cell_styler(i: int, cell: str, padded: str, dim: bool) -> str:
    """Cell styling shared by summary tables whose first column is the account."""
    if i == 0:
        return style(padded, bold=True, dim=dim)
    return style(padded, dim=dim)


def _render_seers_table(rows: list[list[str]]) -> str:
    """Render the per-account Seer's Game summary table."""
    return _render_table(_SEERS_HEADERS, rows, _account_cell_styler)


def summarize_seers_game(
    results: Iterable[tuple[str, tuple[object | None, BaseException | None]]],
    dry_run: bool = False,
) -> int:
    """Print a per-account Seer's Game table and return the failed count.

    Results come from :func:`seers_game_routine`: per account a
    ``SeersGameResult``. Accounts whose routine errored, whose result is
    unavailable, or that failed any game (``games_failed``) count as failed.
    枯渇 (``NotEnough``) による停止は 0 ゲームでも正常扱いとし失敗に数えない
    （単体 ``seers-game`` の exit-0 規則と同一）。With ``dry_run=True`` the
    footer says "planned" instead of "completed" since nothing was played.
    """
    from hw_genie.commands.seers_game import SeersGameResult, is_clean_depletion

    ok = 0
    failed: list[str] = []
    rows: list[list[str]] = []
    totals: dict[str, int] = {}
    for account, (res, err) in results:
        if err is None and isinstance(res, SeersGameResult):
            note = _format_reward_note(res.last_error or res.last_state, res.rewards)
            for key, amount in res.rewards.items():
                totals[key] = totals.get(key, 0) + int(amount)
            rows.append(
                [account, str(res.games_played), str(res.games_failed), note]
            )
            if res.games_failed:
                failed.append(
                    f"{account} ({res.games_failed} game(s) failed)"
                )
            elif (
                res.games_played == 0
                and res.last_error
                and not is_clean_depletion(res.last_error)
            ):
                failed.append(f"{account} (failed: {res.last_error})")
            else:
                ok += 1
        elif err is None:
            failed.append(f"{account} (seers-game result unavailable)")
        else:
            failed.append(account)

    width = _table_layout(_SEERS_HEADERS, rows)[1] if rows else 48

    print("\n" + "=" * width)
    print("📊 --- Multi seers-game summary ---")
    if rows:
        print(_render_seers_table(rows))
    if totals:
        totals_str = ", ".join(
            f"{format_reward_key(key)} x{amount}"
            for key, amount in sorted(totals.items())
        )
        print(f"🎁 Total rewards: {totals_str}")
    if failed:
        print("-" * width)
        print(f"❌ Failed ({len(failed)}): {', '.join(failed)}")
    print("=" * width)
    verb = "planned" if dry_run else "completed"
    print(f"✅ {ok} account(s) {verb}, ❌ {len(failed)} failed.\n")
    return len(failed)


# Fate's Wish summary table (per-account spins / super games / failed / note).
_FATES_WISH_HEADERS = ["Account", "🎡 Spins", "🎁 Games", "❌ Failed", "ℹ️ Note"]


def _render_fates_wish_table(rows: list[list[str]]) -> str:
    """Render the per-account Fate's Wish summary table."""
    return _render_table(_FATES_WISH_HEADERS, rows, _account_cell_styler)


def summarize_fates_wish(
    results: Iterable[tuple[str, tuple[object | None, BaseException | None]]],
    dry_run: bool = False,
) -> int:
    """Print a per-account Fate's Wish table and return the failed count.

    Results come from :func:`fates_wish_routine`: per account a
    ``FatesWishResult``. Accounts whose routine errored, whose result is
    unavailable, or whose result reports an error / failed operation count
    as failed. Resource depletion (``NotEnough``) is a clean stop only for
    ``spin`` / ``startSuperGame`` and does not count as failed; ``chooseSuperGame``
    treats ``NotEnough`` as a failed operation. With ``dry_run=True`` the footer
    says "planned" instead of "completed" since nothing was spun or played.
    """
    from hw_genie.commands.fates_wish import FatesWishResult

    ok = 0
    failed: list[str] = []
    rows: list[list[str]] = []
    totals: dict[str, int] = {}
    for account, (res, err) in results:
        if err is not None:
            message = str(err).strip().splitlines()
            reason = message[0] if message else type(err).__name__
            rows.append([account, "-", "-", "-", reason])
            failed.append(f"{account} ({reason})")
            continue
        if not isinstance(res, FatesWishResult):
            reason = "fates-wish result unavailable"
            rows.append([account, "-", "-", "-", reason])
            failed.append(f"{account} ({reason})")
            continue
        note = _format_reward_note(
            res.error or res.last_error or res.event_state, res.rewards
        )
        for key, amount in res.rewards.items():
            totals[key] = totals.get(key, 0) + int(amount)
        rows.append(
            [
                account,
                str(res.spins),
                str(res.super_games),
                str(res.failed),
                note,
            ]
        )
        if res.is_failure:
            reason = res.error or (
                f"fates-wish failed: {res.last_error}"
                if res.last_error
                else f"{res.failed} operation(s) failed"
            )
            failed.append(f"{account} ({reason})")
        else:
            ok += 1

    width = _table_layout(_FATES_WISH_HEADERS, rows)[1] if rows else 48

    print("\n" + "=" * width)
    print("📊 --- Multi fates-wish summary ---")
    if rows:
        print(_render_fates_wish_table(rows))
    if totals:
        totals_str = ", ".join(
            f"{format_reward_key(key)} x{amount}"
            for key, amount in sorted(totals.items())
        )
        print(f"🎁 Total rewards: {totals_str}")
    if failed:
        print("-" * width)
        print(f"❌ Failed ({len(failed)}): {', '.join(failed)}")
    print("=" * width)
    verb = "planned" if dry_run else "completed"
    print(f"✅ {ok} account(s) {verb}, ❌ {len(failed)} failed.\n")
    return len(failed)


# Invasion summary table (per-account bosses / shop buys / refreshes / note).
_INVASION_HEADERS = ["Account", "🏆 Wins", "🛒 Buys", "🔄 Refresh", "ℹ️ Note"]


def _render_invasion_table(rows: list[list[str]]) -> str:
    """Render the per-account Invasion summary table."""
    return _render_table(_INVASION_HEADERS, rows, _account_cell_styler)


def summarize_invasion(
    results: Iterable[tuple[str, tuple[object | None, BaseException | None]]],
    dry_run: bool = False,
) -> int:
    """Print a per-account Invasion table and return the failed count.

    Results come from :func:`invasion_routine`: per account an
    ``InvasionResult``. Accounts whose routine errored, whose result is
    unavailable, or whose result reports a real error / failed operation count
    as failed. A cooperative user cancel (``InvasionResult.interrupted=True``
    or an interrupt exception) without real errors is shown in the
    ``⏸ Interrupted`` bucket and Note column as ``interrupted``, and is not
    counted as failed; partial wins/buys/cycles stay visible in the row and
    note. ``losses`` alone do not fail an account that later completes the
    chapter (``run_invasion`` sets ``error`` if it stops before clearing).
    """
    from hw_genie.commands.invasion import InvasionResult

    ok = 0
    interrupted: list[str] = []
    failed: list[str] = []
    rows: list[list[str]] = []
    totals: dict[str, int] = {}
    for account, (res, err) in results:
        if err is not None and _is_toe_interrupt_exc(err):
            rows.append([account, "-", "-", "-", "interrupted"])
            interrupted.append(account)
            continue
        if err is not None:
            message = str(err).strip().splitlines()
            reason = message[0] if message else type(err).__name__
            rows.append([account, "-", "-", "-", reason])
            failed.append(f"{account} ({reason})")
            continue
        if not isinstance(res, InvasionResult):
            reason = "invasion result unavailable"
            rows.append([account, "-", "-", "-", reason])
            failed.append(f"{account} ({reason})")
            continue
        if res.interrupted and not res.is_failure:
            if res.max_wins is not None:
                note_base: str | None = (
                    f"interrupted (farm {res.bosses_won}/{res.max_wins} wins "
                    f"in {res.cycles} cycle(s))"
                )
            else:
                note_base = "interrupted"
        elif (
            res.dry_run
            and res.max_wins is not None
            and res.dry_run_reentry
            and res.lives_exhausted
        ):
            note_base = "lives exhausted"
        elif (
            res.dry_run
            and res.max_wins is not None
            and res.dry_run_reentry
            and res.last_error
        ):
            note_base = res.last_error
        elif res.already_complete:
            note_base = "already complete"
        elif res.is_failure:
            note_base = res.error or res.last_error
        elif res.max_wins is not None and res.reached_max_wins:
            if res.max_wins == 0:
                note_base = "win quest already complete"
            else:
                note_base = (
                    f"farm {res.bosses_won}/{res.max_wins} wins "
                    f"in {res.cycles} cycle(s)"
                )
        elif res.surrendered:
            note_base = "surrendered before last"
        elif res.stopped_before_last:
            note_base = "stopped before last"
        elif res.lives_exhausted:
            note_base = "lives exhausted"
        elif res.team:
            note_base = "team " + ",".join(id_label("hero", tid) for tid in res.team)
        else:
            note_base = res.last_error
        note = _format_reward_note(note_base, res.rewards)
        for key, amount in res.rewards.items():
            totals[key] = totals.get(key, 0) + int(amount)
        rows.append(
            [
                account,
                str(res.bosses_won),
                str(res.items_bought),
                str(res.refreshes),
                note,
            ]
        )
        if res.is_failure:
            reason = res.error or (
                f"invasion failed: {res.last_error}"
                if res.last_error
                else f"{res.failed} operation(s) failed"
            )
            failed.append(f"{account} ({reason})")
        elif res.interrupted:
            interrupted.append(account)
        else:
            ok += 1

    width = _table_layout(_INVASION_HEADERS, rows)[1] if rows else 48

    print("\n" + "=" * width)
    print("📊 --- Multi invasion summary ---")
    if rows:
        print(_render_invasion_table(rows))
    if totals:
        totals_str = ", ".join(
            f"{format_reward_key(key)} x{amount}"
            for key, amount in sorted(totals.items())
        )
        print(f"🎁 Total rewards: {totals_str}")
    if interrupted:
        print(f"⏸ Interrupted ({len(interrupted)}): {', '.join(interrupted)}")
    if failed:
        print("-" * width)
        print(f"❌ Failed ({len(failed)}): {', '.join(failed)}")
    print("=" * width)
    verb = "planned" if dry_run else "completed"
    print(
        f"✅ {ok} account(s) {verb}, ⏸ {len(interrupted)} interrupted, "
        f"❌ {len(failed)} failed.\n"
    )
    return len(failed)


def summarize_power_tournament(
    results: Iterable[tuple[str, tuple[object | None, BaseException | None]]],
    dry_run: bool = False,
) -> int:
    """Print each account's Power Tournament block and return the failed count."""
    from hw_genie.commands.power_tournament import (
        PowerTournamentResult,
        format_reward_summary,
        render_power_tournament,
        reward_counts,
    )

    ok = 0
    failed: list[str] = []
    received_total = 0
    unreceived_total = 0
    claimable_total = 0
    counted = 0
    for account, (res, err) in results:
        if err is not None:
            print(f"\n❌ [{account}] Power Tournament: {err}")
            failed.append(account)
            continue
        if not isinstance(res, PowerTournamentResult):
            print(f"\n❌ [{account}] Power Tournament: result unavailable")
            failed.append(f"{account} (result unavailable)")
            continue

        render_power_tournament(res, dry_run=dry_run)
        received, unreceived, claimable = reward_counts(res, dry_run=dry_run)
        received_total += received
        unreceived_total += unreceived
        claimable_total += claimable
        if res.state is not None:
            counted += 1
        reasons: list[str] = []
        if res.error:
            reasons.append(res.error)
        if res.ranking_error:
            reasons.append(f"ranking: {res.ranking_error}")
        if res.failed_claims:
            reasons.append(f"{res.failed_claims} claim(s) failed")
        if reasons:
            failed.append(f"{account} ({'; '.join(reasons)})")
        else:
            ok += 1

    width = 60
    print("\n" + "=" * width)
    print("📊 --- Multi power-tournament summary ---")
    if counted:
        rewards = format_reward_summary(
            received_total,
            unreceived_total,
            claimable=claimable_total,
            dry_run=dry_run,
        )
        print(f"{Emojis.INFO}{rewards}")
    if failed:
        print("-" * width)
        print(f"❌ Failed ({len(failed)}): {', '.join(failed)}")
    print("=" * width)
    verb = "planned" if dry_run else "completed"
    print(f"✅ {ok} account(s) {verb}, ❌ {len(failed)} failed.\n")
    return len(failed)


_CHALLENGE_HEADERS = ["Account", "🎯 Peer", "⚔️ Result", "⭐ Stars", "ℹ️ Type"]


def summarize_challenge(
    results: Iterable[tuple[str, tuple[object | None, BaseException | None]]],
    dry_run: bool = False,
) -> int:
    """Print a per-account challenge summary and return the failed count.

    Results come from :func:`challenge_routine`: per account a
    ``ChallengeRunResult``. A LOSS still counts as completed (the battle ran);
    only routine errors, missing results, or a missing battle in a non-dry run
    are failures. With ``dry_run=True`` the footer says "planned".
    """
    from hw_genie.commands.challenge import ChallengeRunResult

    ok = 0
    failed: list[str] = []
    rows: list[list[str]] = []
    for account, (res, err) in results:
        if err is not None:
            message = str(err).strip().splitlines()
            note = message[0] if message else type(err).__name__
            rows.append([account, "-", "-", "-", note])
            failed.append(account)
            continue
        if not isinstance(res, ChallengeRunResult):
            rows.append([account, "-", "-", "-", "result unavailable"])
            failed.append(account)
            continue
        if res.dry_run:
            rows.append([account, res.peer_id, "planned", "-", res.challenge_type])
            ok += 1
            continue
        if res.battle is None:
            rows.append([account, res.peer_id, "-", "-", "battle result unavailable"])
            failed.append(account)
            continue
        rows.append(
            [
                account,
                res.peer_id,
                "WIN" if res.battle.win else "LOSS",
                str(res.battle.stars),
                res.challenge_type,
            ]
        )
        ok += 1

    width = _table_layout(_CHALLENGE_HEADERS, rows)[1] if rows else 52
    print("\n" + "=" * width)
    print("📊 --- Multi challenge summary ---")
    if rows:
        print(_render_table(_CHALLENGE_HEADERS, rows))
    if failed:
        print("-" * width)
        print(f"❌ Failed ({len(failed)}): {', '.join(failed)}")
    print("=" * width)
    verb = "planned" if dry_run else "completed"
    print(f"✅ {ok} account(s) {verb}, ❌ {len(failed)} failed.\n")
    return len(failed)


_ARENA_WATCH_HEADERS = ["Account", "State", "Target", "Rank", "Result"]


def _arena_watch_cell_styler(i: int, cell: str, padded: str, dim: bool) -> str:
    """Cell styling for the multi arena-watch summary table."""
    if i == 0:
        return style(padded, bold=True, dim=dim)
    if i == len(_ARENA_WATCH_HEADERS) - 1 and cell.startswith("error:"):
        return style(padded, fg="red", dim=False)
    return style(padded, dim=dim)


def summarize_arena_watch(
    results: Iterable[tuple[str, tuple[object | None, BaseException | None]]],
    dry_run: bool = False,
) -> int:
    """Print a per-account Arena watch table and return the failed count.

    Results come from :func:`arena_watch_routine`: per account a dict with
    ``state`` (``attacked`` / ``rejected`` / ``no-attack`` / ``dry-run``) or
    an ``error`` row. Only routine errors, a missing result, or an explicit
    ``error`` row count as failed: a server refusal (``rejected``), an
    out-of-band target that never appeared (``no-attack``), and a verified
    dry-run are not failures, matching ``arena target-watch``'s exit 0 paths.
    """
    ok = 0
    failed: list[str] = []
    rows: list[list[str]] = []
    for account, (res, err) in results:
        if err is not None:
            message_lines = str(err).strip().splitlines()
            note = message_lines[0] if message_lines else type(err).__name__
            rows.append([account, "error", "-", "-", f"error: {note}"])
            failed.append(account)
            continue
        if not isinstance(res, dict):
            rows.append(
                [account, "error", "-", "-", "error: arena-watch result unavailable"]
            )
            failed.append(account)
            continue
        state = str(res.get("state") or "error")
        target = res.get("target_user_id")
        rank = res.get("target_place")
        message = str(res.get("message") or "-")
        if state == "error" or res.get("error"):
            result_cell = f"error: {res.get('error') or message}"
            failed.append(account)
        elif state == "attacked":
            win = res.get("win")
            result_cell = "win=unknown" if win is None else f"win={win}"
            ok += 1
        else:
            result_cell = message
            ok += 1
        rows.append(
            [
                account,
                state,
                "-" if target is None else str(target),
                "-" if rank is None else str(rank),
                result_cell,
            ]
        )

    width = _table_layout(_ARENA_WATCH_HEADERS, rows)[1] if rows else 48
    print("\n" + "=" * width)
    print("📊 --- Multi arena-watch summary ---")
    if rows:
        print(_render_table(_ARENA_WATCH_HEADERS, rows, _arena_watch_cell_styler))
    if failed:
        print("-" * width)
        print(f"❌ Failed ({len(failed)}): {', '.join(failed)}")
    print("=" * width)
    verb = "watched" if dry_run else "processed"
    print(f"✅ {ok} account(s) {verb}, ❌ {len(failed)} failed.\n")
    return len(failed)


_WEB_GIFT_HEADERS = ["Account", "Pending gifts", "Reward / note"]
_WEB_GIFT_CLAIM_HEADERS = ["Account", "Claimed", "Already", "Errors / note"]


def _summarize_web_gift_claims(
    results: Iterable[tuple[str, tuple[object | None, BaseException | None]]],
    *,
    dry_run: bool = False,
) -> int:
    from hw_genie.commands.web_gifts import (
        WebGiftClaimResult,
        sanitize_table_cell,
    )

    headers = (
        ["Account", "Planned gifts", "Errors / note"]
        if dry_run
        else _WEB_GIFT_CLAIM_HEADERS
    )
    ok = 0
    failed: list[str] = []
    rows: list[list[str]] = []
    for account, (res, err) in results:
        safe_account = sanitize_table_cell(account)
        if err is not None:
            message = str(err).strip().splitlines()
            note = message[0] if message else type(err).__name__
            note = strip_session_not_found_prefix(note, account)
            rows.append(
                [safe_account, *(["-"] * (len(headers) - 2)), sanitize_table_cell(note)]
            )
            failed.append(safe_account)
            continue
        if not isinstance(res, WebGiftClaimResult):
            rows.append(
                [safe_account, *(["-"] * (len(headers) - 2)), "result unavailable"]
            )
            failed.append(safe_account)
            continue
        errors = "; ".join(
            f"{item.gift_id}: {item.error or 'error'}"
            for item in res.items
            if item.status == "error"
        )
        note_parts = [part for part in (res.error, errors) if part]
        note = sanitize_table_cell("; ".join(note_parts)) if note_parts else "-"
        if dry_run:
            planned = " ".join(
                sanitize_table_cell(item.gift_id)
                for item in res.items
                if item.status == "planned"
            )
            rows.append([safe_account, planned or "-", note])
        else:
            rows.append(
                [
                    safe_account,
                    str(res.claimed),
                    str(res.already),
                    note,
                ]
            )
        if res.error or res.failed:
            failed.append(safe_account)
        else:
            ok += 1

    width = _table_layout(headers, rows)[1] if rows else 48
    print("\n" + "=" * width)
    print(
        "📊 --- Multi web-gift claim summary"
        + (" (dry-run)" if dry_run else "")
        + " ---"
    )
    if rows:
        print(_render_table(headers, rows))
    if failed:
        print("-" * width)
        print(f"❌ Failed ({len(failed)}): {', '.join(failed)}")
    print("=" * width)
    verb = "planned" if dry_run else "succeeded"
    print(f"✅ {ok} account(s) {verb}, ❌ {len(failed)} failed.\n")
    return len(failed)


def summarize_web_gifts(
    results: Iterable[tuple[str, tuple[object | None, BaseException | None]]],
    *,
    claim: bool = False,
    dry_run: bool = False,
) -> int:
    """Print a per-account Web Gift summary and return the failed count."""
    if claim:
        return _summarize_web_gift_claims(results, dry_run=dry_run)
    from hw_genie.commands.web_gifts import (
        WebGiftStatusResult,
        gift_row_cells,
        sanitize_table_cell,
    )
    from hw_genie.core.web_gifts import format_reward, utcnow_naive

    now = utcnow_naive()
    ok = 0
    failed: list[str] = []
    rows: list[list[str]] = []
    for account, (res, err) in results:
        safe_account = sanitize_table_cell(account)
        if err is not None:
            message = str(err).strip().splitlines()
            note = message[0] if message else type(err).__name__
            note = strip_session_not_found_prefix(note, account)
            rows.append([safe_account, "error", sanitize_table_cell(note)])
            failed.append(safe_account)
            continue
        if not isinstance(res, WebGiftStatusResult):
            rows.append([safe_account, "error", "result unavailable"])
            failed.append(safe_account)
            continue
        if res.error:
            rows.append(
                [safe_account, "error", sanitize_table_cell(res.error)]
            )
            failed.append(safe_account)
            continue
        if not res.gifts:
            rows.append([safe_account, "0", "-"])
        else:
            lines = []
            for gift in res.gifts:
                row = gift_row_cells(gift, now)
                lines.append(
                    sanitize_table_cell(f"{row['gift_id']} ({row['remaining']})")
                )
            rewards = sanitize_table_cell(
                "; ".join(format_reward(g.reward) for g in res.gifts)
            )
            rows.append([safe_account, " ".join(lines), rewards])
        ok += 1

    width = _table_layout(_WEB_GIFT_HEADERS, rows)[1] if rows else 48
    print("\n" + "=" * width)
    print("📊 --- Multi web-gift status summary ---")
    if rows:
        print(_render_table(_WEB_GIFT_HEADERS, rows))
    if failed:
        print("-" * width)
        print(f"❌ Failed ({len(failed)}): {', '.join(failed)}")
    print("=" * width)
    print(f"✅ {ok} account(s) checked, ❌ {len(failed)} failed.\n")
    return len(failed)


def _is_toe_interrupt_exc(err: BaseException | None) -> bool:
    """True when ``err`` is a cooperative user cancel (not a real failure)."""
    if err is None:
        return False
    if isinstance(err, (InterruptedError, KeyboardInterrupt)):
        return True
    try:
        return "interrupted by user" in str(err).lower()
    except Exception:  # pragma: no cover - defensive
        return False


def _is_pending_interrupt_exc(err: BaseException | None) -> bool:
    """True only for the runner's dedicated pending-interrupt marker."""
    return isinstance(err, _PendingInterruptError)


def _is_toe_interrupt_entry(entry: object) -> bool:
    """True for the ``interrupted by user`` marker in a tier ``errors`` list."""
    if isinstance(entry, dict):
        if entry.get("stage") == "interrupted":
            return True
        try:
            return "interrupted by user" in str(entry.get("message", "")).lower()
        except Exception:  # pragma: no cover - defensive
            return False
    try:
        return "interrupted by user" in str(entry).lower()
    except Exception:  # pragma: no cover - defensive
        return False


def _toe_real_errors(errors: Iterable[Any] | None) -> list[Any]:
    """Return ``errors`` without the cooperative-interrupt marker entries."""
    if not isinstance(errors, list):
        return list(errors) if errors else []
    return [e for e in errors if not _is_toe_interrupt_entry(e)]


def summarize_toe(
    results: Iterable[tuple[str, tuple[object | None, BaseException | None]]],
) -> int:
    """Print a per-account Titan Arena table and return the failed count.

    Results come from :func:`toe_routine`: per account the tier summary
    dict from ``run_titan_arena_tier``. Accounts land in three buckets:

    * ``ok`` — completed (wins / cleared tier / idle with nothing to do);
    * ``interrupted`` — stopped by a cooperative user cancel
      (``InterruptedError`` entry or ``interrupted=True`` summary without
      real ``errors``); shown with an explicit ``interrupted`` marker,
      never counted as failed;
    * ``failed`` — routine errored (other than a cooperative cancel), the
      summary carries real ``errors``, or rivals were attempted but none
      was won and the tier did not complete.

    A non-fatal ``⚠️ Raid errors (N)`` footer lists accounts whose raid
    API/payload failed but whose per-rival fallback continued; those accounts
    stay in the ``ok``/``interrupted``/``failed`` buckets above.

    The interrupt marker itself in ``errors`` never fails the account;
    only real bridge/API errors do. A summary with ``remaining_rivals
    == 0`` means fully cleared and counts as ok even without
    wins/completion flags; an empty ``rival_results`` with no errors is
    idle (nothing to do) and also counts as ok so cleared accounts don't
    page every cron run. Columns show wins / attempted rivals / completed
    flag / final tier / remaining rivals / daily reward. A cooperative
    cancel arrives as an ``interrupted=True`` summary dict (the runner waits
    for the running worker after Ctrl+C), so wins/attempted/tier/remaining
    stay visible; a bare ``InterruptedError`` without a summary keeps ``-``
    placeholders. The ``⏸ Interrupted`` line is the explicit
    marker. The footer keeps
    the legacy ``account(s) completed`` substring (``✅ N account(s)
    completed, ⏸ M interrupted, ❌ K failed``) so existing grep/monitors
    keep matching; only the middle ``interrupted`` segment is new.

    Returns:
        The number of *failed* accounts only (interrupted accounts are
        excluded), so the exit-code contract (``0`` = no real failure) is
        unchanged.
    """
    ok = 0
    interrupted: list[str] = []
    failed: list[str] = []
    raid_warn: list[str] = []
    rows: list[list[str]] = []
    for account, (res, err) in results:
        if err is not None and _is_toe_interrupt_exc(err):
            rows.append([account, "-", "-", "-", "-", "-"])
            interrupted.append(account)
            continue
        if err is None and isinstance(res, dict):
            wins = sum(1 for r in res.get("rival_results", []) if r.get("win"))
            total = len(res.get("rival_results", []))
            completed = "✅" if res.get("completed_tier") else "-"
            errors = res.get("errors", [])
            real_errors = _toe_real_errors(errors)
            raid_errors = res.get("raid_errors") or []
            if raid_errors:
                # Raid API/payload failures are surfaced, but a working
                # per-rival fallback must not fail the account.
                raid_warn.append(f"{account} ({len(raid_errors)})")
            tier = res.get("final_tier")
            remaining = res.get("remaining_rivals")
            rows.append([
                account,
                f"{wins}/{total}",
                completed,
                str(tier) if tier is not None else "-",
                str(remaining) if remaining is not None else "-",
                str(res.get("daily_reward") or "-"),
            ])
            if res.get("interrupted"):
                if real_errors:
                    failed.append(f"{account} ({len(real_errors)} error(s))")
                else:
                    interrupted.append(account)
            elif real_errors:
                failed.append(f"{account} ({len(real_errors)} error(s))")
            elif remaining == 0:
                # Fully cleared: nothing left to attack counts as complete,
                # even if no battle was won banked this run (e.g. raid-only
                # clears or a final no-target pass).
                ok += 1
            elif not res.get("rival_results") and not res.get("completed_tier"):
                ok += 1
            elif not wins and not res.get("completed_tier"):
                failed.append(f"{account} (no rival cleared)")
            else:
                ok += 1
        elif err is None:
            failed.append(f"{account} (toe result unavailable)")
        else:
            failed.append(account)

    headers = ["Account", "Won", "TierDone", "Tier", "Left", "Daily"]
    rule_width = 50
    if rows:
        widths = [
            max([_display_width(headers[i]), *(_display_width(r[i]) for r in rows)])
            for i in range(len(headers))
        ]
        plain_header = " | ".join(_pad(h, widths[i]) for i, h in enumerate(headers))
        rule_width = max(rule_width, _display_width(plain_header))
    rule = "=" * rule_width
    print("\n" + rule)
    print("📊 --- Multi toe summary ---")
    if rows:
        print(plain_header)
        for r in rows:
            print(" | ".join(_pad(c, widths[i]) for i, c in enumerate(r)))
    if interrupted:
        print(f"⏸ Interrupted ({len(interrupted)}): {', '.join(interrupted)}")
    if raid_warn:
        print(f"⚠️ Raid errors ({len(raid_warn)}): {', '.join(raid_warn)}")
    if failed:
        print(f"❌ Failed ({len(failed)}): {', '.join(failed)}")
    print(rule)
    print(f"✅ {ok} account(s) completed, ⏸ {len(interrupted)} interrupted, ❌ {len(failed)} failed.\n")
    return len(failed)


__all__ = [
    "list_account_aliases",
    "run_for_account",
    "run_all_accounts",
    "request_cancel",
    "is_cancelled",
    "set_quiet",
    "is_quiet",
    "wait_for_cancel",
    "reset_cancel",
    "ToeProgressDashboard",
    "sanitize_progress_log",
    "TOE_PROGRESS_THROTTLE_SECS",
    "multi_headers_ready",
    "preflight_multi_accounts",
    "_PendingInterruptError",
    "_is_pending_interrupt_exc",
    "_is_toe_interrupt_exc",
    "_is_toe_interrupt_entry",
    "_toe_real_errors",
    "daily_routine",
    "full_routine",
    "DailyRunResult",
    "battle_import_routine",
    "web_gift_status_routine",
    "web_gift_claim_routine",
    "quests_routine",
    "asgard_shop_routine",
    "asgard_raid_routine",
    "seers_game_routine",
    "fates_wish_routine",
    "invasion_routine",
    "consumable_routine",
    "gift_up_routine",
    "gift_reset_routine",
    "skill_up_routine",
    "skill_up_watch_routine",
    "arena_watch_routine",
    "toe_routine",
    "summarize_toe",
    "summarize_arena_watch",
    "summarize",
    "summarize_quests",
    "summarize_asgard_shop",
    "summarize_asgard_raid",
    "summarize_seers_game",
    "summarize_fates_wish",
    "summarize_invasion",
    "summarize_consumable",
    "summarize_web_gifts",
    "summarize_battle",
    "summarize_gift",
    "summarize_skill",
]
