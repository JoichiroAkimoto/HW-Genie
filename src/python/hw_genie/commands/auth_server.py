"""Auth server module for automatic authentication header capture.

Also hosts a tiny in-memory ToE / Invasion bridge job queue so the Python
CLI can request a ``progress/result`` from the userscript's in-page battle
engine over HTTP (Invasion sim jobs can carry an explicit ``configGetter``).
Routes: ``POST /toe/job``, ``GET /toe/next``, ``GET /toe/job/{id}``,
``POST /toe/job/{id}/result``. Web Gift links are served via
``GET /gifts/latest``, ``POST /gifts/result``, ``POST /gifts/observe``.
"""
from __future__ import annotations

import ipaddress
import logging
import os
import secrets
import threading
import time
import uuid
from collections.abc import Callable
from typing import Any

from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request as StarletteRequest
from starlette.responses import Response

from hw_genie.core.auth import update_session_with_headers
from hw_genie.core.client import (
    AccountAmbiguityError,
    AccountNotFoundError,
    resolve_registered_account,
)
from hw_genie.core.database import RunLog, ensure_env_loaded, init_db, mask_sensitive
from hw_genie.core.reload_schedule import build_reload_schedule
from hw_genie.core.run_log import get_run_log, list_run_logs
from hw_genie.core.session_manager import SessionManager
from hw_genie.core.web_gifts import (
    get_pending_gifts,
    record_claim,
    register_observed_gift,
    utcnow_naive,
    validate_gift_id,
    validate_gift_source,
    validate_gift_url,
)

logger = logging.getLogger(__name__)


# TODO(security): Future enhancements
# 1. Add configurable nonce TTL (currently nonce is single-use with no timeout)
# 2. Add token-based authentication as an alternative to nonce
#    - Generate a persistent API key that userscript includes in every request
#    - Token passed via environment variable or config file
# 3. Make CORS origins configurable via config file / environment variable
#    - Current: hardcoded origins below
#    - Future: HW_GENIE_AUTH_ALLOWED_ORIGINS env var or config file
# 4. Consider HTTPS/TLS option for non-localhost deployments


def _get_allowed_origins() -> list[str]:
    """Get allowed CORS origins from env var or defaults."""
    ensure_env_loaded()
    env_origins = os.environ.get("HW_GENIE_AUTH_ALLOWED_ORIGINS", "")
    if env_origins:
        return [o.strip() for o in env_origins.split(",") if o.strip()]
    return [
        "https://www.hero-wars.com",
        "https://heroes-wb.nextersglobal.com",
    ]


# 許可オリジンは create_app() / run_server() の起動時に _get_allowed_origins() で解決する（import 時には評価しない）。
REQUIRED_HEADER_KEYS = [
    "x-auth-application-id",
    "x-auth-network-ident",
    "x-auth-session-id",
    "x-auth-signature",
    "x-auth-token",
    "x-auth-user-id",
]


class AuthRequest(BaseModel):
    nonce: str
    headers: dict[str, str]
    account: str | None = None


class NonceResponse(BaseModel):
    nonce: str
    allowed_origins: list[str]


class AuthSuccessResponse(BaseModel):
    status: str
    player: dict
    reload_schedule: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# ToE / Invasion bridge job queue (in-memory). The Python CLI pushes a battle
# and waits for the userscript to compute the result via the in-page battle
# engine (``Game.BattlePresets`` / ``Game.BattleInstantPlay``).
# ---------------------------------------------------------------------------


class ToeJobStore:
    """Thread-safe in-memory FIFO for ToE / Invasion bridge jobs.

    For a real deployment this would be backed by the Turso DB; the in-memory
    implementation is enough to validate the round trip while the userscript
    is running in the same host.
    """

    def __init__(self, ttl_seconds: int = 300, in_flight_timeout_seconds: int = 60) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._ttl = ttl_seconds
        self._in_flight_timeout = in_flight_timeout_seconds

    def add(self, account: str, payload: dict[str, Any]) -> str:
        job_id = uuid.uuid4().hex
        kind = str(payload.get("kind") or "sim")
        with self._lock:
            job = {
                "id": job_id,
                "account": account,
                "kind": kind,
                "status": "pending",
                "result": None,
                "created_at": time.time(),
                "claimed_at": None,
                "claimed_by": None,
            }
            # Copy only the request fields the userscript needs. Never merge
            # the whole body: callers must not be able to set status/result/id/
            # claimed_by (which would let a POST fake a completed job).
            for key in ("battle", "action", "rivalId", "titans", "configGetter"):
                if key in payload:
                    job[key] = payload[key]
            job["kind"] = kind
            self._jobs[job_id] = job
        return job_id

    def get(self, job_id: str, account: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or job.get("account") != account:
                return None
            # Shallow copy under lock: FastAPI serializes after we release,
            # so a concurrent submit must not tear the live dict mid-encode.
            return dict(job)

    def _is_reclaimable(self, job: dict[str, Any], now: float) -> bool:
        """An in-flight job is reclaimable once its claim is older than the timeout."""
        claimed_at = job.get("claimed_at")
        if claimed_at is None:
            return True
        # A live job drives a real in-page battle (with reseed proofs) and can
        # legitimately take a couple of minutes, so it gets a much longer
        # in-flight window than an offline simulation job.
        timeout = 300.0 if job.get("kind") == "live" else self._in_flight_timeout
        try:
            return (now - float(claimed_at)) >= timeout
        except (TypeError, ValueError):
            return True

    def claim(self, account: str) -> dict[str, Any] | None:
        """Return the oldest pending job for ``account`` and mark it as in-flight.

        Jobs stuck in ``in-flight`` past ``in_flight_timeout_seconds`` (e.g. a
        tab closed mid-calc) are treated as pending again so the queue cannot
        wedge head-of-line.
        """
        now = time.time()
        with self._lock:
            if account:
                candidates = [j for j in self._jobs.values() if j.get("account") == account]
            else:
                # Fallback: no account known (userscript couldn't read Game yet) → oldest pending for any account.
                # Live jobs are excluded: they act on the page's logged-in account and must only run in that
                # account's own tab.
                candidates = [j for j in self._jobs.values() if j.get("kind") != "live"]
            pending = sorted(
                (
                    j
                    for j in candidates
                    if j.get("status") == "pending"
                    or (j.get("status") == "in_flight" and self._is_reclaimable(j, now))
                ),
                key=lambda j: j["created_at"],
            )
            if not pending:
                return None
            job = pending[0]
            if job.get("kind") == "live" and job.get("account") != account:
                return None
            job["status"] = "in_flight"
            job["claimed_at"] = now
            job["claimed_by"] = account
            # Shallow copy under lock (see get()): the caller serializes
            # outside the lock while submit() may mutate the live dict.
            return dict(job)

    def submit(self, job_id: str, account: str, result: dict[str, Any]) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return False
            # Done is terminal: reject late submits so a slow first claimant
            # can never clobber the reclaimer's result (no last-writer-wins).
            if job.get("status") == "done":
                return False
            # Account check, exactly as enforced here: live jobs require an
            # exact account match (they act on the page's logged-in game
            # state). Sim jobs accept any submit only when they were claimed
            # through the account-less fallback (``claimed_by == ""``, e.g.
            # the tab could not read its account yet); a sim job claimed for
            # a specific account rejects a foreign submit.
            if job.get("kind") == "live":
                if job.get("account") != account:
                    return False
            elif job.get("account") != account and job.get("claimed_by") != "":
                return False
            job["status"] = "done"
            job["result"] = result
            job["finished_at"] = time.time()
        return True

    def cleanup(self) -> int:
        """Drop jobs older than ``ttl_seconds`` regardless of status. Returns count dropped."""
        cutoff = time.time() - self._ttl
        with self._lock:
            stale = [jid for jid, j in self._jobs.items() if j.get("created_at", 0) < cutoff]
            for jid in stale:
                self._jobs.pop(jid, None)
        return len(stale)


def validate_auth_headers(headers: dict[str, str]) -> bool:
    """Check that all required x-auth-* headers are present."""
    return all(key in headers for key in REQUIRED_HEADER_KEYS)


class AuthServer:
    """Manages nonce generation and validation for auth requests."""

    def __init__(self) -> None:
        self.current_nonce: str | None = None
        self._generate_nonce()

    def _generate_nonce(self) -> str:
        self.current_nonce = secrets.token_hex(16)
        return self.current_nonce

    def generate_nonce(self) -> str:
        """Generate and return a new nonce."""
        return self._generate_nonce()

    def validate_nonce(self, nonce: str) -> bool:
        """Validate and consume a nonce. Returns True if valid."""
        if self.current_nonce and secrets.compare_digest(nonce, self.current_nonce):
            self.current_nonce = None  # Consume nonce
            return True
        return False


# Global server instance for nonce management
_auth_server = AuthServer()
_toe_jobs = ToeJobStore()


AUTO_BUY_TARGETS_KEY = "auto_buy_targets"
_MAX_AUTO_BUY_TARGETS = 200


def _validate_auto_buy_targets(value: Any) -> list[dict[str, str]]:
    """Validate (and normalize) an auto-buy target list from request/stored data.

    Extra keys on entries are dropped. The size cap applies to the
    deduplicated list.
    """
    if not isinstance(value, list):
        raise HTTPException(status_code=422, detail="targets must be a list")
    if len(value) > 1000:
        raise HTTPException(status_code=422, detail="too many targets")
    targets: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for entry in value:
        if not isinstance(entry, dict):
            raise HTTPException(status_code=422, detail="each target must be an object")
        shop_id = entry.get("shop_id")
        item_id = entry.get("item_id")
        if (
            not isinstance(shop_id, str)
            or not shop_id.strip()
            or len(shop_id.strip()) > 256
            or not isinstance(item_id, str)
            or not item_id.strip()
            or len(item_id.strip()) > 256
        ):
            raise HTTPException(
                status_code=422,
                detail="each target needs non-empty shop_id and item_id strings (max 256 chars)",
            )
        key = (shop_id.strip(), item_id.strip())
        if key in seen:
            continue
        seen.add(key)
        targets.append({"shop_id": key[0], "item_id": key[1]})
    if len(targets) > _MAX_AUTO_BUY_TARGETS:
        raise HTTPException(status_code=422, detail="too many targets")
    return targets


def _resolve_registered_account(account: Any, *, allow_player_ref: bool = False) -> str:
    """Map the shared registered-account resolver to HTTP 422/404/409.

    ``allow_player_ref=True`` (used by ``/gifts/*``) falls back to
    ``Account.player_id`` or a unique ``player_name`` when the input is not an
    alias; other endpoints resolve aliases only.
    """
    if not isinstance(account, str) or not account.strip():
        raise HTTPException(status_code=422, detail="account is required")
    try:
        return resolve_registered_account(account)
    except AccountAmbiguityError as exc:
        raise HTTPException(status_code=409, detail=f"ambiguous account: {account}") from exc
    except AccountNotFoundError as exc:
        if allow_player_ref:
            try:
                fallback = SessionManager.resolve_alias_by_player_ref(account)
            except AccountAmbiguityError as amb:
                raise HTTPException(
                    status_code=409, detail=f"ambiguous account: {account}"
                ) from amb
            if fallback is not None:
                return fallback
        raise HTTPException(status_code=404, detail=f"account not found: {account}") from exc


def _is_loopback_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped.is_loopback
    return addr.is_loopback


def _request_hostname(request: Request) -> str:
    raw = request.headers.get("host", "")
    if raw.startswith("["):
        end = raw.find("]")
        return raw[1:end].lower() if end != -1 else raw.lower()
    host = raw.rsplit(":", 1)[0] if raw.count(":") == 1 else raw
    return host.lower()


def _require_local_host(request: Request) -> None:
    """Reject non-local Host headers (DNS-rebinding guard for settings writes).

    The socket peer is not checked here: via Docker's published loopback port
    the peer is the bridge gateway, while the Host header still names the
    local endpoint the userscript was configured with.
    """
    if _request_hostname(request) not in ("127.0.0.1", "localhost", "::1"):
        raise HTTPException(
            status_code=403, detail="Local Host header only"
        )


def _require_loopback(request: Request) -> None:
    """Restrict the management UI to loopback clients (no auth on this server).

    Both the socket peer and the Host header must be loopback, so a
    DNS-rebinding page cannot reach the UI through a loopback-bound server.
    """
    client_host = request.client.host if request.client else ""
    if not _is_loopback_host(client_host) or _request_hostname(request) not in (
        "127.0.0.1",
        "localhost",
        "::1",
    ):
        raise HTTPException(
            status_code=403, detail="Management UI is available from loopback only"
        )


class _SuppressUiCorsMiddleware(BaseHTTPMiddleware):
    """Drop the game-origin CORS header from management UI responses."""

    async def dispatch(self, request: StarletteRequest, call_next: Any) -> Response:
        response = await call_next(request)
        if request.url.path == "/ui" or request.url.path.startswith("/api/ui/"):
            for header in ("access-control-allow-origin", "access-control-allow-credentials"):
                if header in response.headers:
                    del response.headers[header]
            response.headers["cache-control"] = "no-store"
            response.headers["x-content-type-options"] = "nosniff"
        return response


def _player_summary(data: Any) -> dict[str, Any] | None:
    """Player fields safe to show on the management UI (never headers)."""
    if not isinstance(data, dict):
        return None
    player = data.get("player")
    if player is not None and hasattr(player, "to_dict"):
        player = player.to_dict()
    if not isinstance(player, dict):
        return None
    return {
        key: player.get(key)
        for key in ("name", "level", "energy", "arena_rank", "grand_rank")
    }


def _run_log_summary(row: RunLog) -> dict[str, Any]:
    accounts = row.accounts if isinstance(row.accounts, list) else []
    ok = sum(1 for a in accounts if isinstance(a, dict) and a.get("ok"))
    return {
        "id": row.id,
        "started_at": row.started_at.isoformat() if row.started_at else None,
        "mode": row.mode,
        "status": row.status,
        "ok": ok,
        "total": len(accounts),
        "exit_code": row.exit_code,
        "hostname": row.hostname,
    }


_UI_HTML = """<!DOCTYPE html>
<html lang="ja">
<head><meta charset="utf-8"><title>HW-Genie 管理画面</title>
<style>
body { font-family: system-ui, sans-serif; margin: 2em; }
table { border-collapse: collapse; margin-bottom: 2em; }
th, td { border: 1px solid #999; padding: 4px 8px; }
tr[data-run-id] { cursor: pointer; }
pre { background: #111; color: #ddd; padding: 1em; white-space: pre-wrap; }
</style></head>
<body>
<h1>HW-Genie 管理画面（読み取り専用）</h1>
<p>アカウントと run_logs の閲覧用です。設定の変更はここからは行えません（CLI / DB を直接編集してください）。</p>
<h2>アカウント</h2>
<table id="accounts"><thead><tr><th>名前</th><th>レベル</th><th>エネルギー</th><th>Arena</th><th>Grand Arena</th></tr></thead><tbody></tbody></table>
<h2>実行履歴</h2>
<table id="run-logs"><thead><tr><th>ID</th><th>開始</th><th>モード</th><th>状態</th><th>成功</th><th>終了コード</th><th>環境</th></tr></thead><tbody></tbody></table>
<h2>ログ詳細</h2>
<p id="status"></p>
<pre id="log-detail">行をクリックするとログ全文が表示されます。</pre>
<script>
function cell(parent, text) {
  const td = document.createElement('td');
  td.textContent = text == null ? '-' : String(text);
  parent.appendChild(td);
}
async function fetchJson(url) {
  const res = await fetch(url);
  if (!res.ok) throw new Error(url + ': HTTP ' + res.status);
  return res.json();
}
async function loadAccounts() {
  const rows = await fetchJson('/api/ui/accounts');
  const tbody = document.querySelector('#accounts tbody');
  for (const a of rows) {
    const tr = document.createElement('tr');
    const p = a.player || {};
    cell(tr, a.name); cell(tr, p.level); cell(tr, p.energy);
    cell(tr, p.arena_rank); cell(tr, p.grand_rank);
    tbody.appendChild(tr);
  }
}
async function loadRunLogs() {
  const rows = await fetchJson('/api/ui/run-logs?limit=50');
  const tbody = document.querySelector('#run-logs tbody');
  for (const r of rows) {
    const tr = document.createElement('tr');
    tr.dataset.runId = r.id;
    cell(tr, r.id); cell(tr, r.started_at); cell(tr, r.mode); cell(tr, r.status);
    cell(tr, r.ok + '/' + r.total); cell(tr, r.exit_code); cell(tr, r.hostname);
    tr.addEventListener('click', async () => {
      const seq = ++detailSeq;
      try {
        const d = await fetchJson('/api/ui/run-logs/' + r.id);
        if (seq !== detailSeq) return;
        const head = '[' + d.mode + ']' + (d.error_summary ? ' ' + d.error_summary : '') + '\\n'
          + (d.log_file ? 'log_file: ' + d.log_file + '\\n' : '');
        document.getElementById('log-detail').textContent = head + (d.log_text || '');
        document.getElementById('status').textContent = '';
      } catch (e) { if (seq === detailSeq) showError(e); }
    });
    tbody.appendChild(tr);
  }
}
let detailSeq = 0;
function showError(e) {
  document.getElementById('status').textContent = '読み込みに失敗しました: ' + e;
}
Promise.allSettled([loadAccounts(), loadRunLogs()]).then((results) => {
  const reasons = results.filter((r) => r.status === 'rejected').map((r) => r.reason);
  if (reasons.length) showError(reasons.join(' / '));
});
</script>
</body>
</html>"""


def create_app(on_auth_success: Callable[[], None] | None = None) -> FastAPI:
    """Create and configure the FastAPI application.

    ``on_auth_success`` is called after a successful auth capture (used by
    ``auth-server --once`` to stop the server).
    """
    init_db()  # Ensure tables exist before handling requests
    allowed_origins = _get_allowed_origins()
    app = FastAPI(title="HW-Genie Auth Server")

    # CORS middleware - restrict to Hero Wars origins only
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT"],
        allow_headers=["Content-Type"],
    )
    app.add_middleware(_SuppressUiCorsMiddleware)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/auto-buy/targets")
    def get_auto_buy_targets(request: Request, account: str = "") -> dict[str, Any]:
        _require_local_host(request)
        resolved = _resolve_registered_account(account)
        data = SessionManager.load(resolved)
        stored = data.get(AUTO_BUY_TARGETS_KEY) if isinstance(data, dict) else None
        if stored is None:
            targets: list[dict[str, str]] = []
        else:
            try:
                targets = _validate_auto_buy_targets(stored)
            except HTTPException as exc:
                raise HTTPException(
                    status_code=500,
                    detail="stored auto_buy_targets is invalid",
                ) from exc
        return {"account": resolved, "targets": targets}

    @app.put("/auto-buy/targets")
    def put_auto_buy_targets(request: Request, request_body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        _require_local_host(request)
        resolved = _resolve_registered_account(request_body.get("account"))
        targets = _validate_auto_buy_targets(request_body.get("targets"))
        stored = SessionManager.repo.update_config_merged(
            resolved, AUTO_BUY_TARGETS_KEY, lambda _existing: targets
        )
        return {"account": resolved, "targets": stored}

    @app.get("/ui", response_class=HTMLResponse)
    def ui_index(request: Request) -> str:
        _require_loopback(request)
        return _UI_HTML

    @app.get("/api/ui/accounts")
    def ui_accounts(request: Request) -> list[dict[str, Any]]:
        _require_loopback(request)
        return [
            {"name": alias, "player": _player_summary(SessionManager.load(alias))}
            for alias in SessionManager.list_accounts()
            if isinstance(alias, str)
        ]

    @app.get("/api/ui/run-logs")
    def ui_run_logs(
        request: Request, limit: int = Query(50, ge=1, le=200)
    ) -> list[dict[str, Any]]:
        _require_loopback(request)
        return [_run_log_summary(row) for row in list_run_logs(limit=limit)]

    @app.get("/api/ui/run-logs/{run_id}")
    def ui_run_log_detail(request: Request, run_id: int) -> dict[str, Any]:
        _require_loopback(request)
        row = get_run_log(run_id)
        if row is None:
            raise HTTPException(status_code=404, detail="run log not found")
        masked_accounts: list[Any] = []
        for entry in row.accounts if isinstance(row.accounts, list) else []:
            if isinstance(entry, dict):
                copied = dict(entry)
                if isinstance(copied.get("error"), str):
                    copied["error"] = mask_sensitive(copied["error"])
                masked_accounts.append(copied)
            elif isinstance(entry, str):
                masked_accounts.append(mask_sensitive(entry))
            else:
                masked_accounts.append(entry)
        return {
            **_run_log_summary(row),
            "finished_at": row.finished_at.isoformat() if row.finished_at else None,
            "error_summary": (
                mask_sensitive(row.error_summary) if row.error_summary else None
            ),
            "log_file": row.log_file,
            "accounts": masked_accounts,
            "log_text": mask_sensitive(row.log_text) if row.log_text else None,
        }

    @app.get("/nonce")
    def get_nonce() -> NonceResponse:
        nonce = _auth_server.generate_nonce()
        return NonceResponse(nonce=nonce, allowed_origins=allowed_origins)

    @app.post("/auth", response_model=AuthSuccessResponse)
    def post_auth(request: AuthRequest) -> AuthSuccessResponse:
        # Validate nonce
        if not _auth_server.validate_nonce(request.nonce):
            raise HTTPException(status_code=401, detail="Invalid or expired nonce")

        # Validate headers
        if not validate_auth_headers(request.headers):
            raise HTTPException(status_code=400, detail=f"Missing required headers. Required: {REQUIRED_HEADER_KEYS}")

        # Update session
        account = request.account
        result = update_session_with_headers(request.headers, account)

        if result["status"] == "success":
            player_obj = result["player"]
            reload_schedule = build_reload_schedule(player_obj)
            player_data = player_obj.to_dict()
            if on_auth_success is not None:
                on_auth_success()
            return AuthSuccessResponse(
                status="success",
                player=player_data,
                reload_schedule=reload_schedule,
            )
        else:
            message = result.get("message", "Failed to update session")
            # 500 のレスポンス detail は userscript 側でしか見えないため、
            # 常駐ログ（docker compose logs 等）にも理由を残す。トークン等の
            # 秘匿値は出力せず、対象の x-auth-user-id と理由のみ記録する。
            logger.warning(
                "auth header capture failed for x-auth-user-id=%s: %s",
                request.headers.get("x-auth-user-id", "unknown"),
                message,
            )
            raise HTTPException(status_code=500, detail=message)

    # ---- ToE / Invasion bridge -----------------------------------------
    # NOTE: Pydantic models declared as inner classes inside create_app() are
    # not picked up correctly as request bodies by FastAPI in this project's
    # pinned versions (they get treated as query parameters and 422). Use plain
    # ``dict[str, Any]`` and validate manually instead. The models still live as
    # type aliases for downstream clients.

    # ---- Web Gift links -------------------------------------------------
    _GIFT_PLATFORMS = ("web", "facebook")
    _GIFT_RESULT_STATUSES = ("claimed", "already", "error")

    def _validate_gift_platform(value: Any) -> str:
        if value is None:
            platform = "web"
        elif not isinstance(value, str):
            raise HTTPException(status_code=400, detail="platform must be web or facebook")
        else:
            platform = value.strip().lower()
        if platform not in _GIFT_PLATFORMS:
            raise HTTPException(status_code=400, detail="platform must be web or facebook")
        return platform

    def _require_gift_id(value: Any) -> str:
        try:
            return validate_gift_id(value)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/gifts/latest")
    def get_gifts_latest(request: Request, account: str = "") -> dict[str, Any]:
        _require_local_host(request)
        resolved = _resolve_registered_account(account, allow_player_ref=True)
        now = utcnow_naive()
        gifts = get_pending_gifts(resolved, platform="web", now=now)
        return {
            "account": resolved,
            "gifts": [gift.to_api(now) for gift in gifts],
        }

    @app.post("/gifts/result")
    def post_gifts_result(request: Request, request_body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        _require_local_host(request)
        resolved = _resolve_registered_account(
            request_body.get("account"), allow_player_ref=True
        )
        platform = _validate_gift_platform(request_body.get("platform"))
        gift_id = _require_gift_id(request_body.get("gift_id"))
        status = request_body.get("status")
        if status == "expired":
            raise HTTPException(
                status_code=400,
                detail="expired is not accepted via /gifts/result; catalog expiry is handled by sync",
            )
        if not isinstance(status, str) or status not in _GIFT_RESULT_STATUSES:
            raise HTTPException(
                status_code=400,
                detail=f"status must be one of: {', '.join(_GIFT_RESULT_STATUSES)}",
            )
        raw_error = request_body.get("error")
        error: str | None = None
        if raw_error is not None:
            if not isinstance(raw_error, str):
                raise HTTPException(status_code=400, detail="error must be a string")
            error = raw_error[:500]
        try:
            claim = record_claim(
                account=resolved,
                platform=platform,
                gift_id=gift_id,
                status=status,
                error=error,
            )
        except LookupError as exc:
            raise HTTPException(
                status_code=404, detail=f"account not found: {resolved}"
            ) from exc
        return {"status": "ok", "claim": claim}

    @app.post("/gifts/observe")
    def post_gifts_observe(request: Request, request_body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        _require_local_host(request)
        resolved = _resolve_registered_account(
            request_body.get("account"), allow_player_ref=True
        )
        platform = _validate_gift_platform(request_body.get("platform"))
        gift_id = _require_gift_id(request_body.get("gift_id"))
        raw_url = request_body.get("url")
        if not isinstance(raw_url, str) or not raw_url.strip():
            raise HTTPException(status_code=400, detail="url is required")
        try:
            url = validate_gift_url(raw_url, platform, gift_id=gift_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        raw_source = request_body.get("source")
        if raw_source is None or (isinstance(raw_source, str) and not raw_source.strip()):
            source = "userscript"
        else:
            try:
                source = validate_gift_source(raw_source)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            if source not in ("userscript", "url", "registration", "result"):
                raise HTTPException(
                    status_code=400,
                    detail="source must be one of: userscript, url, registration, result",
                )
        now = utcnow_naive()
        try:
            record = register_observed_gift(
                platform=platform,
                gift_id=gift_id,
                url=url,
                source=source,
                now=now,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "status": "ok",
            "account": resolved,
            "gift": record.to_api(now),
        }

    @app.post("/toe/job")
    def post_toe_job(job_request: dict[str, Any] = Body(...)) -> dict[str, str]:
        _toe_jobs.cleanup()
        account = str(job_request.get("account", ""))
        kind = str(job_request.get("kind") or "sim")
        if not account:
            raise HTTPException(status_code=400, detail="account is required")
        if kind == "sim":
            battle = job_request.get("battle") or {}
            if not isinstance(battle, dict) or not battle:
                raise HTTPException(status_code=400, detail="battle is required for sim jobs")
        elif kind == "live":
            action = str(job_request.get("action") or "")
            if action not in ("battle", "reload"):
                raise HTTPException(status_code=400, detail="live action must be battle or reload")
            if action == "battle":
                rival_id = job_request.get("rivalId")
                titans = job_request.get("titans")
                if rival_id is None or not isinstance(titans, list) or len(titans) != 5:
                    raise HTTPException(status_code=400, detail="rivalId and 5 titans are required for a live battle")
        else:
            raise HTTPException(status_code=400, detail="unknown job kind")
        job_id = _toe_jobs.add(account, job_request)
        return {"id": job_id, "status": "pending"}

    @app.get("/toe/next")
    def get_toe_next(account: str = "") -> dict[str, Any]:
        """Return the oldest pending job for ``account`` (or 204 if none)."""
        job = _toe_jobs.claim(account or "")
        if not job:
            raise HTTPException(status_code=204, detail="No pending job")
        return job

    @app.get("/toe/job/{job_id}")
    def get_toe_job(job_id: str, account: str) -> dict[str, Any]:
        job = _toe_jobs.get(job_id, account)
        if not job:
            raise HTTPException(status_code=404, detail="job not found")
        return job

    @app.post("/toe/job/{job_id}/result")
    def post_toe_result(job_id: str, submit_request: dict[str, Any] = Body(...)) -> dict[str, str]:
        account = str(submit_request.get("account", ""))
        result = submit_request.get("result")
        if not isinstance(result, dict):
            raise HTTPException(status_code=400, detail="result is required")
        ok = _toe_jobs.submit(job_id, account, result)
        if not ok:
            raise HTTPException(status_code=404, detail="job not found")
        return {"status": "ok"}

    return app


def run_server(host: str = "127.0.0.1", port: int = 8765, once: bool = False) -> None:
    """Run the auth server.

    Args:
        host: Host to bind to (default: 127.0.0.1)
        port: Port to listen on (default: 8765)
        once: If True, exit after first successful auth capture
    """
    # Ensure DB tables are created before starting the server
    init_db()

    import uvicorn

    if once:
        print(f"Auth server starting in single-capture mode on http://{host}:{port}")
        server_holder: list[Any] = []

        def _stop_after_auth() -> None:
            if server_holder:
                server_holder[0].should_exit = True

        app = create_app(on_auth_success=_stop_after_auth)
        config = uvicorn.Config(app, host=host, port=port, log_level="info")
        server = uvicorn.Server(config)
        server_holder.append(server)
        server.run()
    else:
        print(f"Auth server starting on http://{host}:{port}")
        print(f"Allowed origins: {', '.join(_get_allowed_origins())}")
        print("Press Ctrl+C to stop")
        uvicorn.run(create_app(), host=host, port=port, log_level="info")
