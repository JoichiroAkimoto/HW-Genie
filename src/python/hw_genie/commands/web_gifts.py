"""CLI handlers for Web Gift link catalog management."""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from hw_genie.core.client import (
    Emojis,
    HWCliError,
    ResponseStatus,
    resolve_registered_account,
)
from hw_genie.core.utils import format_timestamp_for_display
from hw_genie.core.web_gifts import (
    GiftRecord,
    format_reward,
    get_pending_gifts,
    is_control_character,
    list_claims,
    sync_catalog,
    utcnow_naive,
)

STATUS_LABELS = {
    "claimed": f"{ResponseStatus.SUCCESS.value} (claimed)",
    "already": "already",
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
