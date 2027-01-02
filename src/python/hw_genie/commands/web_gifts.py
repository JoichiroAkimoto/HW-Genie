"""CLI handlers for Web Gift link catalog management."""

from __future__ import annotations

import json
import re
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Literal, cast

from hw_genie.core.client import (
    Emojis,
    HWAuthError,
    HWCliError,
    HWClient,
    ResponseStatus,
    SessionNotFoundError,
    load_session_headers,
    resolve_registered_account,
    session_not_found_message,
)
from hw_genie.core.utils import format_timestamp_for_display
from hw_genie.core.web_gifts import (
    GiftRecord,
    format_reward,
    get_pending_gifts,
    is_control_character,
    list_claims,
    nx_source_from_url,
    record_claim,
    sync_catalog,
    utcnow_naive,
)

STATUS_LABELS = {
    "claimed": f"{ResponseStatus.SUCCESS.value} (claimed)",
    "already": "already",
    "planned": "planned",
    "expired": "expired",
    "error": ResponseStatus.ERROR.value,
}


@dataclass
class WebGiftStatusResult:
    account: str
    gifts: list[GiftRecord] = field(default_factory=list)
    error: str | None = None


def format_remaining(seconds: int) -> str:
    seconds = max(0, int(seconds))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, _ = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def sanitize_table_cell(value: Any) -> str:
    """Sanitize a table cell: ANSI/control chars/newlines to spaces, escape pipes."""
    text = _ANSI_ESCAPE_RE.sub(" ", str(value))
    cleaned = "".join(
        " " if (ch.isspace() or is_control_character(ch)) else ch
        for ch in text
    )
    return cleaned.replace("|", "\\|")


_table_cell = sanitize_table_cell


def gift_row_cells(gift: GiftRecord, now: datetime | None = None) -> dict[str, Any]:
    now = now or utcnow_naive()
    api = gift.to_api(now)
    return {
        "gift_id": gift.gift_id,
        "platform": gift.platform,
        "valid": api["is_valid"],
        "remaining": format_remaining(api["remaining_seconds"]),
        "expires_at": api["expires_at"],
        "reward": format_reward(gift.reward),
        "url": gift.url,
        "source": api["source"],
    }


def print_gift_table(account: str, gifts: list[GiftRecord], now: datetime | None = None) -> None:
    now = now or utcnow_naive()
    safe_account = sanitize_table_cell(account)
    if not gifts:
        print(f"{Emojis.INFO}[{safe_account}] No pending Web Gift links.")
        return
    print(f"\n{Emojis.STEP}[{safe_account}] Web Gift links ({len(gifts)})")
    print("  Gift ID | Valid | Remaining | Expires (UTC) | Reward | URL")
    print("  " + "-" * 90)
    for gift in gifts:
        row = gift_row_cells(gift, now)
        print(
            f"  {_table_cell(row['gift_id'])} | {'yes' if row['valid'] else 'no'} | "
            f"{_table_cell(row['remaining'])} | {_table_cell(row['expires_at'])} | "
            f"{_table_cell(row['reward'])} | {_table_cell(row['url'])}"
        )


def cmd_web_gift_sync(args: Any) -> None:
    dry_run = bool(getattr(args, "dry_run", False))
    result = sync_catalog(dry_run=dry_run)
    for source, count in result.source_counts.items():
        status = (
            ResponseStatus.ERROR.value
            if source in result.source_failures
            else ResponseStatus.SUCCESS.value
        )
        print(f"{Emojis.INFO}{source}: {status} ({count} gift(s))")
    for warning in result.warnings:
        print(f"{Emojis.WARNING}Warning: {sanitize_table_cell(warning)}")
    all_failed = bool(result.source_failures) and set(result.source_failures) == set(
        result.source_counts
    )
    if all_failed:
        raise HWCliError("Web Gift catalog sync failed: all sources failed")
    if dry_run:
        print(
            f"{Emojis.INFO}Dry-run: fetched {len(result.gifts)} active gift(s); "
            "no database writes or pruning performed."
        )
        return
    print(
        f"{Emojis.SUCCESS}Web Gift catalog synced: {result.upserted} active gift(s), "
        f"{result.pruned} pruned."
    )


def build_status_result(
    account: str,
    *,
    now: datetime | None = None,
) -> WebGiftStatusResult:
    now = now or utcnow_naive()
    try:
        gifts = get_pending_gifts(account, platform="web", now=now)
    except Exception as exc:  # noqa: BLE001 - surfaced as per-account failure
        return WebGiftStatusResult(
            account=account, error=str(exc) or type(exc).__name__
        )
    return WebGiftStatusResult(account=account, gifts=gifts)


def cmd_web_gift_status(args: Any) -> None:
    account = resolve_registered_account(args.account)
    dry_run = bool(getattr(args, "dry_run", False))
    raw = bool(getattr(args, "raw", False))
    diagnostic_stream = sys.stderr if raw else sys.stdout
    if not dry_run:
        sync_result = sync_catalog()
        for warning in sync_result.warnings:
            print(
                f"{Emojis.WARNING}Warning: {sanitize_table_cell(warning)}",
                file=diagnostic_stream,
            )
    now = utcnow_naive()
    result = build_status_result(account, now=now)
    if result.error:
        print(
            f"{Emojis.ERROR}[{sanitize_table_cell(account)}] "
            f"Failed to read Web Gift status: {sanitize_table_cell(result.error)}",
            file=diagnostic_stream,
        )
        raise SystemExit(1)
    if raw:
        print(
            json.dumps(
                {
                    "account": account,
                    "gifts": [gift.to_api(now) for gift in result.gifts],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    print_gift_table(account, result.gifts, now=now)


def cmd_web_gift_result(args: Any) -> None:
    account = (
        resolve_registered_account(args.account)
        if getattr(args, "account", None) is not None
        else None
    )
    raw_limit = getattr(args, "limit", None)
    limit = 50 if raw_limit is None else max(1, int(raw_limit))
    claims = list_claims(account, limit=limit)
    if getattr(args, "raw", False):
        print(json.dumps({"account": account, "claims": claims}, ensure_ascii=False, indent=2))
        return
    if not claims:
        scope = f" for {sanitize_table_cell(account)}" if account else ""
        print(f"{Emojis.INFO}No Web Gift claim results{scope}.")
        return
    print(f"\n{Emojis.STEP}Web Gift claim results ({len(claims)})")
    print("  Account | Platform | Gift ID | Status | Claimed at | Attempts | Error")
    print("  " + "-" * 90)
    for claim in claims:
        claimed_at = format_timestamp_for_display(claim["claimed_at"])
        cells = [
            claim["account"],
            claim["platform"],
            claim["gift_id"],
            STATUS_LABELS.get(claim["status"], claim["status"]),
            claimed_at,
            claim["attempts"],
            claim["error"] or "-",
        ]
        print("  " + " | ".join(_table_cell(cell) for cell in cells))


# --- Direct RPC claim ------------------------------------------------------

WebGiftClaimStatus = Literal["planned", "claimed", "already", "error"]
PLANNED_STATUS_LABEL: WebGiftClaimStatus = "planned"


@dataclass
class WebGiftClaimItem:
    gift_id: str
    status: WebGiftClaimStatus
    error: str | None = None


@dataclass
class WebGiftClaimResult:
    account: str
    dry_run: bool = False
    items: list[WebGiftClaimItem] = field(default_factory=list)
    error: str | None = None

    @property
    def failed(self) -> int:
        return sum(1 for item in self.items if item.status == "error")

    @property
    def claimed(self) -> int:
        return sum(1 for item in self.items if item.status == "claimed")

    @property
    def already(self) -> int:
        return sum(1 for item in self.items if item.status == "already")


def build_registration_call(gift: GiftRecord) -> dict[str, Any]:
    """Build the web ``registration`` RPC call for one gift link.

    Direct RPC registration claim supports web gifts only; non-web gifts raise
    ``ValueError``. ``user.referrer.type`` carries the URL's ``nx_source``
    marker. The other fields mirror the browser's registration payload for an
    existing account.
    """
    if gift.platform != "web":
        raise ValueError("direct RPC registration claim supports web gifts only")
    return {
        "name": "registration",
        "args": {
            "giftId": gift.gift_id,
            "user": {
                "sex": "male",
                "email": None,
                "firstName": "",
                "lastName": "",
                "birthday": None,
                "photoUrl": None,
                "referrer": {
                    "type": nx_source_from_url(gift.url),
                    "id": None,
                    "urlCustomParams": None,
                },
                "locale": "en",
                "timeZone": 9,
                "isDelayedUser": False,
                "deviceType": "desktop",
            },
        },
        "ident": "body",
    }


_MAIL_LIST_KEYS = ("mail", "mails", "messages", "list", "letters")
_MAIL_OBJECT_KEYS = ("id", "type", "senderId", "ctime", "reward")


def _is_mail_object(item: Any) -> bool:
    return (
        isinstance(item, dict)
        and any(key in item for key in _MAIL_OBJECT_KEYS)
        and "result" not in item
        and "ident" not in item
    )


def _scan_mail_list(
    node: Any, depth: int
) -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]] | None, bool]:
    """Scan a mailGetAll payload for a mail list.

    Returns ``(found, empty_candidate, malformed)``. Only an array under a
    mail list key (``mail`` / ``mails`` / ``messages`` / ``list`` /
    ``letters``) is accepted as a mail-list or empty candidate; wrapper
    traversal descends into other dict values and list items looking for such
    keys. Lists with no non-null elements are empty candidates; a later valid
    non-empty list wins. Nesting deeper than 6 levels is not accepted as a mail
    list: traversal stops there without marking the payload malformed, so a
    payload whose only mail list is too deep yields no found/empty candidate and
    is rejected by the caller.
    """
    if node is None:
        return None, None, False
    if not isinstance(node, (dict, list)):
        return None, None, False
    if depth > 6:
        return None, None, False
    if isinstance(node, list):
        empty_candidate: list[dict[str, Any]] | None = None
        malformed = False
        for item in node:
            found, empty, bad = _scan_mail_list(item, depth + 1)
            if found:
                return found, None, False
            if empty is not None and empty_candidate is None:
                empty_candidate = empty
            malformed = malformed or bad
        return None, empty_candidate, malformed
    empty_candidate = None
    malformed = False
    seen_keys: set[str] = set()
    for key in _MAIL_LIST_KEYS:
        if key not in node:
            continue
        seen_keys.add(key)
        value = node[key]
        if value is None:
            continue
        if not isinstance(value, list):
            found, empty, bad = _scan_mail_list(value, depth + 1)
            if found:
                return found, None, False
            malformed = malformed or bad
            if empty is not None:
                if empty_candidate is None:
                    empty_candidate = empty
                continue
            malformed = True
            continue
        if not value:
            if empty_candidate is None:
                empty_candidate = []
            continue
        non_none = [item for item in value if item is not None]
        if not non_none:
            if empty_candidate is None:
                empty_candidate = []
            continue
        if all(_is_mail_object(item) for item in non_none):
            return cast(list[dict[str, Any]], non_none), None, False
        malformed = True
        found, empty, bad = _scan_mail_list(value, depth + 1)
        if found:
            return found, None, False
        if empty is not None and empty_candidate is None:
            empty_candidate = empty
        malformed = malformed or bad
    for key, value in node.items():
        if key in seen_keys:
            continue
        found, empty, bad = _scan_mail_list(value, depth + 1)
        if found:
            return found, None, False
        if empty is not None and empty_candidate is None:
            empty_candidate = empty
        malformed = malformed or bad
    return None, empty_candidate, malformed


def _mail_list_from_detail(detail: Any) -> list[dict[str, Any]]:
    found, empty_candidate, malformed = _scan_mail_list(detail, 0)
    if found is not None:
        return found
    if malformed:
        raise ValueError("unexpected mailGetAll response shape")
    if empty_candidate is not None:
        return empty_candidate
    raise ValueError("unexpected mailGetAll response shape")


def _is_freebie_mail(mail: dict[str, Any]) -> bool:
    mail_type = mail.get("type")
    if isinstance(mail_type, str) and mail_type.lower() == "freebie":
        return True
    sender_id = mail.get("senderId")
    return sender_id == -306 or sender_id == "-306"


def _mail_key(mail: dict[str, Any]) -> str:
    raw_id = mail.get("id")
    if raw_id is not None and str(raw_id) != "":
        return f"id:{raw_id}"
    ctime = "" if mail.get("ctime") is None else str(mail.get("ctime"))
    reward = json.dumps(
        mail.get("reward"), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return f"ctime:{ctime}:{reward}"


def parse_freebie_mail_keys(detail: Any) -> list[str]:
    """Return stable keys for freebie mails in a ``mailGetAll`` payload."""
    keys: list[str] = []
    for mail in _mail_list_from_detail(detail):
        if not _is_freebie_mail(mail):
            continue
        keys.append(_mail_key(mail))
    return keys


def _fetch_freebie_mail_keys(call_rpc: Callable[[dict[str, Any]], Any]) -> list[str]:
    response = call_rpc(
        {"calls": [{"name": "mailGetAll", "args": {}, "ident": "body"}]}
    )
    if response.status != ResponseStatus.SUCCESS:
        raise RuntimeError(
            _non_success_error_name(response, fallback="mailGetAll error")
        )
    detail_error = _success_detail_error_name(response, fallback="mailGetAll error")
    if detail_error is not None:
        raise RuntimeError(detail_error)
    return parse_freebie_mail_keys(response.detail)


def _exc_text(exc: BaseException) -> str:
    return str(exc) or type(exc).__name__


_REGISTRATION_ERROR_FALLBACK = "registration error"


def _detail_error_name(value: Any, *, fallback: str) -> str | None:
    """Return the error label for a non-null ``error`` field value."""
    if value is None:
        return None
    if isinstance(value, str):
        return value.strip() or fallback
    if isinstance(value, dict):
        name = value.get("name")
        if isinstance(name, str):
            text = name.strip()
            if text:
                return text
        return fallback
    return fallback


def _success_detail_error_name(
    detail_or_response: Any, *, fallback: str
) -> str | None:
    """Return the error label for a non-null detail error on a SUCCESS response."""
    detail = getattr(detail_or_response, "detail", detail_or_response)
    if not isinstance(detail, dict):
        return None
    if "error" in detail:
        error = _detail_error_name(detail["error"], fallback=fallback)
        if error is not None:
            return error
    result = detail.get("result")
    if isinstance(result, dict) and "error" in result:
        error = _detail_error_name(result["error"], fallback=fallback)
        if error is not None:
            return error
    results = detail.get("results")
    if isinstance(results, list):
        for item in results:
            if not isinstance(item, dict):
                continue
            if "error" in item:
                error = _detail_error_name(item["error"], fallback=fallback)
                if error is not None:
                    return error
            item_result = item.get("result")
            if isinstance(item_result, dict) and "error" in item_result:
                error = _detail_error_name(item_result["error"], fallback=fallback)
                if error is not None:
                    return error
    return None


def _non_success_error_name(response: Any, *, fallback: str) -> str:
    """Return the trimmed ``error_name`` for a non-SUCCESS response."""
    error_name = getattr(response, "error_name", None)
    trimmed = error_name.strip() if isinstance(error_name, str) else ""
    return trimmed or fallback


def _registration_error_name(response: Any) -> str | None:
    """Return an error name for failed or SUCCESS-with-error responses."""
    status = getattr(response, "status", None)
    if status != ResponseStatus.SUCCESS:
        return _non_success_error_name(
            response, fallback=_REGISTRATION_ERROR_FALLBACK
        )
    return _success_detail_error_name(response, fallback=_REGISTRATION_ERROR_FALLBACK)


def run_web_gift_claim(
    client: HWClient | None,
    *,
    account_alias: str,
    dry_run: bool = False,
    now: datetime | None = None,
) -> WebGiftClaimResult:
    """Claim pending Web Gift links for one account using direct RPCs.

    Each gift is applied with ``registration{giftId}`` and compared against a
    fresh ``mailGetAll`` snapshot: a new freebie mail marks the gift ``claimed``,
    otherwise ``already``. The server applies ``registration{giftId}``
    synchronously (observed new freebie mail was already present in the same
    boot batch's ``mailGetAll`` and unchanged afterwards), so one
    post-registration ``mailGetAll`` comparison is used instead of polling. No
    browser tab or URL navigation is needed.
    """
    if not dry_run and client is None:
        raise ValueError("client is required unless dry_run")
    result = WebGiftClaimResult(account=account_alias, dry_run=dry_run)
    try:
        gifts = get_pending_gifts(account_alias, platform="web", now=now)
    except Exception as exc:  # noqa: BLE001 - surfaced as an account error
        result.error = _exc_text(exc)
        return result
    if dry_run:
        result.items = [
            WebGiftClaimItem(gift_id=gift.gift_id, status=PLANNED_STATUS_LABEL)
            for gift in gifts
        ]
        return result
    if not gifts:
        return result

    active_client = cast(HWClient, client)
    rpc_count = 0

    def call_rpc(payload: dict[str, Any], *, max_retries: int | None = None) -> Any:
        nonlocal rpc_count
        if rpc_count > 0:
            active_client.sleep()
        rpc_count += 1
        return active_client.call(payload, max_retries=max_retries)

    def fetch_mail_keys() -> list[str]:
        return _fetch_freebie_mail_keys(call_rpc)

    try:
        baseline: Counter[str] | None = Counter(fetch_mail_keys())
    except HWAuthError:
        raise
    except Exception as exc:  # noqa: BLE001 - account-level baseline failure
        result.error = f"mailGetAll failed: {_exc_text(exc)}"
        return result

    for gift in gifts:
        item = WebGiftClaimItem(gift_id=gift.gift_id, status="error")
        if baseline is None:
            try:
                baseline = Counter(fetch_mail_keys())
            except HWAuthError:
                raise
            except Exception as exc:  # noqa: BLE001 - account-level baseline failure
                result.error = f"mailGetAll failed: {_exc_text(exc)}"
                return result
        try:
            registration = call_rpc(
                {"calls": [build_registration_call(gift)]}, max_retries=0
            )
        except HWAuthError:
            raise
        except Exception as exc:  # noqa: BLE001 - per-gift failure
            item.error = f"registration failed: {_exc_text(exc)}"
            baseline = None
        else:
            error_name = _registration_error_name(registration)
            if error_name is not None:
                item.error = error_name
                baseline = None
            else:
                try:
                    after = fetch_mail_keys()
                except HWAuthError:
                    raise
                except Exception as exc:  # noqa: BLE001 - per-gift failure
                    item.error = f"mailGetAll failed: {_exc_text(exc)}"
                    baseline = None
                else:
                    after_counter = Counter(after)
                    item.status = (
                        "claimed" if after_counter - baseline else "already"
                    )
                    item.error = None
                    baseline = after_counter
        result.items.append(item)
        try:
            record_claim(
                account=account_alias,
                platform="web",
                gift_id=gift.gift_id,
                status=item.status,
                error=item.error,
                now=now,
            )
        except Exception as exc:  # noqa: BLE001 - surfaced as account error
            result.error = (
                f"failed to record claim for {gift.gift_id}: {_exc_text(exc)}"
            )
            return result
    return result


def _format_web_gift_claim_error_line(account: str, error: str) -> str:
    return (
        f"{Emojis.ERROR}[{sanitize_table_cell(account)}] "
        "Failed to claim Web Gift links: "
        f"{sanitize_table_cell(error)}"
    )


def print_web_gift_claim_result(result: WebGiftClaimResult) -> None:
    safe_account = sanitize_table_cell(result.account)
    suffix = " (dry-run)" if result.dry_run else ""
    print(f"\n{Emojis.STEP}[{safe_account}] Web Gift claim{suffix}")
    if result.items:
        print("  Gift ID | Status | Error")
        print("  " + "-" * 60)
        for item in result.items:
            status = STATUS_LABELS.get(item.status, item.status)
            print(
                f"  {sanitize_table_cell(item.gift_id)} | {status} | "
                f"{sanitize_table_cell(item.error or '-')}"
            )
    elif result.error is None:
        print(f"  {Emojis.INFO}No pending Web Gift links.")
    if result.error is not None:
        print(_format_web_gift_claim_error_line(result.account, result.error))


def require_claim_session_headers(account: str) -> dict[str, str]:
    """Return stored headers for claiming, or raise ``SessionNotFoundError``.

    Ready means stored headers exist and contain at least one ``x-auth-*`` key
    (``runner.multi_headers_ready``).
    """
    from hw_genie.runner import multi_headers_ready

    headers = load_session_headers(account)
    if headers is None or not multi_headers_ready(headers):
        raise SessionNotFoundError(session_not_found_message(account))
    return headers


def cmd_web_gift_claim(args: Any) -> None:
    account = resolve_registered_account(args.account)
    dry_run = bool(getattr(args, "dry_run", False))
    raw = bool(getattr(args, "raw", False))
    diagnostic_stream = sys.stderr if raw else sys.stdout
    client = None
    if not dry_run:
        headers = require_claim_session_headers(account)
        client = HWClient(headers)
        sync_result = sync_catalog()
        for warning in sync_result.warnings:
            print(
                f"{Emojis.WARNING}Warning: {sanitize_table_cell(warning)}",
                file=diagnostic_stream,
            )
    result = run_web_gift_claim(client, account_alias=account, dry_run=dry_run)
    if raw:
        if result.error:
            error_line = _format_web_gift_claim_error_line(account, result.error)
            print(error_line, file=diagnostic_stream)
            raise SystemExit(1)
        print(json.dumps(asdict(result), ensure_ascii=False, indent=2))
    else:
        print_web_gift_claim_result(result)
        if result.error:
            raise SystemExit(1)
    if result.failed:
        raise HWCliError(f"{result.failed} claim(s) failed")
