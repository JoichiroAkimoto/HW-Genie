import argparse
import math
import difflib
import getpass
import logging
import os
import re
import socket
import shlex
import shutil
import signal
import sys
import textwrap
import threading
import json
from contextlib import contextmanager
from functools import partial
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from types import FrameType
from typing import TYPE_CHECKING, Any, NoReturn, TypeVar, overload
from hw_genie.battle.engine import (
    DEFAULT_AUTH_SERVER_URL as _DEFAULT_AUTH_SERVER_URL,
)
from hw_genie.core.client import (
    HWClient,
    PlayerStatus,
    AccountNotFoundError,
    CurlExtractionError,
    HWCliError,
    SessionNotFoundError,
    SessionUpdateError,
    Emojis,
    get_header,
    resolve_account,
)
from hw_genie.core.auth import SessionData, load_session, update_session_with_headers, extract_headers_from_curl, extract_payload_from_curl
from hw_genie.core.utils import JsonLogFormatter, format_number_with_suffix
from hw_genie.core.battle_log import as_int
from hw_genie.commands.hero_raid import run_hero_raid
from hw_genie.commands.item_raid import run_item_raid
from hw_genie.commands.hero_shopping import run_hero_shopping
from hw_genie.commands.daily_raid import run_daily_raid
from hw_genie.commands.auth_server import run_server
from hw_genie.commands.web_gifts import (
    cmd_web_gift_result,
    cmd_web_gift_status,
    cmd_web_gift_sync,
)
from hw_genie.commands.titan_arena import AUTO_RIVAL_SCORE_THRESHOLD
from hw_genie.commands.hero_skill import SKILL_WATCH_DEFAULT_INTERVAL_MINUTES
from hw_genie.commands.power_tournament import (
    DEFAULT_TOP as POWER_TOURNAMENT_DEFAULT_TOP,
    MAX_TOP as POWER_TOURNAMENT_MAX_TOP,
)
from hw_genie.runner import (
    DailyRunResult,
    _is_pending_interrupt_exc,
    _is_toe_interrupt_exc,
    _toe_real_errors,
    multi_headers_ready as _runner_headers_ready,
    preflight_multi_accounts as _runner_preflight,
)
from hw_genie.runner import run_all_accounts, set_quiet, summarize, resolve_max_parallel

_NamespaceT = TypeVar("_NamespaceT")

if TYPE_CHECKING:
    from hw_genie.core.database import RunLog
    from hw_genie.core.library import LibraryInfo

_SENSITIVE_HEADER_PREFIXES = ("x-auth-", "authorization", "cookie")


def _redact_headers(headers: dict) -> dict:
    """秘匿ヘッダーの値だけを ``***`` に置き換えた新しい dict を返す。

    対象は :data:`_SENSITIVE_HEADER_PREFIXES`（``x-auth-*`` / ``authorization*``
    / ``cookie*``）で始まるキー。キーの大小文字は無視する
    （``--update '{"X-Auth-Token": ...}'`` のように大文字キーで保存された
    トークンも伏字にする）。それ以外のヘッダー（``Content-Type`` 等）は
    そのまま残す。入力 dict は変更しない。
    """
    return {
        k: (
            "***"
            if str(k).lower().startswith(_SENSITIVE_HEADER_PREFIXES)
            else v
        )
        for k, v in headers.items()
    }


def _prepare_info_for_json(info: SessionData) -> dict[str, Any]:
    """JSON出力用にヘッダーを伏字化し、PlayerStatus オブジェクトを辞書に変換する

    表示用の変換であり、元の ``info`` は変更しない（``update_session_with_headers``
    が保存済みのデータに伏字が波及しないようにする）。
    """
    output: dict[str, Any] = dict(info)
    headers = output.get("headers")
    if isinstance(headers, dict):
        output["headers"] = _redact_headers(headers)
    player = output.get("player")
    if isinstance(player, PlayerStatus):
        output["player"] = player.to_dict()
    return output


def _positive_int(value: str) -> int:
    """argparse type: a positive integer (rejects 0 and negatives)."""
    try:
        n = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"invalid positive int value: {value!r}"
        ) from exc
    if n <= 0:
        raise argparse.ArgumentTypeError(f"must be positive: {value!r}")
    return n


def _non_negative_int(value: str) -> int:
    """argparse type: an integer >= 0."""
    try:
        n = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"invalid non-negative int value: {value!r}"
        ) from exc
    if n < 0:
        raise argparse.ArgumentTypeError(f"must be non-negative: {value!r}")
    return n


def _non_negative_float(value: str) -> float:
    """argparse type: a finite float >= 0."""
    try:
        n = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"invalid non-negative float value: {value!r}"
        ) from exc
    if not math.isfinite(n) or n < 0:
        raise argparse.ArgumentTypeError(
            f"must be a finite non-negative number: {value!r}"
        )
    return n


def _run_host_identifier() -> str:
    """Return the execution environment identifier (``user@host``) for run_logs.

    ``HWGENIE_HOST`` explicitly overrides everything (used when a custom label
    is desired). Otherwise the user comes from ``HWGENIE_USER`` →
    ``HWGENIE_USER_UNIX`` → ``USER`` → ``USERNAME`` →
    :func:`getpass.getuser`, and the host from ``HWGENIE_MACHINE`` →
    ``HWGENIE_MACHINE_UNIX`` → ``COMPUTERNAME`` → ``HOSTNAME`` →
    :func:`socket.gethostname`. The ``HWGENIE_USER`` / ``HWGENIE_MACHINE``
    pair lets Docker Compose forward the host's own ``USERNAME`` /
    ``COMPUTERNAME`` (Windows), and the ``*_UNIX`` pair the ``USER`` /
    ``HOSTNAME`` (Mac/Linux), without any .env setup.

    Exception-safe: user lookup can raise in containers (e.g. ``--user`` with
    no matching passwd entry and no USER vars), where the identifier falls
    back to ``unknown``. Never raises, so run-log recording (best-effort)
    cannot crash the actual run.
    """
    explicit = os.environ.get("HWGENIE_HOST")
    if explicit:
        return explicit
    user = (
        os.environ.get("HWGENIE_USER")
        or os.environ.get("HWGENIE_USER_UNIX")
        or os.environ.get("USER")
        or os.environ.get("USERNAME")
    )
    machine = (
        os.environ.get("HWGENIE_MACHINE")
        or os.environ.get("HWGENIE_MACHINE_UNIX")
        or os.environ.get("COMPUTERNAME")
        or os.environ.get("HOSTNAME")
    )
    if not user:
        try:
            user = getpass.getuser()
        except Exception:  # noqa: BLE001 - best-effort identifier
            user = "unknown"
    if not machine:
        try:
            machine = socket.gethostname()
        except Exception:  # noqa: BLE001 - best-effort identifier
            machine = "unknown"
    return f"{user}@{machine}"


def _load_session_headers(account: str) -> dict[str, str] | None:
    """セッションヘッダーを読み込む（未登録・ヘッダー欠落時は None）"""
    from hw_genie.core.session_manager import SessionManager

    data = SessionManager.load(account)
    headers = data.get("headers") if data else None
    return headers or None


def _ensure_session(args: argparse.Namespace, account: str | None = None) -> dict[str, str]:
    """セッションヘッダーを検証し、なければ SessionNotFoundError を送出する

    ``account`` に解決済みの登録名を渡すと ``resolve_account`` を再度呼ばない。
    """
    resolved = account if account is not None else resolve_account(args.account)
    headers = _load_session_headers(resolved)
    if not headers:
        raise SessionNotFoundError(
            f"Session not found for account '{resolved}'. "
            "Please provide a valid curl with --curl."
        )
    return headers


def _require_registered_account(account: str) -> None:
    """Raise AccountNotFoundError when the account has no DB row."""
    from hw_genie.core.session_manager import SessionManager

    if not SessionManager.load(account):
        raise AccountNotFoundError(
            f"Account '{account}' is not registered in the database. "
            "Use `auth --list` to see registered accounts."
        )


def cmd_auth(args: argparse.Namespace) -> None:
    """認証情報の更新・表示"""
    # --fresh は --list との併用が必須（--list-names 併用は常にエラー）
    if getattr(args, "fresh", False):
        if getattr(args, "list_names", False):
            raise HWCliError("--fresh cannot be combined with --list-names.")
        if not args.list:
            raise HWCliError("--fresh requires --list.")

    # 一覧表示
    if args.list or getattr(args, "list_names", False):
        from hw_genie.core.session_manager import SessionManager

        if getattr(args, "list_names", False):
            accounts = SessionManager.list_accounts()
            if getattr(args, "json", False):
                print(json.dumps(list(accounts), ensure_ascii=False, indent=2))
                return
            if not accounts:
                print("No accounts found in database.")
                return
            # 登録順（list_accounts が id 順で返す）
            for alias in accounts:
                print(alias)
            return

        accounts = SessionManager.list_accounts()
        if not accounts:
            if getattr(args, "json", False):
                print("[]")
            else:
                print("No accounts found in database.")
            return

        if getattr(args, "fresh", False):
            from hw_genie.core.auth import refresh_all_accounts

            # -a 併用時はそのアカウントのみ最新化する
            targets = [args.account] if args.account else accounts
            # 並列数は multi と同様 HW_MAX_PARALLEL（上限）を尊重する
            refreshed = refresh_all_accounts(
                targets, max_parallel=resolve_max_parallel(None, len(targets))
            )
            failed = [err for _, err in refreshed if err]
            for account, err in refreshed:
                if err:
                    print(f"⚠️ {err}", file=sys.stderr)
            if failed:
                # 失敗したアカウントは DB の旧値のまま表示する
                print(
                    f"⚠️ Could not refresh {len(failed)} account(s); "
                    "showing cached values.",
                    file=sys.stderr,
                )
            # refresh で alias が変わった場合に備え、表示用リストを再取得する
            accounts = SessionManager.list_accounts()

        from hw_genie.core.utils import (
            display_timezone_name,
            display_width,
            energy_over_cap,
            format_timestamp_for_display,
            pad,
            rank_color,
            style,
            terminal_columns,
            wrap_display,
        )

        tz_label = display_timezone_name()
        updated_col = f"Last update ({tz_label})"

        # 固定列（Memo は端末幅の残りを取る最終列）。
        fixed_headers = [
            "Name",
            "Arena",
            "GA",
            "Gold",
            "Gems",
            "Mission",
            "Energy",
            updated_col,
        ]

        # まず全アカウントの固定セルを収集する（登録順 = list_accounts の id 順）
        row_data = []
        for alias in accounts:
            data = SessionManager.load(alias)
            player = data.get("player", {})
            p_name = player.get("name", "Unknown")

            p_energy = player.get("energy", "-")
            p_arena = player.get("arena_rank", "-")
            p_grand = player.get("grand_rank", "-")
            p_gold = format_number_with_suffix(player.get("gold", 0)) if player.get("gold") is not None else "-"
            p_gems = format_number_with_suffix(player.get("gems", 0)) if player.get("gems") is not None else "-"
            p_last_id = data.get("last_item_raid_mission_id", "-")

            updated = data.get("last_updated", "Never")
            updated_short = format_timestamp_for_display(updated)

            row_data.append(
                (
                    [str(p_name), str(p_arena), str(p_grand), str(p_gold),
                     str(p_gems), str(p_last_id), str(p_energy), str(updated_short)],
                    data.get("memo", "-"),
                    player,
                )
            )

        if getattr(args, "json", False):
            json_rows = [
                {
                    "name": cells[0],
                    "arena": cells[1],
                    "ga": cells[2],
                    "gold": cells[3],
                    "gems": cells[4],
                    "mission": cells[5],
                    "energy": cells[6],
                    "updated": cells[7],
                    "memo": memo,
                }
                for cells, memo, _player in row_data
            ]
            print(json.dumps(json_rows, ensure_ascii=False, indent=2))
            return

        # 固定列幅は「ヘッダーラベルと最長セルのどちらか長い方」に内容駆動で調整
        # （runner のサマリーテーブルと同じ方式。名前の長いアカウントにも追従する）
        fixed_widths = [
            max(
                display_width(header),
                *(display_width(cells[i]) for cells, _, _ in row_data),
            )
            for i, header in enumerate(fixed_headers)
        ]
        # 固定列と末尾の Memo 列を区切る「 | 」は固定列数と同じ個数
        separators_width = len(fixed_headers) * len(" | ")
        # Fill the remaining terminal width with the Memo column, never
        # truncating: anything longer is wrapped onto continuation rows.
        memo_width = max(
            10, terminal_columns() - sum(fixed_widths) - separators_width
        )

        rows = [
            (cells, wrap_display(memo, memo_width), player)
            for cells, memo, player in row_data
        ]

        rank_keys = {
            fixed_headers.index("Arena"): "arena_rank",
            fixed_headers.index("GA"): "grand_rank",
        }
        energy_col = fixed_headers.index("Energy")

        header_cells = fixed_headers + ["Memo"]
        header_widths = fixed_widths + [memo_width]
        # 幅計算はプレーン文字列で行い、パディング後にスタイルを後付けする
        plain_header = " | ".join(pad(h, w) for h, w in zip(header_cells, header_widths))
        header = style(plain_header, bold=True, fg="cyan")
        print("\n" + header)
        print(style("-" * display_width(plain_header), dim=True))
        for row_idx, (fixed_cells, memo_lines, player) in enumerate(rows):
            # アカウント行のゼブラ: 偶数番目の行を全体 dim にして行を区切る
            dim_row = row_idx % 2 == 1
            for i, memo_line in enumerate(memo_lines):
                left = fixed_cells if i == 0 else [""] * len(fixed_cells)
                styled = []
                for j, (cell, w) in enumerate(zip(left, fixed_widths)):
                    padded = pad(cell, w)
                    if i > 0:
                        # 継続行の固定列は空なのでスタイル不要（行のゼブラ dim のみ）
                        styled.append(style(padded, dim=dim_row))
                        continue
                    if j == 0:
                        styled.append(style(padded, bold=True, dim=dim_row))
                    elif j in rank_keys:
                        color = rank_color(as_int(player.get(rank_keys[j])))
                        # 色付きセルはゼブラでも dim しない（色を保つ）
                        styled.append(style(padded, fg=color, dim=dim_row and not color))
                    elif j == energy_col:
                        if energy_over_cap(player.get("level"), player.get("energy")):
                            styled.append(style(padded, fg="red"))
                        else:
                            styled.append(style(padded, dim=dim_row))
                    else:
                        styled.append(style(padded, dim=dim_row))
                memo_padded = pad(memo_line, memo_width)
                # 継続行も 1 行目と同じ色（ゼブラ行では行ごと dim）
                styled.append(style(memo_padded, dim=dim_row))
                print(" | ".join(styled))
        print()
        return

    account_alias = args.account or None

    # curl等による更新前に、単体でmemoが指定された場合
    if args.memo is not None:
        from hw_genie.core.session_manager import SessionManager
        # memo 更新は既存アカウントが対象のため、未指定時は自動解決する
        resolved_account = resolve_account(account_alias)
        session_data = SessionManager.load(resolved_account)
        if not session_data:
            raise AccountNotFoundError(
                f"Account '{resolved_account}' not found in database. "
                "Please register the account first using --curl."
            )
        
        session_data["memo"] = args.memo
        SessionManager.save(resolved_account, session_data)
        print(f"Successfully updated memo for account '{resolved_account}' to: '{args.memo}'")
        return

    def _store_session(headers: dict) -> None:
        info = update_session_with_headers(headers, account_alias)
        if info["status"] == "success":
            print(f"Successfully updated session for {info['player'].name}")
            print(json.dumps(_prepare_info_for_json(info), indent=2))
        else:
            raise SessionUpdateError(str(info.get("message") or "Failed to update session"))

    # curlコマンドからヘッダーを抽出する場合
    if args.curl:
        headers = extract_headers_from_curl(args.curl)
        if not headers:
            raise CurlExtractionError(
                "Could not extract x-auth-* headers from the provided curl command."
            )
        _store_session(headers)
        return

    # curl等からヘッダーJSONが渡された場合
    if args.update:
        try:
            headers = json.loads(args.update)
        except (ValueError, TypeError) as e:
            raise CurlExtractionError(f"Failed to parse headers: {e}") from e
        if not isinstance(headers, dict):
            raise CurlExtractionError("Failed to parse headers: expected a JSON object")
        _store_session(headers)
        return

    # 単に情報を表示する場合
    # 既存アカウントが対象のため、未指定時は自動解決する
    resolved_account = resolve_account(account_alias)
    loaded_session = load_session(resolved_account)
    if not loaded_session:
        raise SessionNotFoundError(
            f"Session not found for account '{resolved_account}'. "
            "Please provide a valid curl with --curl."
        )

    if args.info:
        # 現在のヘッダーを使って最新情報を取得し直す
        info = update_session_with_headers(loaded_session["headers"], account_alias)
        print(json.dumps(_prepare_info_for_json(info), indent=2))
    else:
        headers = loaded_session.get("headers") or {}
        # キーの大小文字を無視して秘匿ヘッダー（x-auth-* / authorization /
        # cookie）を伏字にする（``--update '{"X-Auth-Token": ...}'`` のように
        # 大文字キーで保存されたトークンも平文表示しない）
        print(json.dumps(_redact_headers(headers), indent=2))


def cmd_auth_server(args: argparse.Namespace) -> None:
    """認証キャプチャサーバーを起動"""
    from hw_genie.core.database import ensure_env_loaded

    ensure_env_loaded()
    host = os.environ.get("HW_GENIE_AUTH_HOST", "127.0.0.1")
    port = args.port or int(os.environ.get("HW_GENIE_AUTH_PORT", 8765))
    run_server(host=host, port=port, once=args.once)


def cmd_raid_hero(args: argparse.Namespace) -> None:
    """ヒーローレイド実行"""
    headers = None
    account_alias = args.account or None

    # curlコマンドから認証情報を抽出
    if args.curl:
        auth_headers = extract_headers_from_curl(args.curl)
        if auth_headers:
            info = update_session_with_headers(auth_headers, account_alias)
            if info["status"] == "success":
                headers = info["headers"]
                print(f"Successfully updated session for {info['player'].name} from curl.")

    # セッション情報の読み込み（curlがない場合、または抽出に失敗した場合）
    if not headers:
        headers = _ensure_session(args)

    client = HWClient(headers)
    run_hero_raid(client, args.mission_ids, args.times)


def cmd_raid_item(args: argparse.Namespace) -> None:
    """アイテムレイド実行"""
    headers = None
    payload = None
    account_alias = args.account or None
    # curl 登録で確定した実名（-a 未指定時に account として伝播させる）
    curl_player_name = None

    # curlコマンドから情報を抽出
    if args.curl:
        # 1. 認証ヘッダーを抽出してセッションを更新
        auth_headers = extract_headers_from_curl(args.curl)
        if auth_headers:
            info = update_session_with_headers(auth_headers, account_alias)
            if info["status"] == "success":
                headers = info["headers"]
                curl_player_name = info["player"].name
                print(f"Successfully updated session for {info['player'].name} from curl.")

        # 2. ペイロードを抽出
        payload = extract_payload_from_curl(args.curl)
        if not payload:
            raise CurlExtractionError(
                "Could not extract JSON payload from the provided curl command."
            )
    else:
        try:
            if args.payload and args.payload.startswith("{"):
                payload = json.loads(args.payload)
            elif args.payload:
                with open(args.payload, "r") as f:
                    payload = json.load(f)
        except (OSError, ValueError, RecursionError) as e:
            raise CurlExtractionError(f"Failed to load payload: {e}") from e

    # セッション情報の読み込み（curlがない場合、または抽出に失敗した場合）
    if not headers:
        headers = _ensure_session(args)

    if not payload:
        raise HWCliError("No payload provided. Use --curl or provide a JSON payload.")

    client = HWClient(headers)
    max_iterations = (
        args.iterations if args.iterations is not None else args.times
    )
    run_item_raid(
        client,
        payload,
        max_iterations=max_iterations,
        account=account_alias or curl_player_name,
    )


def cmd_shop(args: argparse.Namespace) -> None:
    """ショップ購入"""
    headers = _ensure_session(args)

    client = HWClient(headers)
    from hw_genie.commands.hero_shopping import TARGET_SHOP_IDS

    run_hero_shopping(client, buy_soul_shop_items=True, hero_shop_ids=TARGET_SHOP_IDS, buy_town_shop_items=True)
    client.exchange_stones()


def cmd_inventory(args: argparse.Namespace) -> None:
    """consumable 等の在庫表示"""
    from hw_genie.commands.consumables import run_inventory

    headers = _ensure_session(args)
    client = HWClient(headers)

    raw = run_inventory(client, show_all=bool(args.all), min_amount=int(args.min or 0))
    if args.raw:
        print(json.dumps(raw, indent=2))


def _distinct_library_name_count(info: "LibraryInfo") -> int:
    """Count unique names; heroMaster / pet are subsets of the merged hero category."""
    return len(
        {
            ("hero" if category in ("heroMaster", "pet") else category, key)
            for category, entries in info.names.items()
            for key in entries
        }
    )


def _print_library_summary(info: "LibraryInfo", *, as_json: bool = False) -> None:
    from hw_genie.core.library import cache_path

    if as_json:
        payload = {
            "initialized": True,
            "locale": info.locale,
            "fetched_at": info.fetched_at,
            "source": info.source,
            "cache": str(cache_path()),
            "counts": {category: len(entries) for category, entries in sorted(info.names.items())},
            "total": _distinct_library_name_count(info),
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    counts = " | ".join(
        f"{category}: {len(entries)}" for category, entries in sorted(info.names.items())
    )
    distinct_names = _distinct_library_name_count(info)
    print(f"{Emojis.SUCCESS}Library ready (locale={info.locale}, {distinct_names} names)")
    print(f"  cache : {cache_path()}")
    if info.fetched_at:
        print(f"  fetched: {info.fetched_at}")
    if counts:
        print(f"  names : {counts}")
    if info.source:
        for key, value in info.source.items():
            print(f"  {key}: {value}")


def cmd_library_sync(args: argparse.Namespace) -> None:
    """ライブラリマスタを取得してキャッシュを更新する。"""
    from hw_genie.core.library import sync_library

    info = sync_library(
        lib_index_url=args.lib_index_url,
        locales_index_url=args.locales_index_url,
        locale=args.locale,
        lib_file=args.lib_file,
        locale_file=args.locale_file,
    )
    _print_library_summary(info, as_json=bool(getattr(args, "json", False)))


def cmd_library_status(args: argparse.Namespace) -> None:
    """ライブラリキャッシュの状態を表示する。"""
    from hw_genie.core.library import cache_path, load_library

    info = load_library()
    if info is None:
        if bool(getattr(args, "json", False)):
            print(
                json.dumps(
                    {"initialized": False, "cache": str(cache_path())},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(
                f"{Emojis.WARNING}Library cache is not initialized. "
                "Run `hw-genie library sync --help` for setup options."
            )
        return
    _print_library_summary(info, as_json=bool(getattr(args, "json", False)))


def cmd_consumable_run(args: argparse.Namespace) -> None:
    """登録済み consumable の一括消費"""
    from hw_genie.commands.consumables import run_consumable_use

    headers = _ensure_session(args)
    client = HWClient(headers)

    results = run_consumable_use(
        client,
        lib_ids=args.lib_ids or None,
        method_override=args.method,
        dry_run=bool(args.dry_run),
        account_alias=None,
    )
    from hw_genie.core.client import ResponseStatus

    if any(r.status in (ResponseStatus.ERROR, ResponseStatus.UNEXPECTED) for r in results):
        raise HWCliError("consumable run reported errors")


def cmd_asgard_shop(args: argparse.Namespace) -> None:
    """Asgard（ギルドレイド）ショップの自動購入（Osh / Maestro 週）"""
    account = resolve_account(args.account)
    headers = _ensure_session(args, account)

    client = HWClient(headers)
    from hw_genie.commands.asgard_shop import run_asgard_shop

    result = run_asgard_shop(
        client,
        dry_run=bool(args.dry_run),
        account_alias=account,
        gold_buffs=args.gold_buffs,
    )
    if result.error:
        raise HWCliError(result.error)


def cmd_asgard_raid_team_set(args: argparse.Namespace) -> None:
    """Create/update one Asgard boss-battle team (1-5)."""
    from hw_genie.commands.asgard_raid import (
        AsgardTeam,
        format_team,
        parse_favor_args,
        parse_heroes,
        set_asgard_raid_team,
        validate_boss,
        validate_pet,
        validate_slot,
        validate_team,
        validate_team_library_ids,
    )

    account = resolve_account(args.account)
    _require_registered_account(account)
    team = AsgardTeam(
        boss=validate_boss(args.boss),
        slot=validate_slot(args.slot),
        heroes=parse_heroes(args.heroes),
        pet=validate_pet(args.pet),
        favor=parse_favor_args(args.favor),
        enabled=not args.disabled,
        memo=args.memo,
    )
    validate_team(team)
    validate_team_library_ids(team)
    set_asgard_raid_team(account, team)
    state = "enabled" if team.enabled else "disabled"
    memo = f" memo={team.memo}" if team.memo else ""
    print(
        f"{Emojis.SUCCESS}Saved {team.boss} slot {team.slot} for '{account}' "
        f"[{state}] {format_team(team)}{memo}"
    )


def cmd_asgard_raid_team_list(args: argparse.Namespace) -> None:
    """List stored Asgard boss-battle teams."""
    from hw_genie.commands.asgard_raid import (
        format_team,
        list_asgard_raid_teams,
    )

    account = resolve_account(args.account)
    _require_registered_account(account)
    teams = list_asgard_raid_teams(account, args.boss)
    if not teams:
        scope = f" ({args.boss})" if args.boss else ""
        print(f"{Emojis.INFO}No Asgard raid teams registered for '{account}'{scope}.")
        return
    print(f"\n{Emojis.STEP}--- Asgard raid teams ({account}) ---")
    for team in teams:
        state = "enabled" if team.enabled else "disabled"
        memo = f" memo={team.memo}" if team.memo else ""
        print(
            f"  {team.boss} slot {team.slot} [{state}] {format_team(team)}{memo}"
        )


def cmd_asgard_raid_team_remove(args: argparse.Namespace) -> None:
    """Delete one stored Asgard boss-battle team."""
    from hw_genie.commands.asgard_raid import remove_asgard_raid_team

    account = resolve_account(args.account)
    _require_registered_account(account)
    remove_asgard_raid_team(account, args.boss, args.slot)
    print(f"{Emojis.SUCCESS}Removed {args.boss} slot {args.slot} for '{account}'.")


def cmd_asgard_raid_team_import_log(args: argparse.Namespace) -> None:
    """Rebuild boss-battle teams from clanRaid_logBoss."""
    from hw_genie.commands.asgard_raid import import_teams_from_log

    account = resolve_account(args.account)
    _require_registered_account(account)
    headers = _ensure_session(args, account)
    client = HWClient(headers)
    import_teams_from_log(
        client,
        account_alias=account,
        boss=args.boss,
        user_id=args.user_id,
        overwrite=bool(args.overwrite),
        dry_run=bool(args.dry_run),
        latest=bool(getattr(args, "latest", False)),
    )


def _install_sigint(handler: Any) -> None:
    """Install a SIGINT handler when signal installation is permitted."""
    try:
        signal.signal(signal.SIGINT, handler)
    except Exception:  # pragma: no cover - non-main thread
        pass


def _force_abort_sigint(state: dict) -> NoReturn:
    """Keep SIG_DFL installed and abort immediately with exit code 130."""
    state["forced"] = True
    _install_sigint(signal.SIG_DFL)
    try:
        print("\nforced abort.", flush=True)
    except Exception:
        pass
    raise SystemExit(130)


def _restore_sigint(orig_sigint: Any, *, forced: bool) -> None:
    """Restore the original SIGINT handler, or SIG_DFL after a forced abort."""
    _install_sigint(
        signal.SIG_DFL if forced or orig_sigint is None else orig_sigint
    )


@contextmanager
def _cooperative_sigint(message: str) -> Iterator[None]:
    """単体コマンド用の協調 Ctrl+C コンテキスト。

    1回目の SIGINT は ``KeyboardInterrupt`` を送出せず ``request_cancel()`` のみ
    行うため、進行中の ``start`` / ``end`` RPC を中断させず完了させてから停止
    境界でキャンセルする。2回目の SIGINT は ``SIG_DFL`` を戻してから
    ``SystemExit(130)`` で即時中断する。元のハンドラを取得できた場合のみ
    自ハンドラをインストールし、終了時に元のハンドラ（強制中断時は
    ``SIG_DFL``）を復元する。共有キャンセルフラグは必ずリセットする。
    """
    from hw_genie.runner import request_cancel, reset_cancel

    reset_cancel()
    has_orig_sigint = False
    try:
        orig_sigint = signal.getsignal(signal.SIGINT)
        has_orig_sigint = True
    except Exception:  # pragma: no cover - defensive
        orig_sigint = None
    state: dict = {"count": 0, "forced": False}

    def _sigint_handler(signum: int, frame: FrameType | None) -> None:
        if state["count"] == 0:
            state["count"] += 1
            try:
                request_cancel()
            except Exception:
                pass
            try:
                print("\n" + message, flush=True)
            except Exception:
                pass
            return
        _force_abort_sigint(state)

    if has_orig_sigint:
        _install_sigint(_sigint_handler)
    try:
        yield
    finally:
        if has_orig_sigint:
            _restore_sigint(orig_sigint, forced=state["forced"])
        reset_cancel()


def cmd_asgard_raid_run(args: argparse.Namespace) -> None:
    """Run the enabled Asgard boss-battle teams for the current week."""
    from hw_genie.commands.asgard_raid import run_asgard_raid

    account = resolve_account(args.account)
    _require_registered_account(account)
    headers = _ensure_session(args, account)
    client = HWClient(headers)
    if getattr(args, "dry_run", False):
        result = run_asgard_raid(
            client,
            account_alias=account,
            boss=args.boss,
            dry_run=True,
        )
    else:
        with _cooperative_sigint(
            "stopping after current battle... (press Ctrl+C again to force abort)"
        ):
            result = run_asgard_raid(
                client,
                account_alias=account,
                boss=args.boss,
                dry_run=False,
            )
    if result.error or result.failed_count:
        raise HWCliError(
            result.error or f"{result.failed_count} raid team(s) failed"
        )
    if getattr(result, "interrupted", False):
        print(f"{Emojis.INFO}Interrupted by user (Ctrl+C); stopped cleanly.")


def cmd_seers_game(args: argparse.Namespace) -> None:
    """Seer's Game をコイン枯渇まで自動周回する"""
    # argparse に choices= は付けない（live の event.size 上限は実行時に
    # _check_pick が検証するため）。ここでは正の整数であることだけを、
    # いかなる API 呼び出しよりも前に parser.error スタイル（stderr + exit 2）
    # で検査する（multi 分岐と共有の validate_seers_args を使用）。
    from hw_genie.commands.seers_game import validate_seers_args

    pick, max_games = validate_seers_args(
        getattr(args, "pick", 2), getattr(args, "max_games", None)
    )

    headers = _ensure_session(args)

    client = HWClient(headers)
    from hw_genie.commands.seers_game import run_seers_game

    try:
        result = run_seers_game(
            client,
            pick=pick,
            max_games=max_games,
            dry_run=bool(args.dry_run),
            account_alias=args.account or None,
        )
    except ValueError as exc:
        raise HWCliError(str(exc)) from exc
    # exit-code 判定（cmd_asgard_shop の `if result.error: raise HWCliError(...)` に対応）。
    # 枯渇 break（NotEnough。0 ゲームでも含む）は正常終了 exit 0。
    # 枯渇以外の last_error が残った場合（getState 読み取り失敗等）は失敗として exit 1。
    from hw_genie.commands.seers_game import is_clean_depletion

    if result.games_failed or (
        result.games_played == 0
        and result.last_error
        and not is_clean_depletion(result.last_error)
    ):
        raise HWCliError(
            f"Seer's Game failed: {result.last_error or f'{result.games_failed} game(s) failed'}"
        )


def cmd_fates_wish(args: argparse.Namespace) -> None:
    """Fate's Wish の Wish Coin spin と Treasure of Fate をすべて実行する"""
    from hw_genie.commands.fates_wish import run_fates_wish

    account = resolve_account(args.account)
    headers = _ensure_session(args, account)
    client = HWClient(headers)
    result = run_fates_wish(
        client,
        dry_run=bool(args.dry_run),
        account_alias=account,
    )
    if result.is_failure:
        reason = result.error or result.last_error
        if reason:
            raise HWCliError(f"Fate's Wish failed: {reason}")
        raise HWCliError(f"Fate's Wish failed: {result.failed} operation(s) failed")


def cmd_invasion(args: argparse.Namespace) -> None:
    """Invasion のチャプターを自動で 1 セット実行する"""
    from hw_genie.commands.invasion import (
        DEFAULT_BATTLE_DELAY_SECONDS,
        attach_auth_refresher,
        build_invasion_engine,
        run_invasion,
        run_invasion_farm,
    )

    farm = bool(getattr(args, "farm", False))
    max_wins = getattr(args, "max_wins", None)
    if max_wins is not None and not farm:
        print("Error: --max-wins requires --farm", file=sys.stderr)
        sys.exit(2)
    battle_delay_arg = getattr(args, "battle_delay", None)
    battle_delay = (
        DEFAULT_BATTLE_DELAY_SECONDS
        if battle_delay_arg is None
        else float(battle_delay_arg)
    )
    account = resolve_account(args.account)
    headers = _ensure_session(args, account)
    client = HWClient(headers)
    attach_auth_refresher(client, account)
    dry_run = bool(args.dry_run)
    chapter_id = getattr(args, "chapter_id", None)
    engine = None
    if not dry_run:
        engine = build_invasion_engine(
            dict(headers or {}),
            engine_mode=getattr(args, "engine", "hybrid") or "hybrid",
            auth_server_url=getattr(
                args, "auth_server_url", _DEFAULT_AUTH_SERVER_URL
            ),
            account_alias=account,
            client=client,
        )
    stop_before_last = bool(getattr(args, "stop_before_last", False))
    surrender_before_last = bool(getattr(args, "surrender_before_last", False))
    if farm:
        result = run_invasion_farm(
            client,
            dry_run=dry_run,
            chapter_id=chapter_id,
            engine=engine,
            account_alias=account,
            stop_before_last=stop_before_last,
            surrender_before_last=surrender_before_last,
            max_wins=max_wins,
            battle_delay=battle_delay,
        )
    else:
        result = run_invasion(
            client,
            dry_run=dry_run,
            chapter_id=chapter_id,
            engine=engine,
            account_alias=account,
            stop_before_last=stop_before_last,
            surrender_before_last=surrender_before_last,
            battle_delay=battle_delay,
        )
    if result.interrupted:
        print(
            f"{Emojis.WARNING}Invasion interrupted: "
            f"wins={result.bosses_won}, buys={result.items_bought}, "
            f"cycles={result.cycles} (no further state changes).",
            flush=True,
        )
    if result.is_failure:
        reason = result.error or result.last_error
        if reason:
            raise HWCliError(f"Invasion failed: {reason}")
        raise HWCliError(f"Invasion failed: {result.failed} operation(s) failed")


def cmd_power_tournament(args: argparse.Namespace) -> None:
    """Power Tournament の状態・グループ上位・受取可能報酬を表示/受取する。"""
    from hw_genie.commands.power_tournament import (
        render_power_tournament,
        run_power_tournament,
    )

    top = int(args.top)
    if not 1 <= top <= POWER_TOURNAMENT_MAX_TOP:
        print(
            f"Error: --top must be between 1 and {POWER_TOURNAMENT_MAX_TOP}",
            file=sys.stderr,
        )
        sys.exit(2)

    account = resolve_account(args.account)
    headers = _ensure_session(args, account)
    client = HWClient(headers)
    result = run_power_tournament(
        client,
        account_alias=account,
        top=top,
        dry_run=bool(args.dry_run),
    )
    if getattr(args, "json", False):
        from dataclasses import asdict

        print(json.dumps(asdict(result), ensure_ascii=False, indent=2))
    else:
        render_power_tournament(result)
    if result.error or result.ranking_error or result.failed_claims:
        raise HWCliError(
            result.error
            or result.ranking_error
            or f"{result.failed_claims} claim(s) failed"
        )


def cmd_gift(args: argparse.Namespace) -> None:
    """エレメントギフトの現況表示 / 一括 MAX 化 / 一括リセット"""
    from hw_genie.commands.element_gift import (
        DEFAULT_MAX_POWER,
        print_status,
        run_gift_reset,
        run_gift_up,
    )

    limit = getattr(args, "limit", None)
    if limit is not None and limit < 1:
        print("Error: --limit must be 1 or more", file=sys.stderr)
        sys.exit(2)
    max_power = getattr(args, "max_power", None)
    if max_power is not None and max_power < 0:
        print("Error: --max-power must be 0 or more", file=sys.stderr)
        sys.exit(2)

    # `_ensure_session` に解決済みの別名を渡し、`resolve_account` を二度呼ばない。
    # 解決後の実別名を返す（None のままだと `-a` 省略時に出力が "<account>" になる）。
    account = resolve_account(args.account)
    headers = _ensure_session(args, account)
    client = HWClient(headers)

    if args.action == "status":
        print_status(client, account, raw=bool(args.raw))
        return

    if args.action == "up":
        result = run_gift_up(
            client,
            account_alias=account,
            dry_run=bool(args.dry_run),
            confirm=bool(args.yes),
            limit=limit,
        )
    else:
        result = run_gift_reset(
            client,
            account_alias=account,
            dry_run=bool(args.dry_run),
            confirm=bool(args.yes),
            max_power=DEFAULT_MAX_POWER if max_power is None else max_power,
            limit=limit,
        )
    if result.is_failure:
        raise HWCliError(
            f"gift {result.mode} failed: {result.error or f'{result.failed} hero(es)'}"
        )


def cmd_skill(args: argparse.Namespace) -> None:
    """ヒーロースキルの現況表示 / 残りスキルポイントの自動配分"""
    from hw_genie.commands.hero_skill import print_status, run_skill_up

    limit = getattr(args, "limit", None)
    if limit is not None and limit < 1:
        print("Error: --limit must be 1 or more", file=sys.stderr)
        sys.exit(2)

    account = resolve_account(args.account)
    headers = _ensure_session(args, account)
    client = HWClient(headers)

    if args.action == "status":
        print_status(client, account, raw=bool(getattr(args, "raw", False)))
        return

    result = run_skill_up(
        client,
        account_alias=account,
        dry_run=bool(getattr(args, "dry_run", False)),
        confirm=bool(getattr(args, "yes", False)),
        limit=limit,
    )
    if result.is_failure:
        raise HWCliError(
            f"skill up failed: {result.error or f'{result.failed} RPC failure(s)'}"
        )


def cmd_arena_status(args: argparse.Namespace) -> None:
    """Show Arena rank, attempts/cooldown, saved team, and attack window."""
    from hw_genie.commands.arena import fetch_arena_status, run_arena_status

    alias = resolve_account(args.account) if args.account else None
    client = HWClient(_ensure_session(args, alias))
    if getattr(args, "json", False):
        from dataclasses import asdict

        status = fetch_arena_status(client)
        print(json.dumps(asdict(status), ensure_ascii=False, indent=2))
    else:
        run_arena_status(client, account_alias=alias)


def cmd_arena_top(args: argparse.Namespace) -> None:
    """Show the top-50 Arena ranking."""
    from hw_genie.commands.arena import run_arena_top

    headers = _ensure_session(args)
    client = HWClient(headers)
    run_arena_top(client, limit=args.limit, raw=bool(args.raw))


def cmd_arena_find_enemies(args: argparse.Namespace) -> None:
    """Call arenaFindEnemies once and save the candidate snapshot."""
    from hw_genie.commands.arena import run_arena_find_enemies

    account = resolve_account(args.account)
    _require_registered_account(account)
    client = HWClient(_ensure_session(args, account))
    run_arena_find_enemies(client, account, raw=bool(args.raw))


def cmd_arena_snapshot(args: argparse.Namespace) -> None:
    """Show the saved snapshot alongside current own/target ranks."""
    from hw_genie.commands.arena import run_arena_snapshot

    account = resolve_account(args.account)
    _require_registered_account(account)
    client = HWClient(_ensure_session(args, account))
    run_arena_snapshot(client, account)


def cmd_arena_team_set(args: argparse.Namespace) -> None:
    """Create/update a named Arena team preset."""
    from hw_genie.commands.arena import (
        parse_favor_args,
        run_arena_team_set,
    )

    account = resolve_account(args.account)
    _require_registered_account(account)
    client = HWClient(_ensure_session(args, account)) if args.from_saved else None
    favor = parse_favor_args(args.favor)
    run_arena_team_set(
        account,
        args.name,
        client=client,
        from_saved=bool(args.from_saved),
        heroes=args.heroes,
        pet=args.pet,
        banner=args.banner,
        favor=favor,
        default=bool(getattr(args, "default", False)),
    )


def cmd_arena_team_list(args: argparse.Namespace) -> None:
    """List stored Arena team presets."""
    from hw_genie.commands.arena import run_arena_team_list

    account = resolve_account(args.account)
    _require_registered_account(account)
    run_arena_team_list(account)


def cmd_arena_team_remove(args: argparse.Namespace) -> None:
    """Delete a stored Arena team preset."""
    from hw_genie.commands.arena import run_arena_team_remove

    account = resolve_account(args.account)
    _require_registered_account(account)
    run_arena_team_remove(account, args.name)


def cmd_arena_attack(args: argparse.Namespace) -> None:
    """Attack a player ranked above the current account."""
    from hw_genie.commands.arena import (
        ArenaError,
        _format_hero_ids,
        fetch_arena_status,
        load_arena_presets,
        load_arena_snapshot,
        parse_favor_args,
        resolve_snapshot_target,
        resolve_target,
        resolve_team,
        run_arena_attack,
        run_arena_attack_from_snapshot,
        validate_partial_team,
    )

    account = resolve_account(args.account)
    client = HWClient(_ensure_session(args, account))
    from_snapshot = bool(getattr(args, "from_snapshot", False))
    force = bool(getattr(args, "force", False))
    if force and not from_snapshot:
        raise ArenaError("--force is only valid with --from-snapshot.")

    favor = parse_favor_args(args.favor)
    # Validate direct flags before the first API call. Fields omitted here
    # are filled from the preset/saved team later (favor merge included).
    validate_partial_team(
        heroes=args.heroes,
        pet=args.pet,
        banner=args.banner,
        favor=favor,
    )
    preset = None
    if args.team:
        presets = load_arena_presets(account)
        preset = presets.get(args.team)
        if preset is None:
            raise ArenaError(
                f"Unknown Arena team preset '{args.team}'. Use `arena team list`."
            )
    snapshot = None
    if from_snapshot:
        snapshot = load_arena_snapshot(account)
        if snapshot is None:
            raise ArenaError(
                "No saved Arena snapshot. Run `arena find-enemies` first."
            )
    status = fetch_arena_status(client)
    if status.saved_team is None and preset is None and args.heroes is not None:
        print(
            "⚠️  Could not read the saved Arena team; pet/banner/favor fall "
            "back to --pet/--banner/--favor only.",
            file=sys.stderr,
        )
    team, missing = resolve_team(
        heroes=args.heroes,
        pet=args.pet,
        banner=args.banner,
        favor=favor,
        preset=preset,
        saved=status.saved_team,
    )
    if missing:
        print(
            f"⚠️  No favor entry for heroes: {_format_hero_ids(missing)}",
            file=sys.stderr,
        )
    if snapshot is not None:
        target = resolve_snapshot_target(
            snapshot, rank=args.rank, user_id=args.user_id
        )
        run_arena_attack_from_snapshot(
            client,
            status,
            target,
            team,
            dry_run=bool(args.dry_run),
            force=force,
        )
    else:
        target = resolve_target(
            client,
            status,
            rank=args.rank,
            user_id=args.user_id,
            candidate_retries=args.candidate_retries,
        )
        run_arena_attack(
            client,
            status,
            target,
            team,
            dry_run=bool(args.dry_run),
            candidate_retries=args.candidate_retries,
        )


def _resolve_toe_progress(args: argparse.Namespace, default: str = "line") -> str:
    """Return a valid ``--progress`` mode for ToE commands.

    ``MagicMock``-style legacy args (tests) auto-create attributes, so only
    exact ``quiet``/``line``/``verbose`` strings are honored; anything else
    falls back to ``default`` (the CLI parser default ``line``).
    """
    try:
        value = getattr(args, "progress", default)
    except Exception:
        return default
    if isinstance(value, str) and value in ("quiet", "line", "verbose"):
        return value
    return default


def _resolve_toe_bank_best_loss(args: argparse.Namespace) -> bool:
    """Return whether improving-loss banking is enabled for ToE commands.

    Only an explicit ``--no-bank-best-loss`` (real ``True``) disables it;
    anything else — including auto-created ``MagicMock`` attributes in
    legacy tests — keeps the default ``True``.
    """
    try:
        value = getattr(args, "no_bank_best_loss", False)
    except Exception:
        return True
    return False if value is True else True


def _resolve_toe_end_on_loss(args: argparse.Namespace) -> bool | None:
    """Return the loss-banking policy for ToE tier runs (``None`` = auto).

    ``--no-end-on-loss`` (real ``True``) abandons non-improving losses;
    ``--end-on-loss`` (real ``True``) banks every verified loss. Anything
    else — including auto-created ``MagicMock`` attributes in legacy tests —
    returns ``None`` so the tier loop decides: the default banks every
    verified loss (max-score aggregation makes a worse bank harmless).
    ``--no-bank-best-loss`` separately disables the improving-loss banking.
    """
    try:
        no_value = getattr(args, "no_end_on_loss", False)
        yes_value = getattr(args, "end_on_loss", False)
    except Exception:
        return None
    if no_value is True:
        return False
    if yes_value is True:
        return True
    return None


def _sanitize_progress_log_text(text: str) -> str:
    """Strip ``\\r`` in-place updates before persisting run-log output."""
    if "\r" not in text:
        return text
    try:
        from hw_genie.runner import sanitize_progress_log

        return sanitize_progress_log(text) or ""
    except Exception:
        return "\n".join(
            line.rsplit("\r", 1)[-1] if "\r" in line else line
            for line in text.split("\n")
        )


def cmd_arena_plan(args: argparse.Namespace) -> None:
    """Recommend attacker lineups from the imported battle corpus."""
    from hw_genie.commands.arena import run_arena_plan

    headers = _ensure_session(args)
    client = HWClient(headers)
    run_arena_plan(
        client,
        rank=args.rank,
        user_id=args.user_id,
        min_samples=args.min_samples,
        min_win_rate=args.min_win_rate,
        limit=args.limit,
        candidate_retries=args.candidate_retries,
        game_version=args.game_version,
        as_json=bool(args.json),
    )


def cmd_toe_attack(args: argparse.Namespace) -> None:
    """Titan Arena attack with arbitrary titans (app-native, no browser)."""
    headers = _ensure_session(args)
    client = HWClient(headers)
    from hw_genie.commands.titan_arena import run_titan_arena
    from hw_genie.battle.engine import get_default_engine

    # ToE bridge は userscript の Game.ModelManager.player.userInfo.id (x-auth-user-id)
    # と同じ文字列で job を紐付ける。alias ("Alice") ではなく数値 userId を使う。
    engine_mode = getattr(args, "engine", "estimate")
    if engine_mode == "playwright":
        engine = get_default_engine(mode=engine_mode, headers=headers)
    else:
        user_id = get_header(headers, "x-auth-user-id") if engine_mode != "estimate" else ""
        if not user_id and engine_mode != "estimate":
            try:
                from hw_genie.core.session_manager import SessionManager

                resolved = resolve_account(args.account)
                data = SessionManager.load(resolved)
                user_id = str((data.get("player") or {}).get("id") or data.get("player", {}).get("userId") or "")
            except Exception:
                user_id = ""
        engine = get_default_engine(
            mode=engine_mode,
            auth_server_url=getattr(args, "auth_server_url", _DEFAULT_AUTH_SERVER_URL),
            user_id=user_id,
        )
    rival = getattr(args, "rival", None)
    titans = list(args.titans) if args.titans else None
    try:
        account_label = resolve_account(args.account)
    except Exception:
        account_label = None
    run_titan_arena(
        client,
        rival_id=rival,
        titans=titans,
        engine=engine,
        dry_run=bool(args.dry_run),
        estimate_only=bool(args.estimate_only),
        account_label=account_label,
        progress=_resolve_toe_progress(args),
    )


def cmd_toe_run(args: argparse.Namespace) -> None:
    """Drive a full ToE tier end-to-end (raid + rivals + CompleteTier)."""
    headers = _ensure_session(args)
    client = HWClient(headers)
    from hw_genie.battle.engine import get_default_engine
    from hw_genie.commands.titan_arena import report_bridge_timing, run_titan_arena_tier

    mode = getattr(args, "engine", "estimate")
    if mode == "live":
        from hw_genie.commands.toe_live import run_live_tier
        from hw_genie.runner import summarize_toe

        titans = list(args.titans) if getattr(args, "titans", None) else None
        try:
            account_label = resolve_account(args.account)
        except Exception:
            account_label = None
        user_id = get_header(headers, "x-auth-user-id")
        try:
            summary = run_live_tier(
                client,
                auth_server_url=getattr(args, "auth_server_url", _DEFAULT_AUTH_SERVER_URL),
                user_id=user_id,
                titans=titans,
                threshold=args.threshold,
                max_team_attempts=getattr(args, "max_attempts", None),
                rounds=getattr(args, "rounds", 1),
                account_alias=account_label,
            )
        except (KeyboardInterrupt, InterruptedError):
            return
        failed = summarize_toe([(account_label or "account", (summary, None))])
        if failed or summary.get("errors"):
            raise HWCliError("toe live run failed")
        return
    if mode == "playwright":
        engine = get_default_engine(mode=mode, headers=headers)
    elif mode != "estimate":
        user_id = get_header(headers, "x-auth-user-id")
        if not user_id:
            try:
                from hw_genie.core.session_manager import SessionManager

                resolved = resolve_account(args.account)
                data = SessionManager.load(resolved)
                user_id = str((data.get("player") or {}).get("id") or data.get("player", {}).get("userId") or "")
            except Exception:
                user_id = ""
        engine = get_default_engine(
            mode=mode,
            auth_server_url=getattr(args, "auth_server_url", _DEFAULT_AUTH_SERVER_URL),
            user_id=user_id,
        )
    else:
        engine = get_default_engine(mode=mode)
    titans = list(args.titans) if getattr(args, "titans", None) else None
    _max_attempts = getattr(args, "max_attempts", None)
    try:
        account_label = resolve_account(args.account)
    except Exception:
        account_label = None
    progress = _resolve_toe_progress(args)
    try:
        summary = run_titan_arena_tier(
            client,
            titans=titans,
            engine=engine,
            attack_score_threshold=args.threshold,
            stop_on_first_loss=bool(args.stop_on_loss),
            end_on_loss=_resolve_toe_end_on_loss(args),
            seeds_per_team=int(getattr(args, "seeds", 10) or 10),
            bank_best_loss=_resolve_toe_bank_best_loss(args),
            max_total_attempts=int(_max_attempts) if _max_attempts is not None else None,
            account_label=account_label,
            progress=progress,
        )
    except (KeyboardInterrupt, InterruptedError):
        # Cooperative 1st-press stop before a summary exists: clean complete.
        # (2nd-press SystemExit(130) is not caught here and still aborts.)
        return
    finally:
        # S1: report where the wall clock went (hybrid bridge only).
        report_bridge_timing(engine, account_label, progress)
    if isinstance(summary, dict) and summary.get("interrupted"):
        # User-aborted tier counts as COMPLETE (ok) unless real bridge/API
        # errors ride along; the interrupt marker itself never fails.
        real_errors = _toe_real_errors(summary.get("errors", []))
        if real_errors:
            raise HWCliError(f"toe run reported {len(real_errors)} error(s)")
        return


def cmd_toe_status(args: argparse.Namespace) -> None:
    """Show Titan Arena status."""
    headers = _ensure_session(args)
    client = HWClient(headers)
    from hw_genie.commands.titan_arena import fetch_titan_arena_status
    status = fetch_titan_arena_status(client)
    import json
    print(json.dumps(status, indent=2, ensure_ascii=False))


def cmd_arena_auto(args: argparse.Namespace) -> None:
    """Pick the highest non-guild candidate and attack if the log gate passes."""
    from hw_genie.commands.arena import run_arena_auto

    headers = _ensure_session(args)
    client = HWClient(headers)
    # An explicit --dry-run wins even if --execute is also given,
    # regardless of argument order (same contract as `battle prune`).
    execute = bool(args.execute) and not bool(args.dry_run)
    run_arena_auto(
        client,
        execute=execute,
        max_attacks=args.max_attacks,
        min_samples=args.min_samples,
        min_win_rate=args.min_win_rate,
        game_version=args.game_version,
        candidate_retries=args.candidate_retries,
        stop_on_loss=not args.no_stop_on_loss,
        allow_same_lineup=bool(args.allow_same_lineup),
    )


def cmd_arena_target_watch(args: argparse.Namespace) -> None:
    """Watch pre-fetched targets and attack one matching defense once."""
    from hw_genie.commands.arena import run_arena_target_watch

    account = resolve_account(args.account)
    _require_registered_account(account)
    client = HWClient(_ensure_session(args, account))
    # An explicit --dry-run wins even if --execute is also given,
    # regardless of argument order (same contract as `battle prune`).
    execute = bool(args.execute) and not bool(args.dry_run)
    run_arena_target_watch(
        client,
        account,
        team_name=args.team,
        target_heroes=list(args.target_heroes),
        min_gap=args.min_gap,
        interval=args.interval,
        once=bool(args.once),
        max_polls=args.max_polls,
        capture_retries=args.capture_retries,
        from_snapshot=bool(args.from_snapshot),
        execute=execute,
    )


def cmd_battle_import(args: argparse.Namespace) -> None:
    """Import battle replays into the local corpus."""
    from hw_genie.battle.engine import normalize_battle_type
    from hw_genie.commands.battle import run_battle_import

    alias = resolve_account(args.account)
    client = HWClient(_ensure_session(args, alias))
    battle_type = normalize_battle_type(args.battle_type)
    run_battle_import(
        client,
        alias,
        battle_type=battle_type,
        limit=args.limit,
        offset=args.offset,
        dry_run=bool(args.dry_run),
        as_json=bool(args.json),
        no_sync=bool(getattr(args, "no_sync", False)),
    )


def cmd_battle_stats(args: argparse.Namespace) -> None:
    """Show win rates from the imported battle corpus."""
    from hw_genie.battle.engine import normalize_battle_type
    from hw_genie.commands.battle import run_battle_stats

    alias = resolve_account(args.account) if args.account else None
    battle_type = None
    if args.battle_type:
        battle_type = normalize_battle_type(args.battle_type)
    run_battle_stats(
        account_alias=alias,
        battle_type=battle_type,
        defender_id=args.defender_id,
        game_version=args.game_version,
        by=args.by,
        min_samples=args.min_samples,
        limit=args.limit,
        as_json=bool(args.json),
    )


def cmd_battle_simulate(args: argparse.Namespace) -> None:
    """Re-simulate fetched replays with the headless oracle."""
    from hw_genie.battle.engine import normalize_battle_type
    from hw_genie.commands.battle import run_battle_simulate

    alias = resolve_account(args.account)
    client = HWClient(_ensure_session(args, alias))
    battle_type = normalize_battle_type(args.battle_type)
    timeout = getattr(args, "timeout", None)
    if timeout is None:
        timeout = 120.0 if getattr(args, "headed", False) else 30.0
    run_battle_simulate(
        client,
        alias,
        battle_type=battle_type,
        limit=args.limit,
        offset=args.offset,
        battle_id=args.battle_id,
        dry_run=bool(args.dry_run),
        as_json=bool(args.json),
        recycle_every=args.recycle_every,
        config_getter=getattr(args, "config_getter", None),
        seeds=getattr(args, "seeds", 1),
        headless=not getattr(args, "headed", False),
        timeout=timeout,
        allow_partial=bool(getattr(args, "allow_partial", False)),
        no_sync=bool(getattr(args, "no_sync", False)),
    )


def cmd_battle_config_getters(args: argparse.Namespace) -> None:
    """List BattleConfigStorage getters from the game page."""
    from hw_genie.commands.battle import run_battle_config_getters

    headers = _ensure_session(args)
    client = HWClient(headers)
    timeout = getattr(args, "timeout", None)
    if timeout is None:
        timeout = 120.0 if getattr(args, "headed", False) else 30.0
    run_battle_config_getters(
        client,
        as_json=bool(args.json),
        headless=not getattr(args, "headed", False),
        timeout=timeout,
    )


def cmd_battle_import_hwa(args: argparse.Namespace) -> None:
    """Import an HWAssistant snapshot into the battle corpus."""
    from datetime import datetime, timedelta, timezone

    from hw_genie.commands.battle import (
        parse_battle_types,
        run_battle_import_hwa,
    )

    alias = resolve_account(args.account)
    since = None
    since_arg = getattr(args, "since", None)
    if since_arg:
        try:
            since = datetime.strptime(since_arg, "%Y-%m-%d").replace(
                tzinfo=timezone.utc
            )
        except ValueError:
            print("Error: --since must be YYYY-MM-DD", file=sys.stderr)
            sys.exit(2)
    else:
        days = getattr(args, "days", None)
        days = 90 if days is None else days
        if days > 0:
            since = datetime.now(timezone.utc) - timedelta(days=days)

    types = parse_battle_types(args.types)
    # run_battle_import_hwa owns the sync: it skips the per-connection
    # sync for the batch and syncs once when the import ends (including
    # after a failure), so the handler must not sync a second time.
    run_battle_import_hwa(
        alias,
        args.source,
        types=types,
        since=since,
        offset=getattr(args, "offset", 0),
        limit=getattr(args, "limit", None),
        batch_size=args.batch_size,
        dry_run=bool(args.dry_run),
        as_json=bool(args.json),
        no_sync=bool(getattr(args, "no_sync", False)),
    )


def cmd_battle_watch(args: argparse.Namespace) -> None:
    """Poll arena/grand replays and import new battles."""
    from hw_genie.commands.battle import (
        parse_battle_types,
        run_battle_watch,
    )

    alias = resolve_account(args.account)
    client = HWClient(_ensure_session(args, alias))
    types = parse_battle_types(args.types)
    prune = bool(getattr(args, "prune", False))
    keep_days = int(getattr(args, "keep_days", 90) or 0)
    passes = run_battle_watch(
        client,
        alias,
        types=types,
        interval=args.interval,
        limit=args.limit,
        offset=getattr(args, "offset", 0),
        once=bool(args.once),
        prune=prune,
        keep_days=keep_days,
        as_json=bool(args.json),
    )
    if args.once and passes:
        results = passes[-1].get("results", {})
        if any("error" in result for result in results.values()):
            raise HWCliError("battle watch reported errors in final pass")


def cmd_battle_prune(args: argparse.Namespace) -> None:
    """Delete old battle-corpus rows (and comparisons)."""
    from datetime import datetime, timedelta, timezone

    from hw_genie.commands.battle import run_battle_prune

    # The battle corpus is shared by every account, so ``-a/--account``
    # cannot scope the deletion. Reject it loudly: silently pruning all
    # accounts after the user asked for one would delete data they never
    # targeted.
    if getattr(args, "account", None):
        print(
            "Error: battle prune is corpus-wide; --account is not supported "
            "(omit -a/--account to prune the shared battle corpus).",
            file=sys.stderr,
        )
        sys.exit(2)

    # Deletion is opt-in: without --execute the command only reports what
    # would be deleted (project rule: destructive operations default to a
    # dry run). An explicit --dry-run wins even if --execute is also given.
    execute = bool(getattr(args, "execute", False)) and not bool(
        getattr(args, "dry_run", False)
    )
    dry_run = not execute
    before = None
    if getattr(args, "before", None):
        try:
            before = datetime.strptime(args.before, "%Y-%m-%d").replace(
                tzinfo=timezone.utc
            )
        except ValueError:
            print("Error: --before must be YYYY-MM-DD", file=sys.stderr)
            sys.exit(2)
    else:
        days = getattr(args, "days", None)
        days = 90 if days is None else days
        if days == 0 and not dry_run:
            print(
                "WARNING: --days 0 deletes ALL battle rows in the corpus",
                file=sys.stderr,
            )
        before = datetime.now(timezone.utc) - timedelta(days=days)

    run_battle_prune(
        before,
        dry_run=dry_run,
        as_json=bool(args.json),
    )


def cmd_chat(args: argparse.Namespace) -> None:
    """チャット履歴（chatGetAll）または個人チャットの会話一覧（chatGetTalks）の取得・表示"""
    from hw_genie.commands.chat import run_chat

    # account は一度だけ resolve し、headers 取得と run_chat へ同じ値を渡す（二重呼び出し解消）
    account = resolve_account(args.account or None)
    headers = _ensure_session(args, account)
    client = HWClient(headers)

    result = run_chat(
        client,
        account_alias=account,
        chat_type=args.type,
        count=args.count,
        raw=bool(args.raw),
        json_output=bool(args.json),
        last_id=getattr(args, "last_id", None),
        user_id=getattr(args, "user_id", None),
    )
    # 失敗時は例外で終了する（空チャットは success=True なので正常終了）
    if hasattr(result, "success") and not result.success:
        raise HWCliError("chat request failed")


def _challenge_client(account: str) -> HWClient:
    """Build an authenticated client for an already-resolved account alias."""
    headers = _load_session_headers(account)
    if not headers:
        raise SessionNotFoundError(
            f"Session not found for account '{account}'. "
            "Please provide a valid curl with --curl."
        )
    return HWClient(headers)


def cmd_challenge_send(args: argparse.Namespace) -> None:
    """Send a friendly personal-chat challenge (chatSendChallenge)."""
    from hw_genie.commands.challenge import run_challenge_send

    account = resolve_account(args.account)
    client = _challenge_client(account)
    run_challenge_send(
        client,
        account,
        args.user_id,
        args.type,
        args.heroes,
        dry_run=bool(args.dry_run),
    )


def cmd_challenge_accept(args: argparse.Namespace) -> None:
    """Battle the newest pending challenge (chatAcceptChallenge)."""
    from hw_genie.commands.challenge import run_challenge_accept

    account = resolve_account(args.account)
    client = _challenge_client(account)
    run_challenge_accept(
        client,
        account,
        args.user_id,
        message_id=args.message_id,
        heroes=args.heroes,
        count=args.count,
        sent=bool(args.sent),
        dry_run=bool(args.dry_run),
    )


def cmd_challenge_list(args: argparse.Namespace) -> None:
    """List challenge messages and messageIds in one personal thread."""
    from hw_genie.commands.challenge import run_challenge_list

    account = resolve_account(args.account)
    client = _challenge_client(account)
    run_challenge_list(
        client,
        account,
        args.user_id,
        count=args.count,
        json_output=bool(args.json),
    )


def cmd_challenge_config(args: argparse.Namespace) -> None:
    """Show or update the per-account challenge target (challenge_defaults)."""
    from hw_genie.commands.challenge import (
        clear_challenge_defaults,
        load_challenge_defaults,
        set_challenge_defaults,
    )

    account = resolve_account(args.account)
    if args.clear and (args.user_id is not None or args.type is not None):
        print(
            "Error: --clear cannot be combined with --user-id/--type.",
            file=sys.stderr,
        )
        sys.exit(2)
    _require_registered_account(account)
    if args.clear:
        clear_challenge_defaults(account)
        print(f"ℹ️  Cleared challenge_defaults for {account}.")
        return
    if args.user_id is not None or args.type is not None:
        defaults = set_challenge_defaults(
            account, user_id=args.user_id, challenge_type=args.type
        )
        print(f"ℹ️  challenge_defaults for {account}: {json.dumps(defaults, ensure_ascii=False)}")
        return
    defaults = load_challenge_defaults(account)
    body = json.dumps(defaults, ensure_ascii=False) if defaults else "(none)"
    print(f"ℹ️  challenge_defaults for {account}: {body}")


def cmd_challenge_battle(args: argparse.Namespace) -> None:
    """Send a challenge and battle it (same account or another registered account)."""
    from hw_genie.commands.challenge import (
        run_challenge_battle,
        run_challenge_self_battle,
    )

    if args.accept_account is not None and not str(args.accept_account).strip():
        print("Error: --accept-account must not be blank.", file=sys.stderr)
        sys.exit(2)
    sender_account = resolve_account(args.account)
    sender_client = _challenge_client(sender_account)
    if args.accept_account is not None:
        accept_account = resolve_account(args.accept_account)
        run_challenge_battle(
            sender_client,
            sender_account,
            _challenge_client(accept_account),
            accept_account,
            challenge_type=args.type,
            heroes=args.heroes,
            accept_heroes=args.accept_heroes,
            dry_run=bool(args.dry_run),
            wait_seconds=float(args.wait),
        )
    else:
        run_challenge_self_battle(
            sender_client,
            sender_account,
            args.user_id,
            challenge_type=args.type,
            heroes=args.heroes,
            accept_heroes=args.accept_heroes,
            dry_run=bool(args.dry_run),
            wait_seconds=float(args.wait),
        )


def cmd_quests(args: argparse.Namespace) -> None:
    """クエスト（デイリー等）の取得・表示"""
    from hw_genie.commands.quests import (
        GUILD_GLYPH_DEFAULTS_KEY,
        QUEST_GUILD_DEFAULTS_KEY,
        classify_quest,
        edit_quest_defaults_interactive,
        ensure_guild_glyph_defaults,
        ensure_quest_defaults,
        ensure_quest_guild_defaults,
        run_quest_execute,
        run_quest_status,
        set_guild_glyph_defaults,
        set_quest_defaults,
        set_quest_guild_defaults,
    )

    account = resolve_account(args.account)

    # quest_defaults を対話的に編集する（番号選択ウィザード）。
    # DB 内の設定編集のみなので認証セッションは不要（_ensure_session 前に処理）。
    # ただし未登録アカウントは他オプションと同じ「Session not found」文言で
    # 前置きを揃える（auth での登録を促す）。
    if getattr(args, "edit_defaults", False):
        from hw_genie.core.session_manager import SessionManager

        if not SessionManager.load(account):
            raise SessionNotFoundError(
                f"Session not found for account '{account}'. "
                "Please provide a valid curl with --curl."
            )
        edit_quest_defaults_interactive(account)
        return

    headers = _ensure_session(args, account)
    client = HWClient(headers)

    # quest_defaults / quest_guild_defaults を初期化する（QUEST_OPERATIONS 登録済み
    # クエスト + ギルドクエスト設定を enabled:false で投入）
    if args.init_defaults:
        defaults = ensure_quest_defaults(account)
        print(f"ℹ️  Initialized quest_defaults for {account}:")
        for qid in sorted(defaults):
            category, name = classify_quest(qid)
            print(f"    - {qid} ({name}) enabled={defaults[qid].get('enabled', False)}")
        guild_defaults = ensure_quest_guild_defaults(account)
        print(f"ℹ️  Initialized {QUEST_GUILD_DEFAULTS_KEY} for {account}:")
        print(f"    - guild quests (Sparks of Power) enabled={guild_defaults.get('enabled', False)}")
        glyph_defaults = ensure_guild_glyph_defaults(account)
        print(f"ℹ️  Initialized {GUILD_GLYPH_DEFAULTS_KEY} for {account}:")
        print(
            f"    - guild glyph activity enabled={glyph_defaults.get('enabled', False)}"
            f" (heroId={glyph_defaults.get('heroId')} tier={glyph_defaults.get('tier')})"
        )
        return

    # アカウント固有の操作引数上書き（quest_defaults / quest_guild_defaults /
    # guild_glyph_defaults）を 1 件登録する
    if args.set_default:
        quest_id, key, value = args.set_default
        if str(quest_id) == "guild":
            stored = set_quest_guild_defaults(account, key, value)
            print(f"ℹ️  Registered quest_guild_defaults[{key}] = {stored} ({type(stored).__name__}) for {account}")
        elif str(quest_id) == "glyph":
            try:
                stored = set_guild_glyph_defaults(account, key, value)
            except ValueError as exc:
                raise HWCliError(str(exc)) from exc
            print(f"ℹ️  Registered guild_glyph_defaults[{key}] = {stored} ({type(stored).__name__}) for {account}")
        else:
            stored = set_quest_defaults(account, int(quest_id), key, value)
            _, name = classify_quest(int(quest_id))
            print(f"ℹ️  Registered quest_defaults[{quest_id} ({name})][{key}] = {stored} ({type(stored).__name__}) for {account}")
        return

    if args.execute or args.dry_run:
        _, failed, _ = run_quest_execute(
            client,
            account_alias=args.account,
            dry_run=bool(args.dry_run),
            confirm=bool(args.yes),
        )
        if failed:
            raise HWCliError(f"{len(failed)} quest operation(s) failed")
        return

    run_quest_status(
        client,
        account_alias=args.account,
        show_all=args.show_all,
        raw=args.raw,
        category=args.category,
        as_json=getattr(args, "json", False),
    )


def cmd_daily(args: argparse.Namespace) -> None:
    """デイリーレイド実行"""
    headers = None
    item_payload = {}
    # curl 登録で確定した実名（-a 未指定時に account として伝播させる）
    curl_player_name = None

    # curlコマンドから情報を抽出
    if args.curl:
        # 1. 認証ヘッダーを抽出してセッションを更新
        auth_headers = extract_headers_from_curl(args.curl)
        if auth_headers:
            info = update_session_with_headers(auth_headers, args.account or None)
            if info["status"] == "success":
                headers = info["headers"]
                curl_player_name = info["player"].name
                print(f"Successfully updated session for {info['player'].name} from curl.")
            else:
                print(f"Warning: Could not update session from curl: {info.get('message')}")

        # 2. アイテムレイド用ペイロードを抽出
        extracted_payload = extract_payload_from_curl(args.curl)
        if not extracted_payload:
            raise CurlExtractionError(
                "Could not extract JSON payload from the provided curl command."
            )
        item_payload = extracted_payload

    # セッション情報の読み込み（curlがない場合、または抽出に失敗した場合）
    if not headers:
        headers = _ensure_session(args)

    client = HWClient(headers)
    run_daily_raid(
        client,
        item_payload=item_payload,
        account_alias=args.account or curl_player_name,
        item_max_iterations=args.iterations,
    )


_sync_failure_state = threading.local()


def consume_sync_replica_failure() -> str | None:
    """Return and clear the last masked ``_sync_replica`` failure message."""
    failure = getattr(_sync_failure_state, "last_failure", None)
    _sync_failure_state.last_failure = None
    return failure if isinstance(failure, str) else None


def _sync_replica(quiet: bool = False) -> bool:
    """Sync the local Turso replica with the remote cloud database.

    Returns ``True`` when a replica was synced (or the engine has nothing to
    sync) and ``False`` when sync processing failed. Failures during sync
    processing are reported to stderr (stdout stays clean) with the masked
    exception detail passed through ``append_replica_recovery_guidance`` using
    sync-context replica assumptions, so stale/corrupt errors include
    ``hw-genie sync --rebuild`` guidance. Failures in imports or
    ``ensure_env_loaded()`` propagate as exceptions before the sync try block.
    ``quiet`` suppresses only success/status stdout lines, so callers such as
    ``commands/battle.py``'s ``_sync_replica_once`` keep stdout JSON-clean. The
    last masked failure message is retained per thread as a string (raw
    exceptions and tokens are never stored) and cleared at the very start of
    each call before imports/env loading; ``consume_sync_replica_failure``
    retrieves and clears it.
    """
    _sync_failure_state.last_failure = None
    from hw_genie.core.database import (
        _remote_url_from_database_url,
        append_replica_recovery_guidance,
        ensure_env_loaded,
        mask_sensitive,
    )

    ensure_env_loaded()
    suffix = ""

    try:
        from hw_genie.core.database import (
            get_engine,
            get_write_engine,
            sync_engine_once,
        )

        read_engine = get_engine()
        write_engine = get_write_engine()
        # 隔離ライターレプリカ構成では、書き込み側の未 push 変更を先に
        # 反映してから読み取りレプリカを pull する。
        engines = (
            [write_engine, read_engine]
            if write_engine is not read_engine
            else [read_engine]
        )
        synced = False
        for engine in engines:
            if sync_engine_once(engine, raise_errors=True, attempts=5):
                synced = True
        if synced and not quiet:
            db_url = os.environ.get("DATABASE_URL", "")
            # build_database_config と同じ優先順位: リモートURLの DATABASE_URL が
            # あれば TURSO_SYNC_URL より優先される。
            if _remote_url_from_database_url(db_url) is not None:
                source = db_url
            else:
                source = os.environ.get("TURSO_SYNC_URL") or db_url
            label = mask_sensitive(source)
            suffix = f" ({label})" if label else ""
    except Exception as e:
        message = append_replica_recovery_guidance(
            f"✗ Sync failed: {mask_sensitive(str(e))}",
            e,
            assume_replica=True,
        )
        _sync_failure_state.last_failure = message
        print(message, file=sys.stderr)
        return False

    if not synced:
        if not quiet:
            print("Nothing to sync: the engines are not Turso Sync replicas.")
        return True

    if not quiet:
        print(f"✓ Local replica synced with Turso cloud{suffix}")
    return True


def cmd_sync(args: argparse.Namespace) -> None:
    """Sync the local Turso replica with the remote cloud database."""
    if getattr(args, "rebuild", False):
        from hw_genie.core.database import mask_sensitive, rebuild_local_replica

        try:
            moved = rebuild_local_replica()
        except Exception as e:
            raise HWCliError(
                f"replica rebuild failed: {mask_sensitive(str(e))}"
            ) from e
        if moved:
            print(f"✓ Moved {len(moved)} replica file(s) to backup:")
            for source, backup in moved:
                print(f"  {source} -> {backup}")
        else:
            print(
                "No local replica files found to back up; "
                "the next sync will bootstrap a fresh replica."
            )
    if not _sync_replica(quiet=False):
        raise HWCliError("replica sync failed")


def cmd_db_check(args: argparse.Namespace) -> None:
    """全アカウントの account_configs に壊れた JSON が無いか検査する。

    ``get_data`` は壊れた行を（警告付きで）スキップして読み取りを続行する
    ため、破損があっても multi / auth / quests 等は落ちない。その代わり、
    どこが破損しているかを確認する手段として本コマンドを提供する。
    壊れた行が 1 つでも見つかれば exit code 1 を返す。
    """
    from hw_genie.core.session_manager import SessionManager

    broken = SessionManager.repo.check_configs()
    if getattr(args, "json", False):
        print(json.dumps({"broken": broken}, ensure_ascii=False, indent=2))
        if broken:
            sys.exit(1)
        return
    if not broken:
        print("✓ No broken config JSON found.")
        return

    print(f"✗ {len(broken)} broken config JSON row(s) found:")
    for item in broken:
        print(
            f"  - account={item['account']} key={item['key']} "
            f"error={item['error']}"
        )
    sys.exit(1)


def _multi_headers_ready(headers: object) -> bool:
    """True when stored headers exist and carry at least one ``x-auth-*`` key.

    Thin wrapper over :func:`runner.multi_headers_ready` (the canonical
    implementation). Presence gate only: the full header contract lives in
    ``auth_server.REQUIRED_HEADER_KEYS`` (all six keys required for bridge
    calls); preflight deliberately accepts any single ``x-auth-*`` key so a
    partially-synced session still reaches a worker and fails loudly at the
    first API call instead of being misreported as missing. Non-dict /
    empty-dict headers are never ready (boundary: ``None``, ``{}``,
    ``{"content-type": ...}`` → ``False``).
    """
    return bool(_runner_headers_ready(headers))


def _preflight_multi_accounts(
    accounts: list[str],
) -> tuple[list[str], dict[str, tuple[object | None, BaseException | None]]]:
    """Split ``accounts`` into ``(ready, prefailed)`` without any network I/O.

    Thin wrapper over :func:`runner.preflight_multi_accounts` (the
    canonical implementation; kept here so existing ``main.*`` references
    and patches keep working). See the runner docstring for the contract:
    presence-only check of ``x-auth-*`` keys, missing accounts become
    ``Session not found`` failures, and a stored-but-expired session is
    *not* detectable here — expiry only surfaces at the first API call as
    :class:`HWAuthError`.
    """
    return _runner_preflight(accounts)


def _preflight_web_gift_accounts(
    accounts: list[str],
) -> tuple[
    list[str],
    dict[str, tuple[object | None, BaseException | None]],
    dict[str, str],
]:
    """Preflight for ``web-gift``: resolve registered aliases without sessions.

    ``web-gift`` only reads the local catalog and needs no game session headers,
    so it validates that each alias is registered instead of requiring stored
    session headers. Unregistered aliases become per-account failures. Returns
    ``(ready_canonical_aliases, prefailed_by_trimmed_input,
    canonical_by_trimmed_input)`` so the caller preserves input order without
    re-resolving ambiguous case variants.
    """
    from hw_genie.core.client import resolve_registered_account

    ready: list[str] = []
    seen_canonical: set[str] = set()
    seen_prefailed: set[str] = set()
    prefailed: dict[str, tuple[object | None, BaseException | None]] = {}
    canonical_by_input: dict[str, str] = {}
    for raw in accounts or []:
        acc = str(raw).strip()
        normalized = acc.lower()
        try:
            canonical = resolve_registered_account(acc)
        except Exception as exc:  # noqa: BLE001 - per-account failure
            if normalized not in seen_prefailed:
                seen_prefailed.add(normalized)
                prefailed[acc] = (None, exc)
            continue
        canonical_by_input[acc] = canonical
        if canonical in seen_canonical:
            continue
        seen_canonical.add(canonical)
        ready.append(canonical)
    return ready, prefailed, canonical_by_input


def _is_interrupted_account(mode: str, result: object | None, err: BaseException | None) -> bool:
    """True when the account's run-log ``interrupted`` flag is set.

    The flag marks cooperative-cancel-shaped outcomes independently of the
    ok/failure judgement (see ``_run_log_account_failure``): ToE/Invasion
    accept interrupt-shaped errors and ``interrupted=True`` summaries/results,
    while ``asgard-raid`` marks cancelled-slot results and failed
    unresolved-cancel results as ``interrupted=True``. In ``asgard-raid``,
    among cancellation-derived outcomes, ok judgement accepts only
    cancelled-slot results (unresolved-cancel remains failed). The runner's dedicated pending-interrupt marker sets the flag in
    every mode, but ok judgement accepts it only in ToE / Invasion /
    ``asgard-raid``, and in ``skill-up --watch`` when ``allow_pending_interrupt``
    is passed to the failure helpers (otherwise pending markers are failed
    with ``interrupted=True``). Plain worker ``InterruptedError`` is a real
    failure for ``asgard-raid`` and ``skill-up``.
    Details: ``.agents/skills/asgard-raid/SKILL.md``.
    """
    if _is_pending_interrupt_exc(err):
        return True
    if mode in ("toe", "invasion") and _is_toe_interrupt_exc(err):
        return True
    if (
        mode == "toe"
        and isinstance(result, dict)
        and bool(result.get("interrupted"))
    ):
        return True
    if mode == "invasion" and bool(getattr(result, "interrupted", False)):
        return True
    if mode == "asgard-raid" and bool(getattr(result, "interrupted", False)):
        return True
    return False


def _find_multi_mode_index(argv: list[str], mode: str | None = None) -> int | None:
    """Return the index of the multi mode token in ``argv``, or ``None``.

    Top-level options before ``multi`` and multi-body options before
    the mode are skipped. With ``mode=None`` any known mode matches.
    """
    targets = (mode,) if mode is not None else _MULTI_MODES
    i = 0
    while i < len(argv) and argv[i] != "multi":
        tok = argv[i]
        if tok == "--":
            i += 1
            continue
        if tok in ("-a", "--account", "--parallel", "-p"):
            i += 2
            continue
        if (
            tok in ("--debug", "--quiet", "-h", "--help", "--version")
            or tok.startswith("--account=")
            or tok.startswith("--parallel=")
            or (tok.startswith("-a") and len(tok) > 2)
            or (tok.startswith("-p") and len(tok) > 2)
        ):
            i += 1
            continue
        return None
    if i >= len(argv):
        return None
    i += 1
    while i < len(argv):
        tok = argv[i]
        if tok in targets:
            return i
        if tok == "--":
            i += 1
            continue
        if tok in ("--parallel", "-p"):
            i += 2
            continue
        if (
            tok in ("--debug", "--quiet", "-h", "--help")
            or tok.startswith("--parallel=")
            or (tok.startswith("-p") and len(tok) > 2)
        ):
            i += 1
            continue
        return None
    return None


def _strip_multi_accounts(argv: list[str], mode: str) -> list[str] | None:
    """Return ``argv`` without account tokens after the multi mode.

    Option values are kept. Returns ``None`` when the mode token or the
    mode leaf parser cannot be located.
    """
    try:
        mode_idx = _find_multi_mode_index(argv, mode)
        if mode_idx is None:
            return None
        multi_parser = _subparser_choices(_build_parser()).get("multi")
        if multi_parser is None:
            return None
        leaf = _subparser_choices(multi_parser).get(mode)
        if leaf is None:
            return None
        opt_map = _option_map(leaf)
        for opt, existing_action in _option_map(multi_parser).items():
            opt_map.setdefault(opt, existing_action)
        kept = list(argv[: mode_idx + 1])
        rest = argv[mode_idx + 1 :]
        j = 0
        while j < len(rest):
            tok = rest[j]
            if tok == "--":
                break
            if tok.startswith("--"):
                name, eq, _val = tok.partition("=")
                action = opt_map.get(name)
                kept.append(tok)
                j += 1
                if action is not None and not eq:
                    count = _consume_plain_values(action, rest[j:])
                    kept.extend(rest[j : j + count])
                    j += count
                continue
            if _is_option_like(tok):
                action = opt_map.get(tok[:2])
                kept.append(tok)
                j += 1
                if action is not None and len(tok) == 2:
                    count = _consume_plain_values(action, rest[j:])
                    kept.extend(rest[j : j + count])
                    j += count
                continue
            j += 1
        return kept
    except Exception:  # noqa: BLE001 - rerun hint is best-effort
        return None


def _print_failed_accounts(args: argparse.Namespace, account_logs: list[dict]) -> None:
    """Print failed account names and a rerun command when available."""
    failed_accounts = [
        entry["account"]
        for entry in account_logs
        if isinstance(entry, dict) and not entry.get("ok", True)
    ]
    if not failed_accounts:
        return
    print(f"{Emojis.WARNING}Failed account(s): {', '.join(failed_accounts)}")
    rerun = _multi_rerun_line(
        getattr(args, "_cli_argv", None),
        getattr(args, "mode", ""),
        failed_accounts,
    )
    if rerun:
        print(f"Rerun failed account(s): {rerun}")


def _multi_rerun_line(argv: list[str] | None, mode: str, failed_accounts: list[str]) -> str | None:
    """Build the rerun command for ``failed_accounts``, or ``None``."""
    stripped = _strip_multi_accounts(argv, mode) if argv else None
    if stripped is None:
        return None
    separator = (
        ["--"]
        if any(a.startswith("-") and a != "-" for a in failed_accounts)
        else []
    )
    return shlex.join(["hw-genie", *stripped, *separator, *failed_accounts])


def _persist_multi_player_statuses(
    results: dict[str, tuple[object | None, BaseException | None]],
) -> None:
    """Persist valid player statuses collected by multi daily/full in one write."""
    from datetime import datetime, timezone

    from hw_genie.core.session_manager import SessionManager

    statuses: dict[str, dict[str, Any]] = {}
    for account, (result, error) in results.items():
        if error is not None or not isinstance(result, DailyRunResult):
            continue
        status = result.status
        if not isinstance(status, PlayerStatus) or not status.is_valid:
            continue
        statuses[account] = status.to_dict()
    if not statuses:
        return
    try:
        SessionManager.update_player_statuses(
            statuses, datetime.now(timezone.utc).isoformat()
        )
    except Exception as exc:  # best-effort: never fail the run for cache persistence
        print(
            f"Warning: failed to save player statuses: {str(exc) or type(exc).__name__}",
            file=sys.stderr,
        )


def _failure_account_entries(
    mode: str,
    results: dict[str, tuple[object | None, BaseException | None]],
    error_summary: str,
    accounts: Sequence[str] | None = None,
) -> list[dict]:
    """Build all-failed run-log entries when summary construction fails."""
    ordered_accounts = list(accounts) if accounts is not None else list(results)
    seen = set(ordered_accounts)
    for acc in results:
        if acc not in seen:
            ordered_accounts.append(acc)
            seen.add(acc)
    entries: list[dict] = []
    for acc in ordered_accounts:
        item = results.get(acc, (None, None))
        try:
            res, err = item
        except Exception:
            res, err = None, None
        try:
            interrupted = _is_interrupted_account(mode, res, err)
        except Exception:
            interrupted = False
        entries.append(
            {
                "account": acc,
                "ok": False,
                "error": error_summary,
                "interrupted": interrupted,
            }
        )
    return entries


def cmd_multi(args: argparse.Namespace) -> None:
    """Run a routine against all accounts inside a single process (mode-specific concurrency)."""
    import traceback
    from datetime import datetime, timezone

    from hw_genie.core.run_log import OutputCapture, record_run_log
    from hw_genie.runner import (
        arena_watch_routine,
        asgard_raid_routine,
        asgard_shop_routine,
        battle_import_routine,
        challenge_routine,
        consumable_routine,
        daily_routine,
        fates_wish_routine,
        full_routine,
        gift_reset_routine,
        gift_up_routine,
        invasion_routine,
        is_cancelled,
        list_account_aliases,
        power_tournament_routine,
        quests_routine,
        request_cancel,
        reset_cancel,
        seers_game_routine,
        skill_up_routine,
        skill_up_watch_routine,
        summarize_arena_watch,
        summarize_asgard_raid,
        summarize_asgard_shop,
        summarize_battle,
        summarize_challenge,
        summarize_consumable,
        summarize_fates_wish,
        summarize_gift,
        summarize_invasion,
        summarize_power_tournament,
        summarize_quests,
        summarize_seers_game,
        summarize_skill,
        summarize_toe,
        summarize_web_gifts,
        toe_routine,
        web_gift_status_routine,
    )

    mode = args.mode
    accounts = args.accounts
    if accounts:
        accounts = list(accounts)
    else:
        accounts = list_account_aliases()
    # Duplicate aliases collapse to first-seen order (spec: no double-run of
    # the same account; the results dict below could not hold two entries
    # for one key anyway). Empty input is an explicit no-op: no worker is
    # spawned and the run records an ok run-log with zero entries.
    seen: set[str] = set()
    deduped: list[str] = []
    for acc in accounts:
        if acc not in seen:
            seen.add(acc)
            deduped.append(acc)
    accounts = deduped

    dry_run = bool(getattr(args, "dry_run", False))
    _skill_watch = mode == "skill-up" and bool(getattr(args, "watch", False))
    _skill_interval = getattr(args, "interval", None)
    _skill_max_runs = getattr(args, "max_runs", None)
    if mode not in (
        "quests",
        "consumable",
        "seers-game",
        "fates-wish",
        "invasion",
        "gift-up",
        "gift-reset",
        "skill-up",
        "challenge",
        "asgard-raid",
        "power-tournament",
        "arena-watch",
        "web-gift",
    ) and dry_run:
        print(
            "Error: --dry-run is only supported with the 'quests', 'consumable', 'seers-game', "
            "'fates-wish', 'invasion', 'gift-up', 'gift-reset', 'skill-up', 'challenge', 'asgard-raid', "
            "'power-tournament', 'arena-watch' and 'web-gift' modes "
            "(daily/full/asgard-shop/toe/battle routines always execute their operations).",
            file=sys.stderr,
        )
        sys.exit(2)

    if (
        mode == "asgard-raid"
        and getattr(args, "parallel", None) is not None
        and args.parallel < 1
    ):
        print(
            "Error: multi asgard-raid --parallel must be 1 or more "
            "(the default is 1 and HW_MAX_PARALLEL is ignored).",
            file=sys.stderr,
        )
        sys.exit(2)

    if mode in ("gift-up", "gift-reset", "skill-up") and not dry_run and not getattr(args, "yes", False):
        # multi は非対話なので確認プロンプトが無く、資源は全アカウント分を
        # 一度に動かす。既存モードの `enabled` 相当の明示ゲートとして --yes を要求する。
        if _skill_watch:
            print(
                f"Error: multi {mode} --watch changes every selected account without asking. "
                "Add --yes to run it.",
                file=sys.stderr,
            )
        else:
            print(
                f"Error: multi {mode} changes every selected account without asking. "
                "Add --yes to run it, or --dry-run to see the plan first.",
                file=sys.stderr,
            )
        sys.exit(2)

    if mode == "challenge" and not dry_run and not getattr(args, "yes", False):
        # 各アカウントから対象プレイヤーへ実メッセージを送るため、gift 系と同じ
        # 明示ゲートを要求する（--dry-run は読み取りのみ）。
        print(
            "Error: multi challenge sends a challenge from every selected account. "
            "Add --yes to run it, or --dry-run to see the plan first.",
            file=sys.stderr,
        )
        sys.exit(2)

    if mode == "asgard-raid" and not dry_run and not getattr(args, "yes", False):
        # 各アカウントでボス攻撃回数を消費するため、gift/challenge と同じ
        # 明示ゲートを要求する（--dry-run は計画表示のみ）。
        print(
            "Error: multi asgard-raid spends boss attempts on every selected account. "
            "Add --yes to run it, or --dry-run to see the plan first.",
            file=sys.stderr,
        )
        sys.exit(2)

    # 既定は dry-run。``--dry-run`` は引数順に関係なく ``--execute`` より優先する。
    arena_execute = bool(getattr(args, "execute", False)) and not dry_run
    if mode == "arena-watch":
        if arena_execute and not getattr(args, "yes", False):
            # 各アカウントで arenaAttack を送るため、gift/challenge と同じ
            # 明示ゲートを要求する（--dry-run は送信しない）。
            print(
                "Error: multi arena-watch sends arenaAttack from every selected account. "
                "Add --yes to run it, or --dry-run to see the plan first.",
                file=sys.stderr,
            )
            sys.exit(2)

    if mode == "challenge" and getattr(args, "challenge_user_id", None) is not None:
        from hw_genie.commands.challenge import ChallengeError, validate_user_id

        try:
            validate_user_id(args.challenge_user_id)
        except ChallengeError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            sys.exit(2)

    # `--limit` と gift 系フラグの検証はモードごとに意味のあるものだけ行う（他モードで
    # `--limit 0` 等を渡しても無意味な検証を発火させない）。`--limit` は
    # `gift-up` / `gift-reset` / `skill-up` で共通、`--max-power` は `gift-reset`
    # 専用フラグなので、`gift-up` で明示された場合は worker 起動前に拒否する
    # （`--lib` / `--method` / `--pick` と同じ「意味のある場所で受け付ける」
    # 一貫性。黙って無視すると閾値なしで全ヒーロー MAX に走ってしまう）。
    _limit = getattr(args, "limit", None)
    _gift_max_power = getattr(args, "max_power", None)
    if mode in ("gift-up", "gift-reset", "skill-up"):
        if _limit is not None and _limit < 1:
            print("Error: --limit must be 1 or more", file=sys.stderr)
            sys.exit(2)
        if mode == "gift-up" and _gift_max_power is not None:
            print(
                "Error: --max-power is only meaningful for the 'gift-reset' mode. "
                "'gift-up' maxes heroes (strongest first) as far as the coins allow "
                "and never applies a power threshold.",
                file=sys.stderr,
            )
            sys.exit(2)
        if mode == "gift-reset" and _gift_max_power is not None and _gift_max_power < 0:
            print("Error: --max-power must be 0 or more", file=sys.stderr)
            sys.exit(2)
        if mode == "skill-up":
            if _skill_watch and dry_run:
                print(
                    "Error: --watch cannot be combined with --dry-run",
                    file=sys.stderr,
                )
                sys.exit(2)
            if not _skill_watch and _skill_interval is not None:
                print("Error: --interval requires --watch", file=sys.stderr)
                sys.exit(2)
            if not _skill_watch and _skill_max_runs is not None:
                print("Error: --max-runs requires --watch", file=sys.stderr)
                sys.exit(2)
            if _skill_interval is not None and _skill_interval < 1:
                print(
                    "Error: --interval must be 1 or more (minutes)",
                    file=sys.stderr,
                )
                sys.exit(2)
            if _skill_max_runs is not None and _skill_max_runs < 1:
                print("Error: --max-runs must be 1 or more", file=sys.stderr)
                sys.exit(2)

    if mode == "invasion":
        if getattr(args, "max_wins", None) is not None and not getattr(args, "farm", False):
            print("Error: --max-wins requires --farm", file=sys.stderr)
            sys.exit(2)

    if mode == "quests":
        routine = quests_routine(dry_run=dry_run)
        # dry-run は計画表示のため逐次実行（出力がアカウント順に並び、確認しやすい）
        max_parallel = 1 if dry_run else args.parallel
    elif mode == "seers-game":
        # 単体ハンドラと同じ共有バリデータで、最初の API 呼び出しより前に
        # 検査する（不正値は stderr + exit 2）。
        from hw_genie.commands.seers_game import validate_seers_args as _validate_seers

        _pick, _max_games = _validate_seers(
            getattr(args, "pick", 2), getattr(args, "max_games", None)
        )
        routine = partial(
            seers_game_routine,
            pick=_pick,
            max_games=_max_games,
            dry_run=dry_run,
        )
        # dry-run は read-only の計画表示のため逐次実行
        max_parallel = 1 if dry_run else args.parallel
    elif mode == "fates-wish":
        routine = partial(fates_wish_routine, dry_run=dry_run)
        # dry-run は read-only の計画表示のため逐次実行
        max_parallel = 1 if dry_run else args.parallel
    elif mode == "invasion":
        _chapter = getattr(args, "chapter_id", None)
        routine = partial(
            invasion_routine,
            dry_run=dry_run,
            chapter_id=int(_chapter) if _chapter else None,
            engine=getattr(args, "engine", "hybrid") or "hybrid",
            auth_server_url=getattr(
                args, "auth_server_url", _DEFAULT_AUTH_SERVER_URL
            ),
            stop_before_last=bool(getattr(args, "stop_before_last", False)),
            surrender_before_last=bool(getattr(args, "surrender_before_last", False)),
            farm=bool(getattr(args, "farm", False)),
            max_wins=getattr(args, "max_wins", None),
            battle_delay=getattr(args, "battle_delay", None),
        )
        # dry-run は read-only の計画表示のため逐次実行
        max_parallel = 1 if dry_run else args.parallel
    elif mode == "power-tournament":
        _top = int(getattr(args, "top", POWER_TOURNAMENT_DEFAULT_TOP))
        if not 1 <= _top <= POWER_TOURNAMENT_MAX_TOP:
            print(
                f"Error: --top must be between 1 and {POWER_TOURNAMENT_MAX_TOP}",
                file=sys.stderr,
            )
            sys.exit(2)
        routine = power_tournament_routine(top=_top, dry_run=dry_run)
        max_parallel = 1 if dry_run else args.parallel
    elif mode == "challenge":
        routine = challenge_routine(
            user_id=getattr(args, "challenge_user_id", None),
            challenge_type=getattr(args, "challenge_type", None),
            wait_seconds=float(getattr(args, "challenge_wait", 10)),
            dry_run=dry_run,
        )
        max_parallel = 1 if dry_run else args.parallel
    elif mode == "web-gift":
        routine = web_gift_status_routine
        max_parallel = 1 if dry_run else args.parallel
    elif mode == "asgard-shop":
        routine = asgard_shop_routine(gold_buffs=args.gold_buffs)
        max_parallel = args.parallel
    elif mode == "asgard-raid":
        routine = asgard_raid_routine(dry_run=dry_run)
        # Boss battles against one guild boss contend on the server when
        # accounts run together (unresolved end responses), so serialize
        # accounts by default; an explicit --parallel overrides it for a
        # real run while --dry-run always serializes.
        max_parallel = 1 if dry_run or args.parallel is None else args.parallel
    elif mode == "arena-watch":
        routine = partial(
            arena_watch_routine,
            team_name=args.team,
            target_heroes=(
                list(args.target_heroes)
                if getattr(args, "target_heroes", None)
                else None
            ),
            interval=int(getattr(args, "interval", 60) or 60),
            max_polls=getattr(args, "max_polls", None),
            once=bool(getattr(args, "once", False)),
            execute=arena_execute,
            capture=bool(getattr(args, "capture", False)),
        )
        # A watch runs for hours, so dry-run and live share the same
        # parallel setting; running dry-run sequentially would stagger the
        # accounts by hours and defeat the comparison.
        max_parallel = args.parallel
    elif mode == "consumable":
        routine = consumable_routine(
            lib_ids=args.lib, method_override=args.method, dry_run=dry_run
        )
        max_parallel = 1 if dry_run else args.parallel
    elif mode == "gift-up":
        routine = gift_up_routine(limit=_limit, dry_run=dry_run)
        # dry-run は read-only の計画表示なので逐次実行（アカウント順に並べる）
        max_parallel = 1 if dry_run else args.parallel
    elif mode == "gift-reset":
        routine = gift_reset_routine(
            max_power=_gift_max_power, limit=_limit, dry_run=dry_run
        )
        max_parallel = 1 if dry_run else args.parallel
    elif mode == "skill-up":
        if _skill_watch:
            routine = skill_up_watch_routine(
                limit=_limit,
                interval_minutes=_skill_interval,
                max_runs=_skill_max_runs,
            )
        else:
            routine = skill_up_routine(limit=_limit, dry_run=dry_run)
        max_parallel = 1 if dry_run else args.parallel
    elif mode == "toe":
        _max_attempts = getattr(args, "max_attempts", None)
        # Factory probe is suppressed here: the explicit post-preflight
        # probe below runs only when at least one account is ready, so an
        # all-missing/empty run never blocks ~2s on a socket.
        routine = toe_routine(
            engine=getattr(args, "engine", "hybrid") or "hybrid",
            seeds_per_team=int(getattr(args, "seeds", 10) or 10),
            threshold=int(getattr(args, "threshold", 250) or 250),
            auth_server_url=getattr(args, "auth_server_url", _DEFAULT_AUTH_SERVER_URL) or _DEFAULT_AUTH_SERVER_URL,
            max_total_attempts=int(_max_attempts) if _max_attempts is not None else None,
            end_on_loss=_resolve_toe_end_on_loss(args),
            bank_best_loss=_resolve_toe_bank_best_loss(args),
            live_rounds=int(getattr(args, "rounds", 1) or 1),
            progress=_resolve_toe_progress(args),
            probe_bridge=False,
        )
        # daily 等と同様 --parallel 未指定時は HW_MAX_PARALLEL 環境変数に
        # フォールバックする（run_all_accounts 内の resolve_max_parallel が
        # 解決）。bridge の job キューは account 照合＋claimed_by ガード済み
        # のため並列実行可。
        max_parallel = args.parallel
    elif mode == "battle":
        from hw_genie.commands.battle import (
            BattleLogError,
            parse_battle_types,
            validate_battle_limit,
        )

        try:
            battle_types = parse_battle_types(
                getattr(args, "battle_types", "arena,grand"),
                flag="--battle-types",
            )
            battle_limit = validate_battle_limit(
                int(getattr(args, "battle_limit", 20))
            )
        except (BattleLogError, TypeError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            sys.exit(2)
        routine = partial(
            battle_import_routine,
            types=battle_types,
            limit=battle_limit,
        )
        max_parallel = args.parallel
    else:
        routine = partial(
            full_routine if mode == "full" else daily_routine,
            item_max_iterations=getattr(args, "iterations", 9999),
        )
        max_parallel = args.parallel

    # Preflight (network-free): drop accounts without stored sessions before
    # spawning workers; their failure entries merge into the results below so
    # summaries and run-logs report them like any other failure. When every
    # account is missing, no worker is spawned and the run records a failed
    # run-log via the normal path (exit 1). Empty input skips everything and
    # records ok with zero entries (explicit guard below).
    if mode == "web-gift":
        (
            ready_accounts,
            prefailed_results,
            canonical_by_input,
        ) = _preflight_web_gift_accounts(accounts or [])
        # Use canonical aliases for result keys and order (deduped).
        ordered_accounts: list[str] = []
        for acc in accounts or []:
            trimmed = str(acc).strip()
            if trimmed in prefailed_results:
                if trimmed not in ordered_accounts:
                    ordered_accounts.append(trimmed)
                continue
            canonical = canonical_by_input.get(trimmed)
            if canonical and canonical not in ordered_accounts:
                ordered_accounts.append(canonical)
        for canonical in ready_accounts:
            if canonical not in ordered_accounts:
                ordered_accounts.append(canonical)
        accounts = ordered_accounts
    else:
        ready_accounts, prefailed_results = _preflight_multi_accounts(accounts or [])

    if mode == "toe":
        # Post-preflight bridge probe (exactly once, warning-only, never
        # aborts): runs only when at least one account is ready, so empty /
        # all-missing runs skip the ~2s socket probe entirely.
        try:
            _toe_engine = getattr(args, "engine", "hybrid") or "hybrid"
        except Exception:
            _toe_engine = "hybrid"
        if _toe_engine in ("hybrid", "live") and ready_accounts:
            try:
                _toe_url = getattr(args, "auth_server_url", _DEFAULT_AUTH_SERVER_URL) or _DEFAULT_AUTH_SERVER_URL
            except Exception:
                _toe_url = _DEFAULT_AUTH_SERVER_URL
            _probe_bridge: Callable[[str], None] | None
            try:
                from hw_genie.runner import _warn_if_bridge_unreachable as _probe_bridge
            except Exception:
                _probe_bridge = None
            if _probe_bridge is not None:
                _probe_bridge(_toe_url)
        if _toe_engine == "live":
            print(
                f"{Emojis.WARNING}Live ToE: each account's game tab must stay visible/rendering. "
                "Use --parallel 1 (or keep all game windows visible) and enable Auto in the game.",
                flush=True,
            )

    # 実行ログ（run_logs）記録: 実行中の出力をキャプチャし、終了時に 1 レコード
    # 書き込む（best-effort: DB 失敗でも実行自体は落とさない）。
    started_at = datetime.now(timezone.utc)
    capture = OutputCapture()
    results: dict = {}
    # Cooperative Ctrl+C: 1st press sets the shared cancel event so tier/
    # bridge loops stop after the current attempt; 2nd press forces abort.
    reset_cancel()
    try:
        _orig_sigint = signal.getsignal(signal.SIGINT)
    except Exception:  # pragma: no cover - defensive
        _orig_sigint = None
    _sig_state: dict = {"count": 0, "forced": False}

    def _sigint_handler(signum: int, frame: FrameType | None) -> None:  # pragma: no cover - signal path
        if _sig_state["count"] == 0:
            _sig_state["count"] += 1
            try:
                request_cancel()
            except Exception:
                pass
            try:
                print(
                    "\nstopping after current attempt... (press again to force abort)",
                    flush=True,
                )
            except Exception:
                pass
            raise KeyboardInterrupt
        # 2nd press: restore SIG_DFL and force an immediate abort. SIG_DFL
        # ensures any further Ctrl+C during interpreter shutdown terminates
        # via the OS signal instead of raising KeyboardInterrupt inside the
        # ThreadPoolExecutor atexit join ("Exception ignored on threading
        # shutdown"). SystemExit(130) bypasses cooperative partial-result
        # gathering.
        _force_abort_sigint(_sig_state)

    _install_sigint(_sigint_handler)
    try:
        try:
            with capture:
                results = dict(prefailed_results)
                for acc, (_res, _err) in prefailed_results.items():
                    if mode == "web-gift":
                        from hw_genie.commands.web_gifts import sanitize_table_cell

                        lines = str(_err).strip().splitlines() if _err else []
                        detail = lines[0] if lines else type(_err).__name__
                        print(
                            f"{Emojis.WARNING}{sanitize_table_cell(acc)}: "
                            f"{sanitize_table_cell(detail)}",
                            flush=True,
                        )
                    else:
                        print(
                            f"⚠️  Session not found for account '{acc}'. "
                            "Skipping (re-sync via auth-server/curl, then retry).",
                            flush=True,
                        )
                if mode == "web-gift" and not dry_run and ready_accounts:
                    from hw_genie.commands.web_gifts import sanitize_table_cell
                    from hw_genie.core.web_gifts import sync_catalog

                    _sync = sync_catalog()
                    for _warning in _sync.warnings:
                        print(
                            f"{Emojis.WARNING}Warning: "
                            f"{sanitize_table_cell(_warning)}",
                            flush=True,
                        )
                if not accounts and not prefailed_results:
                    # Explicit empty-accounts guard (message only): the
                    # worker call below still runs with [] and returns {}
                    # (run_all_accounts warns), so the run records ok/0.
                    print("No accounts found; nothing to run.", flush=True)
                if ready_accounts or not prefailed_results:
                    worker_results = run_all_accounts(
                        routine,
                        accounts=ready_accounts,
                        max_parallel=max_parallel,
                        cooperative_wait=(
                            mode in ("toe", "asgard-raid", "arena-watch", "invasion")
                            or _skill_watch
                        ),
                    )
                    results.update(worker_results)
                # Preserve the original (registration/request) account order.
                results = {acc: results[acc] for acc in accounts if acc in results}
                if (
                    mode == "battle"
                    and accounts
                    and getattr(args, "prune", False)
                ):
                    from hw_genie.core.battle_log import ImportStats

                    keep_days = int(getattr(args, "keep_days", 90) or 0)
                    # Prune only when at least one account actually processed
                    # replays (inserted + upgraded + duplicates > 0). Partial
                    # successes count too: battle_import_routine returns their
                    # ImportStats and records the failed types in ``errors``.
                    # An account that failed every type raises instead, so it
                    # carries no ImportStats and cannot trigger the prune on
                    # its own (an all-failed or zero-replay run deletes
                    # nothing).
                    imported = [
                        res
                        for res, _err in results.values()
                        if isinstance(res, ImportStats)
                        and res.inserted + res.upgraded + res.duplicates > 0
                    ]
                    if keep_days > 0:
                        from datetime import timedelta

                        from hw_genie.core.battle_log import prune_battles

                        if not imported:
                            print(
                                "warning: no account imported any battle "
                                "(0 processed); skipping the prune of battles "
                                f"older than {keep_days} day(s).",
                                file=sys.stderr,
                                flush=True,
                            )
                        else:
                            cutoff = datetime.now(timezone.utc) - timedelta(
                                days=keep_days
                            )
                            try:
                                pruned = prune_battles(cutoff)
                            except Exception as exc:
                                print(
                                    f"warning: battle prune failed ({exc}); "
                                    "continuing with the summary.",
                                    file=sys.stderr,
                                    flush=True,
                                )
                            else:
                                print(
                                    f"{Emojis.INFO}Pruned {pruned.deleted} battle(s), "
                                    f"{pruned.comparisons} comparison(s) older than "
                                    f"{pruned.before.date().isoformat()}",
                                    flush=True,
                                )
                if mode in ("daily", "full"):
                    _persist_multi_player_statuses(results)
                if mode == "quests":
                    failed = summarize_quests(results.items(), dry_run=dry_run)
                elif mode == "asgard-shop":
                    failed = summarize_asgard_shop(results.items())
                elif mode == "asgard-raid":
                    failed = summarize_asgard_raid(results.items(), dry_run=dry_run)
                elif mode == "seers-game":
                    failed = summarize_seers_game(results.items(), dry_run=dry_run)
                elif mode == "fates-wish":
                    failed = summarize_fates_wish(results.items(), dry_run=dry_run)
                elif mode == "invasion":
                    failed = summarize_invasion(results.items(), dry_run=dry_run)
                elif mode == "power-tournament":
                    failed = summarize_power_tournament(
                        results.items(), dry_run=dry_run
                    )
                elif mode == "web-gift":
                    failed = summarize_web_gifts(results.items())
                elif mode == "consumable":
                    failed = summarize_consumable(results.items(), dry_run=dry_run)
                elif mode == "battle":
                    failed = summarize_battle(results.items())
                elif mode == "challenge":
                    failed = summarize_challenge(results.items(), dry_run=dry_run)
                elif mode == "arena-watch":
                    failed = summarize_arena_watch(
                        results.items(), dry_run=not arena_execute
                    )
                elif mode in ("gift-up", "gift-reset"):
                    failed = summarize_gift(
                        results.items(),
                        dry_run=dry_run,
                        mode="up" if mode == "gift-up" else "reset",
                    )
                elif mode == "skill-up":
                    if _skill_watch:
                        failed = summarize_skill(
                            results.items(), dry_run=dry_run, allow_pending_interrupt=True
                        )
                    else:
                        failed = summarize_skill(results.items(), dry_run=dry_run)
                elif mode == "toe":
                    failed = summarize_toe(results.items())
                else:
                    failed = summarize(results.items())
        except BaseException as exc:
            # 例外・割り込み（KeyboardInterrupt 等）でも失敗として記録する。
            # トレースは main() のハンドラが capture 終了後に stderr へ出すため、
            # ここでキャプチャ済み出力に追記して DB 側にも残す。ハンドラ内の
            # サマリ構築が失敗しても元例外を隠蔽しないよう防御する。
            trace = traceback.format_exc()
            if isinstance(exc, SystemExit) and isinstance(exc.code, int):
                exit_code = exc.code
            elif isinstance(exc, KeyboardInterrupt):
                exit_code = 130
            else:
                exit_code = 1
            outer_error_summary = str(exc) or type(exc).__name__
            if mode == "web-gift" and accounts:
                sync_error = RuntimeError(outer_error_summary)
                results = {
                    acc: results.get(acc, (None, sync_error))
                    for acc in accounts
                }
            try:
                account_entries = _build_run_log_summary(mode, results)[0]
            except Exception:
                account_entries = _failure_account_entries(
                    mode, results, outer_error_summary, accounts
                )
            try:
                record_run_log(
                    started_at=started_at,
                    finished_at=datetime.now(timezone.utc),
                    mode=mode,
                    status="failed",
                    exit_code=exit_code,
                    accounts=account_entries,
                    error_summary=outer_error_summary,
                    log_text=(_sanitize_progress_log_text(capture.getvalue()) + "\n" + trace).strip() or None,
                    log_file=os.environ.get("HWGENIE_LOG_FILE"),
                    hostname=_run_host_identifier(),
                )
            except BaseException as log_exc:  # noqa: BLE001 - logging must never mask the original failure (e.g. 2nd Ctrl+C)
                print(f"Warning: failed to record run log: {str(log_exc) or type(log_exc).__name__}", file=sys.stderr)
            raise
    finally:
        _restore_sigint(_orig_sigint, forced=_sig_state.get("forced", False))
    if is_cancelled():
        # Cooperative 1st-press stop: the mid-run summary was already
        # printed inside the capture above. Cooperative cancellation maps to
        # ok where the mode/timing allows it (ToE/Invasion, asgard-raid
        # cancelled slots before sending, and asgard-raid or skill-up --watch
        # pending-interrupt markers), while asgard-raid unresolved-end verification cancels are
        # failed (ok=False) with interrupted=True, and worker-originated plain
        # InterruptedError is a real failure in asgard-raid and other
        # non-compatible modes (ToE/Invasion accept interrupt-shaped errors as
        # ok); only failures fail the run. For successfully built
        # summaries error_summary covers real failures only — the interrupt
        # itself is never merged into it (no "; interrupted by user"
        # synthesis), and a cancel with zero real failures stays a clean
        # complete. Real failures are derived from the structured (res, err)
        # outcome via a single _build_run_log_summary call (entries with
        # ok=False are exactly those failures). If that summary itself raises,
        # every result account gets ok=False and the same
        # ``failed to build run log summary: ...`` text in its error and in
        # error_summary, status=failed/exit_code=1 is forced, and the message
        # is printed to stderr.
        # Mode-specific helpers decide failure/interrupt compatibility (some
        # inspect the interrupt marker text); plain InterruptedError in other
        # modes stays a real failure via the mode gate.
        summary_error: str | None = None
        try:
            if _skill_watch:
                account_logs, _ = _build_run_log_summary(
                    mode, results, allow_pending_interrupt=True
                )
            else:
                account_logs, _ = _build_run_log_summary(mode, results)
        except Exception as exc:
            account_logs = []
            summary_error = str(exc) or type(exc).__name__
        real_failed_entries = [
            e for e in account_logs
            if isinstance(e, dict) and not e.get("ok", True)
        ]
        if summary_error is not None:
            status, exit_code = "failed", 1
            error_summary = f"failed to build run log summary: {summary_error}"
            account_logs = _failure_account_entries(
                mode, results, error_summary, accounts
            )
            print(f"{Emojis.ERROR}{error_summary}", file=sys.stderr)
        elif real_failed_entries:
            status, exit_code = "failed", 1
            error_summary = (
                f"{len(real_failed_entries)} account(s) failed: "
                + ", ".join(
                    f"{e['account']} ({e.get('error')})" for e in real_failed_entries
                )
            )
        else:
            status, exit_code = "ok", 0
            error_summary = None
        try:
            record_run_log(
                started_at=started_at,
                finished_at=datetime.now(timezone.utc),
                mode=mode,
                status=status,
                exit_code=exit_code,
                accounts=account_logs,
                error_summary=error_summary,
                log_text=_sanitize_progress_log_text(capture.getvalue()) or None,
                log_file=os.environ.get("HWGENIE_LOG_FILE"),
                hostname=_run_host_identifier(),
            )
        except BaseException as log_exc:  # noqa: BLE001 - logging must never mask the interrupt (e.g. 2nd Ctrl+C)
            print(f"Warning: failed to record run log: {str(log_exc) or type(log_exc).__name__}", file=sys.stderr)
            if isinstance(log_exc, (KeyboardInterrupt, SystemExit)):
                # 2nd-press force abort during the DB write stays immediate
                # (130) and is never masked as a clean complete.
                if isinstance(log_exc, SystemExit) and isinstance(log_exc.code, int):
                    raise
                sys.exit(130)
        if exit_code:
            _print_failed_accounts(args, account_logs)
            sys.exit(exit_code)
        return
    try:
        if _skill_watch:
            account_logs, error_summary = _build_run_log_summary(
                mode, results, allow_pending_interrupt=True
            )
        else:
            account_logs, error_summary = _build_run_log_summary(mode, results)
    except Exception as exc:
        summary_error = str(exc) or type(exc).__name__
        error_summary = f"failed to build run log summary: {summary_error}"
        account_logs = _failure_account_entries(
            mode, results, error_summary, accounts
        )
        failed = 1
        print(f"{Emojis.ERROR}{error_summary}", file=sys.stderr)
    record_run_log(
        started_at=started_at,
        finished_at=datetime.now(timezone.utc),
        mode=mode,
        status="failed" if failed else "ok",
        exit_code=1 if failed else 0,
        accounts=account_logs,
        error_summary=error_summary,
        log_text=_sanitize_progress_log_text(capture.getvalue()) or None,
        log_file=os.environ.get("HWGENIE_LOG_FILE"),
        hostname=_run_host_identifier(),
    )
    if failed:
        _print_failed_accounts(args, account_logs)
        sys.exit(1)


# NOTE: ``_is_toe_interrupt_exc`` / ``_is_toe_interrupt_entry`` /
# ``_toe_real_errors`` live canonically in :mod:`hw_genie.runner` and are
# imported at module top; ``main`` keeps no duplicate implementation.


def _run_log_account_failure(
    mode: str,
    result: object | None,
    err: BaseException | None,
    *,
    allow_pending_interrupt: bool = False,
) -> str | None:
    """Return the failure reason for one account's run-log entry, or None when ok.

    Mirrors the runner's ``summarize_*`` failure judgments. Mode-specific
    errors / failed counts are failures. ``_is_interrupted_account`` decides
    the independent ``interrupted`` flag; ok compatibility applies to
    ToE/Invasion interrupt-shaped errors, ``asgard-raid`` cancelled-before-send
    results, and pending-interrupt markers only in ToE / Invasion /
    ``asgard-raid`` or when ``allow_pending_interrupt=True`` (e.g.
    ``multi skill-up --watch`` cooperative cancel). Pending markers in other
    modes are failed with ``interrupted=True``. ``asgard-raid`` unresolved-end
    cancellation is failed with ``interrupted=True`` and a plain worker
    ``InterruptedError`` is failed with ``interrupted=False``. Exceptions
    report their first message line. Full ``asgard-raid`` timing rules:
    ``.agents/skills/asgard-raid/SKILL.md``.
    """
    if err is not None:
        if mode in ("toe", "invasion") and _is_toe_interrupt_exc(err):
            return None
        if _is_pending_interrupt_exc(err) and (
            mode == "asgard-raid" or allow_pending_interrupt
        ):
            return None
        message = str(err).strip().splitlines()
        return message[0] if message else type(err).__name__
    if mode == "quests":
        if isinstance(result, tuple) and len(result) == 3:
            return f"{len(result[1])} quest(s) failed" if result[1] else None
        return "quest result unavailable"
    if mode == "consumable":
        from hw_genie.core.client import ResponseStatus

        if isinstance(result, list):
            errors = sum(
                1
                for r in result
                if r.status in (ResponseStatus.ERROR, ResponseStatus.UNEXPECTED)
            )
            return f"{errors} consumable use(s) failed" if errors else None
        return "consumable result unavailable"
    if mode == "battle":
        from hw_genie.core.battle_log import ImportStats

        if isinstance(result, ImportStats):
            # Parse/import skips are warnings (other battle commands stay exit
            # 0 too); a fetch failure arrives as ``err`` from the routine.
            return None
        return "battle result unavailable"
    if mode == "asgard-shop":
        from hw_genie.commands.asgard_shop import AsgardRunResult

        if isinstance(result, AsgardRunResult):
            if result.error is not None:
                return f"shop fetch failed: {result.error}"
            return (
                f"{result.failed_count} purchase error(s)"
                if result.failed_count
                else None
            )
        return "asgard-shop result unavailable"
    if mode == "asgard-raid":
        from hw_genie.commands.asgard_raid import AsgardRaidRunResult

        if isinstance(result, AsgardRaidRunResult):
            if result.error:
                return result.error
            return (
                f"{result.failed_count} team(s) failed"
                if result.failed_count
                else None
            )
        return "asgard-raid result unavailable"
    if mode == "seers-game":
        from hw_genie.commands.seers_game import SeersGameResult, is_clean_depletion

        if isinstance(result, SeersGameResult):
            if result.games_failed:
                return f"{result.games_failed} seers-game(s) failed"
            if (
                result.games_played == 0
                and result.last_error
                and not is_clean_depletion(result.last_error)
            ):
                return f"seers-game failed: {result.last_error}"
            return None
        return "seers-game result unavailable"
    if mode == "fates-wish":
        from hw_genie.commands.fates_wish import FatesWishResult

        if isinstance(result, FatesWishResult):
            if result.error:
                return result.error
            if result.failed:
                if result.last_error:
                    return f"fates-wish failed: {result.last_error}"
                return f"{result.failed} operation(s) failed"
            return None
        return "fates-wish result unavailable"
    if mode == "invasion":
        from hw_genie.commands.invasion import InvasionResult

        if isinstance(result, InvasionResult):
            if result.interrupted and not result.error and not result.failed:
                return None
            if result.error:
                return result.error
            if result.failed:
                if result.last_error:
                    return f"invasion failed: {result.last_error}"
                return f"{result.failed} operation(s) failed"
            return None
        return "invasion result unavailable"
    if mode == "web-gift":
        from hw_genie.commands.web_gifts import WebGiftStatusResult

        if isinstance(result, WebGiftStatusResult):
            return result.error
        return "web-gift result unavailable"
    if mode == "power-tournament":
        from hw_genie.commands.power_tournament import PowerTournamentResult

        if isinstance(result, PowerTournamentResult):
            if result.error:
                return result.error
            if result.ranking_error:
                return f"ranking failed: {result.ranking_error}"
            return (
                f"{result.failed_claims} reward claim(s) failed"
                if result.failed_claims
                else None
            )
        return "power-tournament result unavailable"
    if mode in ("gift-up", "gift-reset"):
        from hw_genie.commands.element_gift import GiftRunResult

        if isinstance(result, GiftRunResult):
            if result.error:
                return result.error
            return f"{result.failed} hero(es) failed" if result.failed else None
        return "gift result unavailable"
    if mode == "skill-up":
        from hw_genie.commands.hero_skill import SkillRunResult

        if isinstance(result, SkillRunResult):
            if result.error:
                return result.error
            return f"{result.failed} RPC failure(s)" if result.failed else None
        return "skill result unavailable"
    if mode == "toe":
        if isinstance(result, dict):
            real_errors = _toe_real_errors(result.get("errors", []))
            if result.get("interrupted"):
                return f"{len(real_errors)} toe error(s)" if real_errors else None
            if real_errors:
                return f"{len(real_errors)} toe error(s)"
            if result.get("remaining_rivals") == 0:
                return None
            if not result.get("rival_results") and not result.get("completed_tier"):
                return None
            wins = sum(1 for r in result.get("rival_results", []) if r.get("win"))
            if not wins and not result.get("completed_tier"):
                return "no rival cleared"
            return None
        return "toe result unavailable"
    if mode == "challenge":
        from hw_genie.commands.challenge import ChallengeRunResult

        if isinstance(result, ChallengeRunResult):
            if result.dry_run:
                return None
            return None if result.battle is not None else "battle result unavailable"
        return "challenge result unavailable"
    if mode == "arena-watch":
        if isinstance(result, dict):
            error = result.get("error")
            if error:
                return str(error)
            return None
        return "arena-watch result unavailable"
    # daily / full: ステータスが取れない場合のみ失敗（summarize と同様）。
    if not isinstance(result, DailyRunResult):
        return "status unavailable"
    status = result.status
    if not isinstance(status, PlayerStatus) or not status.is_valid:
        return "status unavailable"
    return None


def _run_log_account_warnings(mode: str, result: object | None) -> int:
    """Count non-fatal warnings for one account's run-log entry.

    Only ``battle`` has them today: partial per-type fetch failures and
    unparseable/import-skipped replays land in ``ImportStats.errors`` while the
    account still counts as a success (``ok: true``). Storing the count keeps
    the cause visible in ``hw-genie log show`` without flipping the account to
    failed (matching the printed summary).
    """
    if mode != "battle":
        return 0
    from hw_genie.core.battle_log import ImportStats

    if isinstance(result, ImportStats):
        return len(result.errors)
    return 0


def _build_run_log_summary(
    mode: str,
    results: dict[str, tuple[object | None, BaseException | None]],
    *,
    allow_pending_interrupt: bool = False,
) -> tuple[list[dict], str | None]:
    """Build the per-account summary list and error summary for ``run_logs``.

    An entry with ``ok: false`` carries the failure reason (exception message,
    quest/consumable/Asgard failure count, or unavailable status). Returns
    ``(entries, error_summary)``; ``error_summary`` is ``None`` when no account
    failed. Each entry also carries an ``interrupted`` flag marking outcomes
    shaped by a cooperative user cancel (no schema migration: it is just an
    extra JSON key in the stored ``accounts`` payload). The ``N`` in ``"N
    account(s) failed"`` counts entries with ``ok: false`` (one per failed
    account in ``results`` order); ``ok: true`` entries — including clean
    cooperative cancels — are excluded. ``allow_pending_interrupt=True``
    treats the runner's pending-interrupt marker as ok (``skill-up --watch``).
    """
    entries: list[dict] = []
    failed_accounts: list[str] = []
    for account, (res, err) in results.items():
        reason = _run_log_account_failure(
            mode, res, err, allow_pending_interrupt=allow_pending_interrupt
        )
        interrupted = _is_interrupted_account(mode, res, err)
        entry: dict = {
            "account": account,
            "ok": reason is None,
            "error": reason,
            "interrupted": interrupted,
        }
        warnings = _run_log_account_warnings(mode, res)
        if warnings:
            # Non-fatal: ``ok`` stays true; the count exposes partial failure.
            entry["warnings"] = warnings
        entries.append(entry)
        if reason is not None:
            failed_accounts.append(f"{account} ({reason})")
    error_summary = None
    if failed_accounts:
        error_summary = (
            f"{len(failed_accounts)} account(s) failed: "
            + ", ".join(failed_accounts)
        )
    return entries, error_summary


def cmd_log_ls(args: argparse.Namespace) -> None:
    """List recent run logs (newest first)."""
    from hw_genie.core.run_log import list_run_logs
    from hw_genie.core.utils import format_timestamp_for_display

    def _account_counts(row: "RunLog") -> tuple[int, int]:
        accounts = row.accounts or []
        ok = sum(1 for a in accounts if isinstance(a, dict) and a.get("ok"))
        return ok, len(accounts)

    rows = list_run_logs(limit=args.limit)
    if getattr(args, "json", False):
        print(
            json.dumps(
                [
                    {
                        "id": row.id,
                        "started_at": row.started_at.isoformat(),
                        "mode": row.mode,
                        "status": row.status,
                        "ok": _account_counts(row)[0],
                        "total": _account_counts(row)[1],
                        "exit_code": row.exit_code,
                        "hostname": row.hostname,
                    }
                    for row in rows
                ],
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    if not rows:
        print("No run logs recorded yet.")
        return
    for row in rows:
        ok, total = _account_counts(row)
        started = format_timestamp_for_display(row.started_at.isoformat())
        host = row.hostname or "-"
        print(
            f"{row.id:>4}  {started}  {row.mode:<11} "
            f"{row.status:<6} {ok}/{total} ok  exit={row.exit_code}  {host}"
        )


def cmd_log_show(args: argparse.Namespace) -> None:
    """Show one run log in full (metadata + captured output)."""
    from hw_genie.core.run_log import get_run_log
    from hw_genie.core.utils import format_timestamp_for_display

    row = get_run_log(args.run_id)
    if row is None:
        if getattr(args, "json", False):
            print(json.dumps({"error": f"Run log #{args.run_id} not found."}, ensure_ascii=False))
        else:
            print(f"Run log #{args.run_id} not found.")
        sys.exit(1)
    if getattr(args, "json", False):
        print(
            json.dumps(
                {
                    "id": row.id,
                    "started_at": row.started_at.isoformat(),
                    "finished_at": row.finished_at.isoformat(),
                    "mode": row.mode,
                    "status": row.status,
                    "exit_code": row.exit_code,
                    "hostname": row.hostname,
                    "log_file": row.log_file,
                    "error_summary": row.error_summary,
                    "accounts": row.accounts,
                    "log_text": row.log_text,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    print(f"ID:       {row.id}")
    print(f"Started:  {format_timestamp_for_display(row.started_at.isoformat())}")
    print(f"Finished: {format_timestamp_for_display(row.finished_at.isoformat())}")
    print(f"Mode:     {row.mode}")
    print(f"Status:   {row.status}  (exit code {row.exit_code})")
    if row.hostname:
        print(f"Host:     {row.hostname}")
    if row.log_file:
        print(f"Log file: {row.log_file}")
    if row.error_summary:
        print(f"Errors:   {row.error_summary}")
    for entry in row.accounts:
        if entry.get("ok"):
            warnings = entry.get("warnings")
            suffix = f" ({warnings} warning(s))" if warnings else ""
            print(f"  - {entry['account']}: ok{suffix}")
        else:
            print(f"  - {entry['account']}: failed ({entry.get('error')})")
    if row.log_text:
        print("\n--- Output ---")
        print(row.log_text, end="" if row.log_text.endswith("\n") else "\n")


def _completion_tree(parser: argparse.ArgumentParser) -> tuple[list[tuple[tuple[str, ...], list[str], list[str]]], list[str]]:
    """Collect (path, subcommands, options) per parser plus value options."""
    nodes = []
    value_opts = []

    def options_of(p: argparse.ArgumentParser) -> list[str]:
        opts = []
        for action in getattr(p, "_actions", []):
            for opt in getattr(action, "option_strings", []):
                if opt not in opts:
                    opts.append(opt)
                if action.nargs != 0 and opt not in value_opts:
                    value_opts.append(opt)
        return opts

    def walk(p: argparse.ArgumentParser, path: tuple[str, ...]) -> None:
        subs = list(_subparser_choices(p))
        nodes.append((path, subs, options_of(p)))
        for name, sub in _subparser_choices(p).items():
            walk(sub, (*path, name))

    walk(parser, ())
    return nodes, value_opts


def _generate_bash_completion(parser: argparse.ArgumentParser) -> str:
    """Generate a bash completion script from the parser tree."""
    nodes, value_opts = _completion_tree(parser)
    paths = " ".join(" ".join(path) for path, _subs, _opts in nodes if path)
    lines = [
        "# hw-genie bash completion (generated from the argument parser tree)",
        "_hwgenie() {",
        "    local cur prev words cword _path _w _i _prev_w _skip _candidate _subs _opts",
        "    COMPREPLY=()",
        "    if declare -F _get_comp_words_by_ref >/dev/null 2>&1; then",
        "        _get_comp_words_by_ref -n : cur prev words cword",
        "    else",
        '        cur="${COMP_WORDS[COMP_CWORD]}"',
        '        prev="${COMP_WORDS[COMP_CWORD-1]}"',
        '        words=("${COMP_WORDS[@]}")',
        "        cword=$COMP_CWORD",
        "    fi",
        f'    local _value_opts=" {" ".join(value_opts)} "',
        f'    local _paths=" {paths} "',
        '    _path=""',
        '    _prev_w=""',
        '    _skip=""',
        "    for (( _i=1; _i<cword; _i++ )); do",
        '        _w="${words[_i]}"',
        '        if [[ -n "$_skip" ]]; then',
        '            _skip=""',
        '            _prev_w="$_w"',
        "            continue",
        "        fi",
        '        case "$_w" in',
        '            -*) case "$_value_opts" in *" $_w "*) _skip=1 ;; esac ;;',
        "            *)",
        '                if [[ -z "$_path" ]]; then _candidate="$_w"; else _candidate="$_path $_w"; fi',
        '                case "$_paths" in *" $_candidate "*) _path="$_candidate" ;; esac',
        "                ;;",
        "        esac",
        '        _prev_w="$_w"',
        "    done",
        '    case "$_path" in',
    ]
    for path, subs, opts in nodes:
        key = " ".join(path)
        lines.append(
            f'        "{key}") _subs="{" ".join(subs)}"; _opts="{" ".join(opts)}" ;;'
        )
    lines += [
        "    esac",
        '    case "$prev" in',
        "        -a|--account)",
        '            COMPREPLY=( $(compgen -W "$(hw-genie auth --list-names 2>/dev/null)" -- "$cur") )',
        "            return 0 ;;",
        "    esac",
        '    case "$_path" in',
        r"        multi\ *)",
        '            case "$cur" in',
        "                -*) ;;",
        "                *)",
        '                    COMPREPLY=( $(compgen -W "$(hw-genie auth --list-names 2>/dev/null)" -- "$cur") )',
        "                    return 0 ;;",
        "            esac ;;",
        "    esac",
        '    COMPREPLY=( $(compgen -W "$_subs $_opts" -- "$cur") )',
        "}",
        "complete -F _hwgenie hw-genie",
        "",
    ]
    return "\n".join(lines)


def _generate_zsh_completion(parser: argparse.ArgumentParser) -> str:
    """Generate a zsh completion script from the parser tree.

    Account names are fetched from ``hw-genie auth --list-names`` only
    when the current word is an account value or a multi account
    position. Options are offered per command path.
    """
    nodes, value_opts = _completion_tree(parser)
    root_subs = nodes[0][1] if nodes else []
    root_opts = nodes[0][2] if nodes else []
    paths = " ".join(" ".join(path) for path, _subs, _opts in nodes if path)
    accounts_line = '  _accounts=(${(f)"$(hw-genie auth --list-names 2>/dev/null)"})'
    lines = [
        "#compdef hw-genie",
        "_hwgenie() {",
        f"  local -a _top_commands=({' '.join(root_subs)})",
        f"  local -a _top_options=({' '.join(root_opts)})",
        f"  local -a _value_opts=({' '.join(value_opts)})",
        f'  local _paths=" {paths} "',
        "  local -a _accounts",
        "  local -a _opts",
        '  local _path="" _w="" _candidate="" _skip=""',
        "  local _i=0",
        "  case $CURRENT in",
        "    2)",
        "      compadd -- $_top_commands $_top_options",
        "      ;;",
        "    *)",
        "      if [[ ${words[CURRENT-1]} == -a || ${words[CURRENT-1]} == --account ]]; then",
        accounts_line,
        "        compadd -- $_accounts",
        "        return",
        "      fi",
        "      if [[ ${words[2]} == multi && $CURRENT -gt 3 && ${words[CURRENT]} != -* ]]; then",
        accounts_line,
        "        compadd -- $_accounts",
        "        return",
        "      fi",
        "      for (( _i=2; _i<CURRENT; _i++ )); do",
        '        _w="${words[_i]}"',
        '        if [[ -n "$_skip" ]]; then',
        '          _skip=""',
        "          continue",
        "        fi",
        '        case "$_w" in',
        '          -*) case " ${_value_opts[*]} " in *" $_w "*) _skip=1 ;; esac ;;',
        "          *)",
        '            if [[ -z "$_path" ]]; then _candidate="$_w"; else _candidate="$_path $_w"; fi',
        '            case "$_paths" in *" $_candidate "*) _path="$_candidate" ;; esac',
        "            ;;",
        "        esac",
        "      done",
        '      case "$_path" in',
    ]
    for path, subs, opts in nodes:
        key = " ".join(path)
        body = ""
        if subs:
            body += f"compadd -- {' '.join(subs)}; "
        body += f"_opts=({' '.join(opts)});;"
        lines.append(f'        "{key}") {body}')
    lines += [
        "        *) _opts=($_top_options) ;;",
        "      esac",
        "      compadd -- $_opts",
        "      ;;",
        "  esac",
        "}",
        '_hwgenie "$@"',
        "",
    ]
    return "\n".join(lines)


def cmd_completion(args: argparse.Namespace) -> None:
    """Print a shell completion script for the selected shell."""
    parser = _build_parser()
    if getattr(args, "completion_shell", None) == "zsh":
        sys.stdout.write(_generate_zsh_completion(parser))
    else:
        sys.stdout.write(_generate_bash_completion(parser))


_ACCOUNT_LESS_COMMANDS = frozenset(
    {"multi", "log", "auth-server", "sync", "db-check", "completion", "library"}
)

_MULTI_MODES = (
    "daily",
    "full",
    "quests",
    "asgard-shop",
    "asgard-raid",
    "consumable",
    "toe",
    "seers-game",
    "fates-wish",
    "invasion",
    "power-tournament",
    "web-gift",
    "gift-up",
    "gift-reset",
    "skill-up",
    "challenge",
    "battle",
    "arena-watch",
)

# Top-level command sections shown in ``hw-genie -h`` and ``docs/cli.md``.
# Every top-level subcommand must appear in exactly one section; the parser
# build fails otherwise.
_TOP_LEVEL_COMMAND_SECTIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "Daily & routine",
        ("daily", "multi", "quests", "shop", "raid", "consumable", "skill", "gift"),
    ),
    (
        "Events & battles",
        (
            "arena",
            "toe",
            "asgard-raid",
            "asgard-shop",
            "invasion",
            "seers-game",
            "fates-wish",
            "power-tournament",
            "challenge",
            "web-gift",
        ),
    ),
    (
        "Inspection",
        ("inventory", "chat", "library", "log"),
    ),
    (
        "Authentication",
        ("auth", "auth-server"),
    ),
    (
        "Maintenance & tools",
        ("battle", "sync", "db-check", "completion"),
    ),
)

# argparse の非公開属性に依存する（対象は CI で使う Python 3.15 で検証済み）。


class _SubcommandSectionHeading(argparse.Action):
    """Pseudo action that renders a section heading in the subcommand list."""

    def __init__(self, title: str) -> None:
        super().__init__(
            option_strings=[],
            dest=argparse.SUPPRESS,
            nargs=0,
            help="",
            metavar="",
        )
        self.title = title


class _ClampedHelpFormatter(argparse.HelpFormatter):
    """Help formatter whose width is clamped to 60-100 columns."""

    def __init__(self, prog: str, indent_increment: int = 2, max_help_position: int = 24, width: int | None = None) -> None:
        if width is None:
            width = min(100, max(60, shutil.get_terminal_size().columns))
        super().__init__(
            prog,
            indent_increment=indent_increment,
            max_help_position=max_help_position,
            width=width,
        )

    def _format_action(self, action: argparse.Action) -> str:
        if isinstance(action, _SubcommandSectionHeading):
            indent = " " * max(self._current_indent - self._indent_increment, 0)
            return f"\n{indent}{action.title}:\n"
        return super()._format_action(action)

    def _fill_text(self, text: str, width: int, indent: str) -> str:
        """Wrap description/epilog text line by line.

        Authored line breaks (for example the ``examples:`` block) are
        kept, while each line is wrapped to the clamped width. Lines
        that fit within the width are kept verbatim (including their
        internal spacing); lines exceeding the width are rewrapped
        with internal whitespace collapsed.
        """
        lines = []
        paragraph: list[str] = []

        def flush_paragraph() -> None:
            if paragraph:
                lines.extend(
                    textwrap.wrap(
                        " ".join(paragraph),
                        width=max(width + len(indent), 11),
                        initial_indent=indent,
                        subsequent_indent=indent,
                        break_long_words=False,
                        break_on_hyphens=False,
                    )
                )
                paragraph.clear()

        for raw in text.strip("\n").splitlines():
            if not raw.strip():
                flush_paragraph()
                lines.append("")
                continue
            author_indent = raw[: len(raw) - len(raw.lstrip())]
            content = " ".join(raw.split())
            if author_indent:
                flush_paragraph()
                authored = indent + raw.rstrip()
                if len(authored) <= max(width + len(indent), 11):
                    # Keep the line verbatim (including comment alignment).
                    lines.append(authored)
                    continue
                lines.extend(
                    textwrap.wrap(
                        content,
                        width=max(width + len(indent), 11),
                        initial_indent=indent + author_indent,
                        subsequent_indent=indent + author_indent,
                        break_long_words=False,
                        break_on_hyphens=False,
                    )
                    or [indent + author_indent]
                )
            else:
                paragraph.append(content)
        flush_paragraph()
        return "\n".join(lines)


def _subparser_choices(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    """Return the subparser choice mapping of ``parser`` ({} when absent)."""
    for action in getattr(parser, "_actions", []):
        if isinstance(action, argparse._SubParsersAction):
            return dict(action.choices)
    return {}


def _reorder_multi_accounts(argv: list[str], parser: argparse.ArgumentParser) -> list[str]:
    """Move ``multi <mode>`` accounts after that mode's options.

    argparse cannot intermix a ``nargs="*"`` positional with options, so
    ``multi toe Alice --engine live Bob`` is rewritten to
    ``multi toe --engine live Alice Bob`` before parsing. Tokens after
    the first ``--`` are appended verbatim behind ``--`` and are never
    reinterpreted as options. When a value-taking option lacks its
    required values, argv is returned unchanged so argparse reports
    the error. Other argv shapes are returned unchanged.
    """
    try:
        mode_idx = _find_multi_mode_index(argv)
        if mode_idx is None:
            return argv
        mode = argv[mode_idx]
        multi_parser = _subparser_choices(parser).get("multi")
        if multi_parser is None:
            return argv
        leaf = _subparser_choices(multi_parser).get(mode)
        if leaf is None:
            return argv
        opt_map = _option_map(leaf)
        for opt, existing_action in _option_map(multi_parser).items():
            opt_map.setdefault(opt, existing_action)

        def option_like(tok: str) -> bool:
            return (
                tok.startswith("-")
                and tok != "-"
                and not (len(tok) > 1 and tok[1].isdigit())
            )

        def consume_count(action: argparse.Action, rest: list[str]) -> int:
            n = action.nargs
            if n == 0:
                return 0
            if n is None:
                return 1 if rest else 0
            if n == "?":
                return 1 if rest and not option_like(rest[0]) else 0
            if isinstance(n, int):
                return min(n, len(rest))
            count = 0
            for tok in rest:
                if option_like(tok):
                    break
                count += 1
            return count

        def required_count(action: argparse.Action) -> int:
            n = action.nargs
            if n is None:
                return 1
            if isinstance(n, int):
                return n
            if n == "+":
                return 1
            return 0

        def available_count(rest: list[str]) -> int:
            count = 0
            for tok in rest:
                if tok == "--" or option_like(tok):
                    break
                count += 1
            return count

        def lacks_required_values(action: argparse.Action, rest: list[str]) -> bool:
            return available_count(rest) < required_count(action)

        options = []
        accounts = []
        tail = None
        rest = argv[mode_idx + 1 :]
        j = 0
        while j < len(rest):
            tok = rest[j]
            if tok == "--":
                # Everything after the first "--" is positional verbatim.
                tail = list(rest[j + 1 :])
                break
            if tok.startswith("--"):
                name, eq, _val = tok.partition("=")
                action = opt_map.get(name)
                options.append(tok)
                j += 1
                if action is not None and not eq:
                    if lacks_required_values(action, rest[j:]):
                        return argv
                    count = consume_count(action, rest[j:])
                    options.extend(rest[j : j + count])
                    j += count
                continue
            if option_like(tok) and len(tok) >= 2:
                name = tok[:2]
                action = opt_map.get(name)
                options.append(tok)
                j += 1
                if action is not None and len(tok) == 2:
                    if lacks_required_values(action, rest[j:]):
                        return argv
                    count = consume_count(action, rest[j:])
                    options.extend(rest[j : j + count])
                    j += count
                continue
            accounts.append(tok)
            j += 1
        rebuilt = list(argv[: mode_idx + 1]) + options + accounts
        if tail is not None:
            rebuilt += ["--"] + tail
        return rebuilt
    except Exception:  # noqa: BLE001 - fall back to plain argparse handling
        return argv


def _option_map(parser: argparse.ArgumentParser) -> dict[str, argparse.Action]:
    """Map option strings to actions for ``parser``."""
    result: dict[str, argparse.Action] = {}
    for action in getattr(parser, "_actions", []):
        for opt in getattr(action, "option_strings", []):
            result[opt] = action
    return result


def _is_option_like(tok: str) -> bool:
    return (
        tok.startswith("-")
        and tok != "-"
        and not (len(tok) > 1 and tok[1].isdigit())
    )


def _consume_plain_values(action: argparse.Action, rest: list[str]) -> int:
    """Count plain (non-option) value tokens an option consumes."""
    n = action.nargs
    if n == 0:
        return 0
    if n is None:
        return 1 if rest and not _is_option_like(rest[0]) else 0
    if n == "?":
        return 1 if rest and not _is_option_like(rest[0]) else 0
    if isinstance(n, int):
        count = 0
        for tok in rest:
            if tok == "--" or _is_option_like(tok) or count >= n:
                break
            count += 1
        return count
    count = 0
    for tok in rest:
        if tok == "--" or _is_option_like(tok):
            break
        count += 1
    return count


def _skip_option(argv: list[str], j: int, opt_map: dict[str, argparse.Action]) -> int:
    """Return the index after the option at ``argv[j]`` and its values."""
    tok = argv[j]
    j += 1
    if tok.startswith("--"):
        name, eq, _val = tok.partition("=")
        action = opt_map.get(name)
        if action is None or eq:
            return j
        return j + _consume_plain_values(action, argv[j:])
    action = opt_map.get(tok[:2])
    if action is None or len(tok) > 2:
        return j
    return j + _consume_plain_values(action, argv[j:])


def _find_deepest_parser(root: argparse.ArgumentParser, argv: list[str]) -> argparse.ArgumentParser:
    """Approximately walk ``argv`` to the deepest selected parser."""
    current = root
    i = 0
    while True:
        candidates = _subparser_choices(current)
        if not candidates:
            return current
        opt_map = _option_map(current)
        descended = False
        j = i
        while j < len(argv):
            tok = argv[j]
            if tok == "--":
                return current
            if tok in candidates:
                current = candidates[tok]
                i = j + 1
                descended = True
                break
            if _is_option_like(tok):
                j = _skip_option(argv, j, opt_map)
                continue
            return current
        if not descended:
            return current


def _did_you_mean(message: str, parser: argparse.ArgumentParser) -> str | None:
    """Return a quoted suggestion for a likely typo, or ``None``."""
    m = re.search(r"invalid choice: '([^']+)'", message)
    if m:
        choose = re.search(r"\(choose from ([^)]+)\)", message)
        if choose:
            raw = choose.group(1)
            # argparse renders choices quoted in some versions and bare in
            # others, so accept both.
            candidates = re.findall(r"'([^']+)'", raw) or [
                item.strip() for item in raw.split(",") if item.strip()
            ]
        else:
            candidates = list(_subparser_choices(parser))
        close = difflib.get_close_matches(m.group(1), candidates, n=1, cutoff=0.6)
        return f"'{close[0]}'" if close else None
    m = re.search(r"unrecognized arguments: (.+)$", message.strip())
    if m:
        longs = [
            opt[2:]
            for action in getattr(parser, "_actions", [])
            for opt in getattr(action, "option_strings", [])
            if opt.startswith("--")
        ]
        for tok in m.group(1).split():
            if tok.startswith("--"):
                name = tok[2:].partition("=")[0]
                close = difflib.get_close_matches(name, longs, n=1, cutoff=0.6)
                if close:
                    return f"'--{close[0]}'"
    return None


def _normalize_fates_wish_alias(argv: list[str]) -> list[str]:
    """Normalize the legacy ``fats-wish`` spelling at command/multi-mode positions.

    Only the top-level command token (after leading global options) and the
    mode token after ``multi`` (after multi options) are rewritten. Account
    names, option values and positional arguments are left untouched.
    """
    result = list(argv)
    i = 0
    while i < len(result):
        tok = result[i]
        if tok == "--":
            # After ``--`` the next token is the command positional even if it
            # starts with ``-``; stop skipping leading options.
            i += 1
            break
        if tok in ("-a", "--account"):
            i += 2
            continue
        if (
            tok in ("--debug", "--quiet", "-h", "--help", "--version")
            or tok.startswith("--account=")
            or (tok.startswith("-a") and len(tok) > 2)
        ):
            i += 1
            continue
        break
    if i >= len(result):
        return result
    if result[i] == "fats-wish":
        result[i] = "fates-wish"
        return result
    if result[i] != "multi":
        return result
    j = i + 1
    while j < len(result):
        tok = result[j]
        if tok == "--":
            j += 1
            break
        if tok in ("--parallel", "-p"):
            j += 2
            continue
        if (
            tok in ("--debug", "--quiet", "-h", "--help")
            or tok.startswith("--parallel=")
            or (tok.startswith("-p") and len(tok) > 2)
        ):
            j += 1
            continue
        break
    if j < len(result) and result[j] == "fats-wish":
        result[j] = "fates-wish"
    return result


def _set_argv_tree(parser: argparse.ArgumentParser, argv: list[str], root: argparse.ArgumentParser) -> None:
    setattr(parser, "_hwgenie_argv", argv)
    setattr(parser, "_hwgenie_root", root)
    for sub in _subparser_choices(parser).values():
        _set_argv_tree(sub, argv, root)


class _ArgumentParser(argparse.ArgumentParser):
    """ArgumentParser with multi account reordering and rich errors."""

    @overload
    def parse_args(self, args: Iterable[str] | None = ..., namespace: None = ...) -> argparse.Namespace: ...

    @overload
    def parse_args(self, args: Iterable[str] | None, namespace: _NamespaceT) -> _NamespaceT: ...

    @overload
    def parse_args(self, *, namespace: _NamespaceT) -> _NamespaceT: ...

    def parse_args(self, args: Iterable[str] | None = None, namespace: Any = None) -> Any:
        argv = list(sys.argv[1:]) if args is None else list(args)
        if argv and argv[0] == "help":
            argv = [*argv[1:], "--help"]
        argv = _normalize_fates_wish_alias(argv)
        argv = _reorder_multi_accounts(argv, self)
        _set_argv_tree(self, argv, self)
        parsed = super().parse_args(argv, namespace)
        _normalize_parsed_args(parsed)
        return parsed

    @overload
    def parse_known_args(self, args: Iterable[str] | None = ..., namespace: None = ...) -> tuple[argparse.Namespace, list[str]]: ...

    @overload
    def parse_known_args(self, args: Iterable[str] | None, namespace: _NamespaceT) -> tuple[_NamespaceT, list[str]]: ...

    @overload
    def parse_known_args(self, *, namespace: _NamespaceT) -> tuple[_NamespaceT, list[str]]: ...

    def parse_known_args(self, args: Iterable[str] | None = None, namespace: Any = None) -> Any:
        argv = list(sys.argv[1:]) if args is None else list(args)
        _set_argv_tree(self, argv, self)
        return super().parse_known_args(argv, namespace)

    def error(self, message: str) -> NoReturn:
        root = getattr(self, "_hwgenie_root", self)
        argv = getattr(self, "_hwgenie_argv", [])
        try:
            parser = _find_deepest_parser(root, argv)
        except Exception:  # noqa: BLE001 - fall back to this parser
            parser = self
        suggestion = _did_you_mean(message, parser)
        detail = message + (f"\nDid you mean {suggestion}?" if suggestion else "")
        sys.stderr.write(parser.format_usage())
        sys.stderr.write(f"{parser.prog}: error: {detail}\n")
        sys.exit(2)


def _subparser(subparsers: "argparse._SubParsersAction[Any]", name: str, **kwargs: Any) -> argparse.ArgumentParser:
    """Create a subparser with the clamped formatter and full option spelling.

    ``**kwargs`` は ``add_parser`` の引数をそのまま渡す。
    """
    kwargs.setdefault("formatter_class", _ClampedHelpFormatter)
    kwargs.setdefault("allow_abbrev", False)
    return subparsers.add_parser(name, **kwargs)


def _get_or_create_group(parser: argparse.ArgumentParser, title: str) -> argparse._ArgumentGroup:
    for group in parser._action_groups:  # noqa: SLF001 - argparse group registry
        if group.title == title:
            return group
    return parser.add_argument_group(title)


def _execution_group(parser: argparse.ArgumentParser) -> argparse._ArgumentGroup:
    """Return the ``execution control`` option group of ``parser``."""
    return _get_or_create_group(parser, "execution control")


def _output_group(parser: argparse.ArgumentParser) -> argparse._ArgumentGroup:
    """Return the ``output`` option group of ``parser``."""
    return _get_or_create_group(parser, "output")


def _add_common_options(parser: argparse.ArgumentParser, *, account: bool = True) -> argparse._ArgumentGroup:
    """Add ``-a/--account`` (optional), ``--debug`` and ``--quiet`` last.

    All options default to :data:`argparse.SUPPRESS` so a value given at
    an intermediate level is not overwritten by a leaf default; missing
    values are filled by :func:`_normalize_parsed_args`. When the same
    option is given at several levels, the last occurrence wins.
    """
    group = _get_or_create_group(parser, "common options")
    if account:
        group.add_argument(
            "--account",
            "-a",
            default=argparse.SUPPRESS,
            help="Account alias",
        )
    group.add_argument(
        "--debug",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Enable debug logging",
    )
    group.add_argument(
        "--quiet",
        action="store_true",
        default=argparse.SUPPRESS,
        help=(
            "Suppress progress/step logs (result summaries and errors are "
            "still shown; step logs printed inside routines are not "
            "suppressed; has no effect when --debug is also given)"
        ),
    )
    return group


def _normalize_parsed_args(args: argparse.Namespace) -> None:
    """Fill SUPPRESS-defaulted common options that were not supplied."""
    if not hasattr(args, "account"):
        args.account = None
    if not hasattr(args, "debug"):
        args.debug = False
    if not hasattr(args, "quiet"):
        args.quiet = False
    if getattr(args, "command", None) == "multi":
        if not hasattr(args, "parallel"):
            args.parallel = None
        if not hasattr(args, "accounts"):
            args.accounts = []


def _group_subcommands(subparsers: "argparse._SubParsersAction[Any]") -> None:
    """Order top-level subcommands into help sections.

    argparse renders every subparser as one flat list. This reorders the
    choice map (used by parsing, completion, and the CLI reference) and the
    help pseudo-actions in place, inserting a heading before each section.
    Top-level subcommands with argparse aliases are not supported because
    alias keys cannot be mapped back to a unique help action.
    """
    choices = subparsers.choices
    actions = {action.dest: action for action in subparsers._choices_actions}  # noqa: SLF001 - argparse has no public API
    ordered = [name for _, names in _TOP_LEVEL_COMMAND_SECTIONS for name in names]
    duplicates = sorted(name for name, count in Counter(ordered).items() if count > 1)
    duplicate_titles = sorted(
        title
        for title, count in Counter(
            title.strip() for title, _ in _TOP_LEVEL_COMMAND_SECTIONS
        ).items()
        if count > 1
    )
    empty_titles = sorted(title for title, names in _TOP_LEVEL_COMMAND_SECTIONS if not names)
    blank_titles = sorted(title for title, _ in _TOP_LEVEL_COMMAND_SECTIONS if not title.strip())
    missing = sorted(set(choices) - set(ordered))
    unknown = sorted(set(ordered) - set(choices))
    if duplicates or duplicate_titles or empty_titles or blank_titles or missing or unknown:
        raise ValueError(
            "invalid top-level command sections: "
            f"duplicate={duplicates}, duplicate_titles={duplicate_titles}, "
            f"empty_titles={empty_titles}, blank_titles={blank_titles}, "
            f"missing={missing}, unknown={unknown}"
        )
    missing_help: list[str] = []
    for name in ordered:
        action = actions.get(name)
        if action is None or action.help is argparse.SUPPRESS or not (action.help or "").strip():
            missing_help.append(name)
    if missing_help:
        raise ValueError(f"top-level commands without help text: {sorted(missing_help)}")
    reordered = {name: choices[name] for name in ordered}
    choices.clear()
    choices.update(reordered)
    grouped_actions: list[argparse.Action] = []
    for title, names in _TOP_LEVEL_COMMAND_SECTIONS:
        grouped_actions.append(_SubcommandSectionHeading(title.strip()))
        grouped_actions.extend(actions[name] for name in names)
    subparsers._choices_actions[:] = grouped_actions  # noqa: SLF001 - argparse has no public API


def _order_parser_option_groups(parser: argparse.ArgumentParser) -> None:
    """Order custom option groups as execution, output, then common.

    Mutually exclusive groups are stored separately by argparse and keep
    their display position in the default options group.
    """
    priority = {"execution control": 0, "output": 1, "common options": 3}
    head = [
        g
        for g in parser._action_groups  # noqa: SLF001
        if g.title in ("positional arguments", "options")
    ]
    rest = [g for g in parser._action_groups if g not in head]  # noqa: SLF001
    parser._action_groups = head + sorted(  # noqa: SLF001
        rest, key=lambda g: priority.get(g.title or "", 2)
    )
    for sub in _subparser_choices(parser).values():
        _order_parser_option_groups(sub)


_PARALLEL_HELP_DEFAULT = (
    "Max concurrent accounts (default: HW_MAX_PARALLEL / unbounded)"
)
_PARALLEL_HELP_MODE_DEFAULT = (
    "Max concurrent accounts (default depends on mode; see each mode's --help)"
)
_PARALLEL_HELP_DRY_RUN_SEQUENTIAL = (
    _PARALLEL_HELP_DEFAULT + "; --dry-run forces sequential"
)
_PARALLEL_HELP_ARENA_WATCH = (
    _PARALLEL_HELP_DEFAULT + "; applies to both dry-run and --execute"
)


def _add_multi_common(
    parser: argparse.ArgumentParser,
    *,
    include_accounts: bool = True,
    parallel_help: str | None = None,
) -> argparse._ArgumentGroup:
    """Add ``multi`` common options: ``accounts`` (only when ``include_accounts=True``), ``--parallel``, ``--debug``, ``--quiet``."""
    if include_accounts:
        parser.add_argument(
            "accounts",
            nargs="*",
            default=argparse.SUPPRESS,
            help="Optional account aliases to limit the run (default: all)",
        )
    group = _get_or_create_group(parser, "common options")
    group.add_argument(
        "--parallel",
        "-p",
        type=int,
        default=argparse.SUPPRESS,
        help=parallel_help or _PARALLEL_HELP_DEFAULT,
    )
    group.add_argument(
        "--debug",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Enable debug logging",
    )
    group.add_argument(
        "--quiet",
        action="store_true",
        default=argparse.SUPPRESS,
        help=(
            "Suppress progress/step logs (result summaries and errors are "
            "still shown; step logs printed inside routines are not "
            "suppressed; has no effect when --debug is also given)"
        ),
    )
    return group


def _add_gold_options(parser: argparse.ArgumentParser) -> None:
    """Add the mutually exclusive ``--gold``/``--no-gold`` options."""
    gold_group = parser.add_mutually_exclusive_group()
    gold_group.add_argument(
        "--gold",
        dest="gold_buffs",
        action="store_true",
        default=None,
        help="Buy gold buffs (slot 1-5; default: Osh week buff 63/64 only, Maestro week all)",
    )
    gold_group.add_argument(
        "--no-gold",
        dest="gold_buffs",
        action="store_false",
        help="Skip gold buff purchases (slot 1-5)",
    )


def _add_toe_tier_options(parser: argparse.ArgumentParser, *, engine_default: str, engine_help: str) -> None:
    """Add the shared ``toe run`` / ``multi toe`` tier options.

    ``--engine`` uses the caller-supplied default and help text; every
    other default is shared by both commands.
    """
    parser.add_argument(
        "--engine",
        choices=["estimate", "hybrid", "playwright", "live"],
        default=engine_default,
        help=engine_help,
    )
    parser.add_argument(
        "--auth-server-url",
        default=_DEFAULT_AUTH_SERVER_URL,
        help="auth server base URL for the JS bridge (used with --engine hybrid or live)",
    )
    parser.add_argument(
        "--threshold",
        type=int,
        default=AUTO_RIVAL_SCORE_THRESHOLD,
        help=f"attackScore threshold that defines 'rivals worth finishing' (default: {AUTO_RIVAL_SCORE_THRESHOLD} = cleared)",
    )
    parser.add_argument(
        "--no-bank-best-loss",
        action="store_true",
        help="Disable improving-loss banking (with --no-end-on-loss, sweeps bank only a new best; the default banks every loss; there is no separate extra banking attempt)",
    )
    parser.add_argument(
        "--seeds",
        type=int,
        default=10,
        help="Seeds tried per team per rival (each seed = fresh StartBattle; loss banking follows --end-on-loss/--no-end-on-loss, default: bank every loss)",
    )
    toe_loss_group = parser.add_mutually_exclusive_group()
    toe_loss_group.add_argument(
        "--end-on-loss",
        action="store_true",
        help="Bank EndBattle on every losing sim (default; a no-win pass keeps sweeping while banked scores rise). --no-end-on-loss banks only a new best for faster sweeps",
    )
    toe_loss_group.add_argument(
        "--no-end-on-loss",
        action="store_true",
        help="Abandon losing sims except a new best (fastest sweep; combine with --no-bank-best-loss to never bank a loss)",
    )
    parser.add_argument(
        "--max-attempts",
        type=int,
        default=None,
        help="Cap StartBattle attempts per rival per round (default: full pass = teams x seeds; estimate runs should pass an explicit cap)",
    )
    parser.add_argument(
        "--rounds",
        type=int,
        default=1,
        help="Live engine: repeat the full team rotation up to this many rounds while a rival is still below the threshold (default: 1). attackScore is max-held, so extra rounds are harmless and re-roll the seed",
    )
    _output_group(parser).add_argument(
        "--progress",
        choices=["quiet", "line", "verbose"],
        default="line",
        help="Output compactness: 'quiet' (rival-decided + summary + errors), 'line' (one updating status line per account), or 'verbose' (full per-attempt output). The live engine prints per-battle progress unconditionally and ignores this flag",
    )


def _cli_version() -> str:
    """Return the ``hw-genie`` version string for ``--version``."""
    try:
        from importlib.metadata import PackageNotFoundError, version

        value = version("hw-genie")
    except PackageNotFoundError:
        value = "unknown"
    return f"hw-genie {value}"


def _build_parser() -> argparse.ArgumentParser:
    """Build the hw-genie argument parser.

    Normalization of SUPPRESS-defaulted common options, multi account
    reordering and ``help`` expansion are guaranteed only through
    ``parse_args``. ``parse_known_args`` applies none of them, but it
    does record argv so error usage names the deepest parser.
    """
    from hw_genie.commands.invasion import (
        DEFAULT_BATTLE_DELAY_SECONDS as _INV_DEFAULT_BATTLE_DELAY,
        DEFAULT_FARM_MAX_WINS as _INV_DEFAULT_FARM_MAX_WINS,
        MAX_LOSSES_PER_BOSS as _INV_MAX_LOSSES_PER_BOSS,
    )

    parser = _ArgumentParser(
        prog="hw-genie",
        description="Hero Wars Genie CLI",
        usage="hw-genie [-h] <command> [options]",
        formatter_class=_ClampedHelpFormatter,
        allow_abbrev=False,
    )
    parser.add_argument("--version", action="version", version=_cli_version())
    subparsers = parser.add_subparsers(prog="hw-genie", dest="command", metavar="<command>", help="Subcommands")
    _add_common_options(parser)

    # Auth
    p_auth = _subparser(
        subparsers,
        "auth",
        help="Manage stored authentication",
        description='Manage stored Hero Wars session authentication: update credentials from a curl command or JSON headers, show account information, or list registered accounts.\nWithout --fresh, --list shows cached values; --fresh requires --list and refreshes player status first.',
        epilog="examples:\n  hw-genie auth --list\n  hw-genie auth --list --fresh\n  hw-genie auth --curl '<curl>' -a Alice",
    )
    p_auth.add_argument("--update", "-u", help="Update session with JSON headers")
    p_auth.add_argument("--curl", "-c", help="Update session with curl command")
    p_auth.add_argument("--info", "-i", action="store_true", help="Get player info and update session")
    p_auth.add_argument("--list", "-l", action="store_true", help="List all accounts in database")
    p_auth.add_argument("--fresh", action="store_true", help="Fetch the latest player status from the game API before --list")
    p_auth.add_argument("--list-names", action="store_true", help="List all account names in plain text")
    p_auth.add_argument("--memo", help="Set or update the memo for the account")
    _output_group(p_auth).add_argument("--json", action="store_true", help="Print the account list as JSON (with --list)")
    _add_common_options(p_auth)
    p_auth.set_defaults(func=cmd_auth)

    # Auth Server
    p_auth_server = _subparser(
        subparsers,
        "auth-server",
        help="Start auth capture server",
        description='Start the local auth capture server used by the browser userscript to capture session headers.\nBinds to 127.0.0.1 by default; --port and HW_GENIE_AUTH_PORT change the listening port.',
    )
    p_auth_server.add_argument("--port", "-p", type=int, help="Port to listen on (default: 8765, env: HW_GENIE_AUTH_PORT)")
    p_auth_server.add_argument("--once", action="store_true", help="Exit after first successful auth capture")
    _add_common_options(p_auth_server, account=False)
    p_auth_server.set_defaults(func=cmd_auth_server)

    # Raid
    p_raid = _subparser(
        subparsers,
        "raid",
        help="Run hero and item raids",
        usage='hw-genie raid [-h] <subcommand>',
        description='Raid operations.\nChoose hero or item; -a/--account and --debug may be placed before or after the subcommand.',
    )
    _add_common_options(p_raid)
    raid_sub = p_raid.add_subparsers(prog="hw-genie raid", metavar="<subcommand>", dest="raid_type", help="Raid type", required=True)

    # Raid Hero
    p_raid_hero = _subparser(
        raid_sub,
        "hero",
        help="Hero mission raid",
        description='Run hero mission raids for the given mission IDs.\nReads the stored session for the account (or registers it from --curl) and consumes raid attempts in game.',
        epilog='examples:\n  hw-genie raid hero 101 102 -a Alice\n  hw-genie raid hero 101 --times 3 -a Alice',
    )
    p_raid_hero.add_argument("mission_ids", type=int, nargs="*", help="Mission IDs (space separated)")
    p_raid_hero.add_argument("--curl", "-c", help="Curl command to extract auth headers")
    p_raid_hero.add_argument("--times", "-t", type=int, default=3, help="Number of raids")
    _add_common_options(p_raid_hero)
    p_raid_hero.set_defaults(func=cmd_raid_hero)

    # Raid Item
    p_raid_item = _subparser(
        raid_sub,
        "item",
        help="Item raid using payload",
        description='Run item raids repeatedly with a JSON payload given as a string or a file path.\nDefaults to a large iteration count; use --iterations/--times to cap the run.',
        epilog="examples:\n  hw-genie raid item '<payload-json>' -a Alice --iterations 10",
    )
    p_raid_item.add_argument("payload", nargs="?", help="JSON payload string or path to JSON file")
    p_raid_item.add_argument("--curl", "-c", help="Curl command to extract item raid payload")
    p_raid_item.add_argument("--times", "-t", type=int, default=9999, help="Item raid iteration count (alias of --iterations)")
    p_raid_item.add_argument("--iterations", type=int, default=None, help="Item raid iteration count (alias of --times)")
    _add_common_options(p_raid_item)
    p_raid_item.set_defaults(func=cmd_raid_item)

    # Shop
    p_shop = _subparser(
        subparsers,
        "shop",
        help="Buy shop items and exchange stones",
        description='Buy the configured hero shop items and exchange stones.\nConsumes in-game resources for the selected account.',
    )
    _add_common_options(p_shop)
    p_shop.set_defaults(func=cmd_shop)

    # Library (ゲームマスタの取得・キャッシュ・名称解決)
    p_library = _subparser(
        subparsers,
        "library",
        help="Manage Library ID names cache",
        usage='hw-genie library [-h] <subcommand>',
        description='Manage the cached game master data used to resolve item, hero, and skill names.\nChoose sync to fetch lib/locale JSON via CDN index URLs or local files; status to inspect the cache.',
    )
    _add_common_options(p_library, account=False)
    library_sub = p_library.add_subparsers(
        prog="hw-genie library",
        metavar="<subcommand>",
        dest="library_action",
        help="Library operation",
        required=True,
    )
    p_library_sync = _subparser(
        library_sub,
        "sync",
        help="Fetch and cache Library ID names",
        description='Fetch lib.json.gz and <locale>.json.gz via their CDN index URLs and cache normalized names in data/library.json.\nIndex URLs come from window.NXFlashVars.index_url in the game page: lib_index and locales_index.\nWith no source options, the source saved in the cache metadata is reused.',
        epilog='examples:\n  hw-genie library sync --lib-index-url <URL> --locales-index-url <URL> --locale en\n  hw-genie library sync --lib-file data/lib.json.gz --locale-file data/en.json.gz\n  hw-genie library sync',
    )
    p_library_sync.add_argument("--lib-index-url", help="URL of index.lib.<hash>.json.gz")
    p_library_sync.add_argument("--locales-index-url", help="URL of index.locales.<hash>.json.gz")
    p_library_sync.add_argument(
        "--locale",
        default=None,
        help="Locale code to fetch (default: saved locale or en)",
    )
    p_library_sync.add_argument("--lib-file", help="Local lib.json(.gz) path (offline import)")
    p_library_sync.add_argument("--locale-file", help="Local locale JSON(.gz) path (offline import)")
    _output_group(p_library_sync).add_argument("--json", action="store_true", help="Print summary as JSON")
    _add_common_options(p_library_sync, account=False)
    p_library_sync.set_defaults(func=cmd_library_sync)

    p_library_status = _subparser(
        library_sub,
        "status",
        help="Show Library ID cache status",
        description='Show the cached Library ID names summary and source metadata.\nRead-only.',
    )
    _output_group(p_library_status).add_argument("--json", action="store_true", help="Print status as JSON")
    _add_common_options(p_library_status, account=False)
    p_library_status.set_defaults(func=cmd_library_status)

    # Inventory (consumable 等の在庫表示)
    p_inventory = _subparser(
        subparsers,
        "inventory",
        help="Show inventory",
        description='Show consumable inventory.\nBy default only consumables are shown; --all includes every category and --raw prints JSON.',
        epilog='examples:\n  hw-genie inventory -a Alice\n  hw-genie inventory -a Alice --all --min 1',
    )
    p_inventory.add_argument("--all", action="store_true", help="Show all inventory categories")
    p_inventory.add_argument("--min", type=int, default=0, help="Only show items with at least N in stock")
    _output_group(p_inventory).add_argument("--raw", "--json", action="store_true", help="Print the raw inventoryGet response as JSON")
    _add_common_options(p_inventory)
    p_inventory.set_defaults(func=cmd_inventory)

    # Consumable
    p_consumable = _subparser(
        subparsers,
        "consumable",
        help="Consume registered consumables",
        usage='hw-genie consumable [-h] <subcommand>',
        description='Consumable operations.\nChoose run; -a/--account and --debug may be placed before or after the subcommand.',
    )
    _add_common_options(p_consumable)
    consumable_sub = p_consumable.add_subparsers(prog="hw-genie consumable", metavar="<subcommand>",
        dest="consumable_type", help="Consumable operation", required=True
    )

    # Consumable Run (登録済みアイテムの一括消費)
    p_consumable_run = _subparser(
        consumable_sub,
        "run",
        help="Consume all registered consumables",
        description='Consume every registered consumable target.\n--dry-run shows the consumption plan without sending any element-use call.',
        epilog='examples:\n  hw-genie consumable run -a Alice --dry-run',
    )
    p_consumable_run.add_argument(
        "lib_ids", type=int, nargs="*", help="Target libIds (default: CONSUMABLE_USE_TARGETS)"
    )
    p_consumable_run.add_argument(
        "--method", help="Override the RPC method (e.g. consumableUseLootBox)"
    )
    _execution_group(p_consumable_run).add_argument(
        "--dry-run", action="store_true", help="Show the consumption plan without consuming anything"
    )
    _add_common_options(p_consumable_run)
    p_consumable_run.set_defaults(func=cmd_consumable_run)

    # Asgard Shop (Guild Raid merchant; Osh / Maestro weeks)
    p_asgard_shop = _subparser(
        subparsers,
        "asgard-shop",
        help="Buy Asgard Guild Raid shop buffs",
        description='Buy Asgard (Guild Raid) shop buffs for the current Osh/Maestro week.\n--dry-run shows the purchase plan without buying; --gold/--no-gold control gold buff slots 1-5.',
        epilog='examples:\n  hw-genie asgard-shop -a Alice --dry-run\n  hw-genie asgard-shop -a Alice --no-gold',
    )
    _execution_group(p_asgard_shop).add_argument(
        "--dry-run", action="store_true", help="Show the purchase plan without buying anything"
    )
    _add_gold_options(p_asgard_shop)
    _add_common_options(p_asgard_shop)
    p_asgard_shop.set_defaults(func=cmd_asgard_shop)

    # Asgard Raid (Guild Raid boss battles; save 5 teams per boss and run them)
    p_asgard_raid = _subparser(
        subparsers,
        "asgard-raid",
        help="Run Asgard Guild Raid boss battles",
        usage='hw-genie asgard-raid [-h] <subcommand>',
        description='Asgard Guild Raid boss battles.\nRegister up to five teams per boss with `team set`, then run the enabled teams with `run`.',
    )
    _add_common_options(p_asgard_raid)
    asgard_raid_sub = p_asgard_raid.add_subparsers(prog="hw-genie asgard-raid", metavar="<subcommand>",
        dest="asgard_raid_action", help="Asgard raid operation", required=True
    )

    p_asgard_raid_team = _subparser(
        asgard_raid_sub,
        "team",
        help="Manage boss-battle teams (slot 1-5)",
        usage='hw-genie asgard-raid team [-h] <subcommand>',
        description='Manage stored Asgard boss-battle teams (slots 1-5).\n-a/--account and --debug may be placed at this level or on a leaf subcommand.',
    )
    _add_common_options(p_asgard_raid_team)
    asgard_raid_team_sub = p_asgard_raid_team.add_subparsers(prog="hw-genie asgard-raid team", metavar="<subcommand>",
        dest="asgard_raid_team_action", help="Team operation", required=True
    )

    p_asgard_raid_team_set = _subparser(
        asgard_raid_team_sub,
        "set",
        help="Create/update one team",
        description='Create or update one Asgard boss-battle team.\nExactly five hero IDs are required; the team is stored locally and no battle is sent.\nHero, pet, and patron IDs are checked against the Library cache when available.',
        epilog='examples:\n  hw-genie asgard-raid team set 1 --boss osh --heroes 101 102 103 104 105 -a Alice',
    )
    p_asgard_raid_team_set.add_argument("slot", type=int, help="Team slot (1-5)")
    p_asgard_raid_team_set.add_argument(
        "--boss", choices=["osh", "maestro"], required=True, help="Boss key"
    )
    p_asgard_raid_team_set.add_argument(
        "--heroes", type=int, nargs=5, required=True, help="Exactly 5 hero IDs"
    )
    p_asgard_raid_team_set.add_argument("--pet", type=int, help="Pet ID")
    p_asgard_raid_team_set.add_argument(
        "--favor",
        action="append",
        help="Patron favor HERO=PATRON (repeatable)",
    )
    p_asgard_raid_team_set.add_argument(
        "--disabled",
        action="store_true",
        help="Store the team disabled (default: enabled)",
    )
    p_asgard_raid_team_set.add_argument("--memo", help="Free-form team memo")
    _add_common_options(p_asgard_raid_team_set)
    p_asgard_raid_team_set.set_defaults(func=cmd_asgard_raid_team_set)

    p_asgard_raid_team_list = _subparser(
        asgard_raid_team_sub,
        "list",
        help="List stored teams",
        description='List stored Asgard boss-battle teams for the account.\nRead-only: no game or database writes.',
    )
    p_asgard_raid_team_list.add_argument(
        "--boss", choices=["osh", "maestro"], help="Only show this boss"
    )
    _add_common_options(p_asgard_raid_team_list)
    p_asgard_raid_team_list.set_defaults(func=cmd_asgard_raid_team_list)

    p_asgard_raid_team_remove = _subparser(
        asgard_raid_team_sub,
        "remove",
        help="Delete one team",
        description='Delete one stored Asgard boss-battle team.\nLocal database write only; no battle is sent.',
    )
    p_asgard_raid_team_remove.add_argument("slot", type=int, help="Team slot (1-5)")
    p_asgard_raid_team_remove.add_argument(
        "--boss", choices=["osh", "maestro"], required=True, help="Boss key"
    )
    _add_common_options(p_asgard_raid_team_remove)
    p_asgard_raid_team_remove.set_defaults(func=cmd_asgard_raid_team_remove)

    p_asgard_raid_team_import = _subparser(
        asgard_raid_team_sub,
        "import-log",
        help="Rebuild teams from clanRaid_logBoss",
        description='Rebuild Asgard boss-battle teams from clanRaid_logBoss history.\nWhen --boss is omitted, the current boss is auto-detected from clanRaid_getInfo (errors if the week cannot be detected).\n--dry-run shows the reconstructed teams without writing; --overwrite replaces existing slots.',
        epilog='examples:\n  hw-genie asgard-raid team import-log -a Alice --dry-run\n  hw-genie asgard-raid team import-log --boss osh -a Alice',
    )
    p_asgard_raid_team_import.add_argument(
        "--boss",
        choices=["osh", "maestro"],
        help="Boss key (default: auto-detect from the current week's clanRaid_getInfo)",
    )
    p_asgard_raid_team_import.add_argument(
        "--user-id",
        help="Game player ID to import (default: this account via userGetInfo)",
    )
    _execution_group(p_asgard_raid_team_import).add_argument(
        "--overwrite",
        action="store_true",
        help="Replace existing slots (enabled / memo are preserved)",
    )
    p_asgard_raid_team_import.add_argument(
        "--latest",
        action="store_true",
        help="With more than 5 battles, use the 5 most recent instead of erroring",
    )
    _execution_group(p_asgard_raid_team_import).add_argument(
        "--dry-run", action="store_true", help="Show the reconstructed teams without writing"
    )
    _add_common_options(p_asgard_raid_team_import)
    p_asgard_raid_team_import.set_defaults(func=cmd_asgard_raid_team_import_log)

    p_asgard_raid_run = _subparser(
        asgard_raid_sub,
        "run",
        help="Run enabled teams for the current week",
        description='Run the enabled Asgard boss-battle teams for the current week.\n--dry-run shows the plan without starting battles or claiming rewards.',
        epilog='examples:\n  hw-genie asgard-raid run -a Alice --dry-run\n  hw-genie asgard-raid run -a Alice',
    )
    p_asgard_raid_run.add_argument(
        "--boss",
        choices=["osh", "maestro"],
        help="Force the boss key (default: detect from clanRaid_getInfo)",
    )
    _execution_group(p_asgard_raid_run).add_argument(
        "--dry-run", action="store_true", help="Show the plan without starting battles"
    )
    _add_common_options(p_asgard_raid_run)
    p_asgard_raid_run.set_defaults(func=cmd_asgard_raid_run)

    # Seer's Game (start -> play x4 -> finish until coins run out)
    p_seers = _subparser(
        subparsers,
        "seers-game",
        help="Play Seer's Game until coins run out",
        description="Play Seer's Game repeatedly until Seer's Coins run out.\n--dry-run only shows state and coin balance.",
        epilog='examples:\n  hw-genie seers-game -a Alice --dry-run\n  hw-genie seers-game -a Alice --pick 2 --max-games 3',
    )
    _execution_group(p_seers).add_argument(
        "--dry-run", action="store_true", help="Show state/coin balance without playing"
    )
    p_seers.add_argument(
        "--pick",
        type=int,
        default=2,
        help="Card to pick each round (default: 2; validated against live event.size)",
    )
    p_seers.add_argument(
        "--max-games",
        type=int,
        default=None,
        help="Max games to play (default: until coins run out)",
    )
    _add_common_options(p_seers)
    p_seers.set_defaults(func=cmd_seers_game)

    # Fate's Wish (Wheel of Fortune): spin Wish Coins + Treasure of Fate
    p_fates = _subparser(
        subparsers,
        "fates-wish",
        help="Spin Wish Coins and play Treasure of Fate",
        description="Spin all Wish Coins (up to 10 per request) and complete all Treasure of Fate games.\n--dry-run only shows state and balances.",
        epilog='examples:\n  hw-genie fates-wish -a Alice --dry-run\n  hw-genie fates-wish -a Alice',
    )
    _execution_group(p_fates).add_argument(
        "--dry-run",
        action="store_true",
        help="Show state/balances and the plan without spinning or playing",
    )
    _add_common_options(p_fates)
    p_fates.set_defaults(func=cmd_fates_wish)

    # Invasion: clear chapter 1 via emblems, stall shop and battles
    p_inv = _subparser(
        subparsers,
        "invasion",
        help="Clear an Invasion chapter",
        description=f"Clear an Invasion chapter from start to finish: auto-detect Titan/Hero, select emblems, buy fragments in the detected stall shop, and battle bosses through the game-engine bridge.\n--farm repeats chapter clears by re-entering after chapter completion, lives exhausted, {_INV_MAX_LOSSES_PER_BOSS} consecutive losses to the same boss, insufficient units, or --stop-before-last/--surrender-before-last until the remaining event quest wins are reached (or --max-wins N, which explicitly adds N wins without reading quest progress). When --max-wins is omitted it stops immediately if the win quest is already complete and falls back to {_INV_DEFAULT_FARM_MAX_WINS} wins only when quest progress cannot be determined (invasion_getInfo / questGetAll read or parse failure, unknown event id, etc.).\n--dry-run only shows state, shop, and team plans without changing anything.",
        epilog='examples:\n  hw-genie invasion -a Alice --dry-run\n  hw-genie invasion -a Alice',
    )
    _execution_group(p_inv).add_argument(
        "--dry-run",
        action="store_true",
        help="Show state/shop plan without switching chapters, buying, or battling",
    )
    p_inv.add_argument(
        "--chapter-id",
        type=_positive_int,
        default=None,
        help="Invasion chapter id (default: auto-detect from active chapter / event id)",
    )
    _execution_group(p_inv).add_argument(
        "--stop-before-last",
        action="store_true",
        help="Stop before fighting the last boss",
    )
    _execution_group(p_inv).add_argument(
        "--surrender-before-last",
        action="store_true",
        help="Stop before the last boss and send invasion_resetChapter to surrender",
    )
    _execution_group(p_inv).add_argument(
        "--farm",
        action="store_true",
        help=f"Repeat chapter clears by re-entering after completion/lives-out/{_INV_MAX_LOSSES_PER_BOSS} consecutive boss losses/insufficient units/stop or surrender until remaining event quest wins (or --max-wins; fallback {_INV_DEFAULT_FARM_MAX_WINS} only if quest progress cannot be determined from invasion_getInfo/questGetAll)",
    )
    _execution_group(p_inv).add_argument(
        "--max-wins",
        type=_positive_int,
        default=None,
        help=f"Additional wins to stop --farm at (default: remaining event quest wins; fallback {_INV_DEFAULT_FARM_MAX_WINS} only when quest progress cannot be determined from invasion_getInfo/questGetAll; requires --farm)",
    )
    _execution_group(p_inv).add_argument(
        "--battle-delay",
        type=_non_negative_float,
        default=None,
        help=f"Seconds to wait before each invasion_bossEnd (default: {_INV_DEFAULT_BATTLE_DELAY:g}; for server speed checks)",
    )
    p_inv.add_argument(
        "--engine",
        choices=("hybrid", "playwright"),
        default="hybrid",
        help="Battle simulation engine for invasion_bossEnd progress (default: hybrid via auth-server + Dev userscript)",
    )
    p_inv.add_argument(
        "--auth-server-url",
        default=_DEFAULT_AUTH_SERVER_URL,
        help=f"Auth server URL for the hybrid battle bridge (default: {_DEFAULT_AUTH_SERVER_URL})",
    )
    _add_common_options(p_inv)
    p_inv.set_defaults(func=cmd_invasion)

    # Power Tournament (Hero / Titan): group top + claimable rewards
    p_pt = _subparser(
        subparsers,
        "power-tournament",
        help="Show Power Tournament top and claim rewards",
        description='Show Power Tournament state and group ranking, and claim available rewards.\n--dry-run is read-only and claims nothing.',
        epilog='examples:\n  hw-genie power-tournament -a Alice --dry-run\n  hw-genie power-tournament -a Alice --top 3',
    )
    _execution_group(p_pt).add_argument(
        "--dry-run",
        action="store_true",
        help="Show state/ranking/claimable rewards without claiming",
    )
    p_pt.add_argument(
        "--top",
        type=int,
        default=POWER_TOURNAMENT_DEFAULT_TOP,
        help=(
            f"Group ranking rows to show "
            f"(default: {POWER_TOURNAMENT_DEFAULT_TOP}, "
            f"max: {POWER_TOURNAMENT_MAX_TOP})"
        ),
    )
    _output_group(p_pt).add_argument("--json", action="store_true", help="Print the result as JSON instead of the formatted display")
    _add_common_options(p_pt)
    p_pt.set_defaults(func=cmd_power_tournament)

    # Arena (status / top / team presets / targeted attack)
    p_arena = _subparser(
        subparsers,
        "arena",
        help="Manage arena status, teams, and attacks",
        usage='hw-genie arena [-h] <subcommand>',
        description='Arena operations: status, ranking, team presets, targeted attacks, and battle-corpus planning.\n-a/--account and --debug may be placed before or after a subcommand.',
    )
    _add_common_options(p_arena)
    arena_sub = p_arena.add_subparsers(prog="hw-genie arena", metavar="<subcommand>", dest="arena_type", required=True)

    p_arena_status = _subparser(
        arena_sub,
        "status",
        help="Show Arena rank, attempts and saved team",
        description='Show Arena rank, remaining attempts/cooldown, the saved Arena team, and the attack window.\nRead-only.',
    )
    _output_group(p_arena_status).add_argument("--json", action="store_true", help="Print the Arena status as JSON")
    _add_common_options(p_arena_status)
    p_arena_status.set_defaults(func=cmd_arena_status)

    p_arena_top = _subparser(
        arena_sub,
        "top",
        help="Show the Arena top-50 ranking",
        description='Show the Arena top-50 ranking.\n--raw prints the raw topGet response as JSON.',
    )
    p_arena_top.add_argument(
        "--limit", type=_positive_int, default=None, help="Max rows to show (default: all returned)"
    )
    _output_group(p_arena_top).add_argument("--raw", "--json", action="store_true", help="Print the raw topGet response as JSON")
    _add_common_options(p_arena_top)
    p_arena_top.set_defaults(func=cmd_arena_top)

    p_arena_plan = _subparser(
        arena_sub,
        "plan",
        help="Recommend attacker lineups from the imported battle corpus",
        description='Recommend attacker lineups against a target rank or userId from the imported battle corpus.\nRequires battles imported by `battle import` (or `battle watch`) for this account. Read-only: nothing is sent.',
        epilog='examples:\n  hw-genie arena plan --rank 12 -a Alice\n  hw-genie arena plan --user-id 12345678 --min-win-rate 0.8 --json',
    )
    plan_target = p_arena_plan.add_mutually_exclusive_group(required=True)
    plan_target.add_argument(
        "--rank", type=_positive_int, default=None, help="Target rank"
    )
    plan_target.add_argument(
        "--user-id", type=_positive_int, default=None, help="Target userId"
    )
    p_arena_plan.add_argument(
        "--min-samples",
        type=_positive_int,
        default=3,
        help="Minimum battles for the gate (default: 3)",
    )
    p_arena_plan.add_argument(
        "--min-win-rate",
        type=float,
        default=1.0,
        help="Minimum win rate for the gate (default: 1.0)",
    )
    p_arena_plan.add_argument(
        "--limit", type=_positive_int, default=10, help="Max plans to show (default: 10)"
    )
    p_arena_plan.add_argument(
        "--candidate-retries",
        type=_non_negative_int,
        default=None,
        help="Candidate list refresh attempts (default: 10)",
    )
    p_arena_plan.add_argument(
        "--game-version",
        dest="game_version",
        default=None,
        help="Only use battles from this server version (default: all)",
    )
    _output_group(p_arena_plan).add_argument(
        "--json", action="store_true", help="Print the plans as JSON"
    )
    _add_common_options(p_arena_plan)
    p_arena_plan.set_defaults(func=cmd_arena_plan)

    p_arena_auto = _subparser(
        arena_sub,
        "auto",
        help="Pick the highest non-guild candidate and attack when the log gate passes",
        description='Pick the highest non-guild Arena candidate and attack when the battle-log gate passes.\nDefault is dry-run (no attack sent); --execute sends arenaAttack and --dry-run overrides --execute.',
        epilog='examples:\n  hw-genie arena auto -a Alice\n  hw-genie arena auto -a Alice --execute',
    )
    _execution_group(p_arena_auto).add_argument(
        "--execute",
        action="store_true",
        help="Send arenaAttack (default: dry-run; no attack is sent)",
    )
    _execution_group(p_arena_auto).add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Only resolve the plan without sending arenaAttack (the default; "
            "overrides --execute when both are given)"
        ),
    )
    p_arena_auto.add_argument(
        "--max-attacks",
        type=_positive_int,
        default=1,
        help="Maximum attacks per invocation (default: 1)",
    )
    p_arena_auto.add_argument(
        "--min-samples",
        type=_positive_int,
        default=3,
        help="Minimum battles for the plan gate (default: 3)",
    )
    p_arena_auto.add_argument(
        "--min-win-rate",
        type=float,
        default=1.0,
        help="Minimum win rate for the plan gate (default: 1.0)",
    )
    p_arena_auto.add_argument(
        "--game-version",
        default=None,
        help="Only use battles from this game version",
    )
    p_arena_auto.add_argument(
        "--candidate-retries",
        type=_non_negative_int,
        default=None,
        help="Candidate list refresh attempts (default: 10)",
    )
    p_arena_auto.add_argument(
        "--allow-same-lineup",
        action="store_true",
        help=(
            "Also use plans from other defenders with the same defense lineup "
            "(default: same-defender plans only)"
        ),
    )
    p_arena_auto.add_argument(
        "--no-stop-on-loss",
        action="store_true",
        help="Continue to the next target after a loss (default: stop)",
    )
    _add_common_options(p_arena_auto)
    p_arena_auto.set_defaults(func=cmd_arena_auto)

    p_arena_target_watch = _subparser(
        arena_sub,
        "target-watch",
        help="Watch candidates whose defense matches --target-heroes and attack "
            "one matching target (refreshes arenaFindEnemies each poll unless "
            "--from-snapshot; --once runs a single poll)",
        description='Watch Arena candidates whose defense matches --target-heroes and attack one matching target.\nRefreshes arenaFindEnemies each poll unless --from-snapshot is given; --once runs a single poll. Default is dry-run; --execute sends arenaAttack.',
        epilog='examples:\n  hw-genie arena target-watch --target-heroes 101 102 103 104 105 -a Alice\n  hw-genie arena target-watch --target-heroes 101 102 103 104 105 --execute -a Alice',
    )
    p_arena_target_watch.add_argument(
        "--team",
        default=None,
        help=(
            "Attack team preset name (default: arena_defaults.team, or the "
            "only preset when one exists)"
        ),
    )
    p_arena_target_watch.add_argument(
        "--target-heroes",
        nargs=5,
        type=_positive_int,
        required=True,
        metavar=("H1", "H2", "H3", "H4", "H5"),
        help="Defense hero IDs to match (pet/banner ignored; order ignored)",
    )
    from hw_genie.battle.engine import DEFAULT_WATCH_MIN_GAP

    p_arena_target_watch.add_argument(
        "--min-gap",
        type=_non_negative_int,
        default=DEFAULT_WATCH_MIN_GAP,
        help=(
            "Minimum ranks above us in the default (findEnemies-refresh) mode "
            f"(default: {DEFAULT_WATCH_MIN_GAP}; 0 = any higher rank; "
            "not used with --from-snapshot)"
        ),
    )
    p_arena_target_watch.add_argument(
        "--interval",
        type=_positive_int,
        default=60,
        help=(
            "Seconds between polls (default: 60; arena attacks are at most "
            "about once per minute)"
        ),
    )
    p_arena_target_watch.add_argument(
        "--once",
        action="store_true",
        help="Run one poll and exit",
    )
    p_arena_target_watch.add_argument(
        "--max-polls",
        type=_positive_int,
        default=None,
        help=(
            "Stop after N polls (default: unlimited until a match/attack). "
            "This is a poll count, not a strict time limit; runtime is about "
            "(N-1)*interval plus capture/API time"
        ),
    )
    p_arena_target_watch.add_argument(
        "--capture-retries",
        type=_non_negative_int,
        default=10,
        help=(
            "Extra arenaFindEnemies calls while capturing 3 matching targets "
            "(default: 10; not used with --from-snapshot)"
        ),
    )
    p_arena_target_watch.add_argument(
        "--from-snapshot",
        action="store_true",
        help=(
            "Watch saved find-enemies candidates WITHOUT refreshing "
            "findEnemies; attack only when the target is beyond the current "
            "rank's max attackable width (topGet only; target must stay in "
            "the top 50)."
        ),
    )
    _execution_group(p_arena_target_watch).add_argument(
        "--execute",
        action="store_true",
        help="Send arenaAttack when a target matches (default: dry-run)",
    )
    _execution_group(p_arena_target_watch).add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Watch and report without sending arenaAttack (the default; "
            "overrides --execute when both are given)"
        ),
    )
    _add_common_options(p_arena_target_watch)
    p_arena_target_watch.set_defaults(func=cmd_arena_target_watch)

    p_arena_find = _subparser(
        arena_sub,
        "find-enemies",
        help="Create saved candidates for `arena target-watch --from-snapshot` "
            "(calls arenaFindEnemies once)",
        description='Call arenaFindEnemies once and save the candidate snapshot for `arena target-watch --from-snapshot` and `arena attack --from-snapshot`.\n--raw prints the saved snapshot as JSON.',
    )
    _output_group(p_arena_find).add_argument(
        "--raw", action="store_true", help="Print the saved snapshot as JSON"
    )
    _add_common_options(p_arena_find)
    p_arena_find.set_defaults(func=cmd_arena_find_enemies)

    p_arena_snapshot = _subparser(
        arena_sub,
        "snapshot",
        help="Show the saved snapshot against current own/target ranks",
        description='Show the saved find-enemies snapshot alongside current own and target ranks.\nRead-only.',
    )
    _add_common_options(p_arena_snapshot)
    p_arena_snapshot.set_defaults(func=cmd_arena_snapshot)

    p_arena_team = _subparser(
        arena_sub,
        "team",
        help="Manage named Arena team presets",
        usage='hw-genie arena team [-h] <subcommand>',
        description='Manage named Arena team presets.\n-a/--account and --debug may be placed before or after a leaf subcommand.',
    )
    _add_common_options(p_arena_team)
    arena_team_sub = p_arena_team.add_subparsers(prog="hw-genie arena team", metavar="<subcommand>", dest="arena_team_action", required=True)

    p_arena_team_set = _subparser(
        arena_team_sub,
        "set",
        help="Create/update a team preset",
        description='Create or update a named Arena team preset.\nSupply --from-saved or exactly five --heroes IDs; preset storage is local to the database.',
        epilog='examples:\n  hw-genie arena team set atk1 --heroes 101 102 103 104 105 -a Alice\n  hw-genie arena team set atk1 --from-saved -a Alice',
    )
    p_arena_team_set.add_argument("name", help="Preset name (e.g. atk1)")
    team_source = p_arena_team_set.add_mutually_exclusive_group(required=True)
    team_source.add_argument(
        "--from-saved", action="store_true", help="Import the in-game saved Arena team"
    )
    team_source.add_argument(
        "--heroes", nargs=5, type=int, metavar="HERO_ID", help="Exactly 5 hero IDs"
    )
    p_arena_team_set.add_argument("--pet", type=int, help="Pet ID (>= 6000)")
    p_arena_team_set.add_argument("--banner", type=int, help="Banner ID")
    p_arena_team_set.add_argument(
        "--favor", action="append", metavar="HERO=PATRON", help="Favor patron (repeatable)"
    )
    p_arena_team_set.add_argument(
        "--default",
        action="store_true",
        help="Use this preset when --team is omitted",
    )
    _add_common_options(p_arena_team_set)
    p_arena_team_set.set_defaults(func=cmd_arena_team_set)

    p_arena_team_list = _subparser(
        arena_team_sub,
        "list",
        help="List team presets",
        description='List stored Arena team presets for the account.\nRead-only.',
    )
    _add_common_options(p_arena_team_list)
    p_arena_team_list.set_defaults(func=cmd_arena_team_list)

    p_arena_team_remove = _subparser(
        arena_team_sub,
        "remove",
        help="Delete a team preset",
        description='Delete a stored Arena team preset.\nLocal database write only.',
    )
    p_arena_team_remove.add_argument("name", help="Preset name")
    _add_common_options(p_arena_team_remove)
    p_arena_team_remove.set_defaults(func=cmd_arena_team_remove)

    from hw_genie.battle.engine import DEFAULT_CANDIDATE_RETRIES

    p_arena_attack = _subparser(
        arena_sub,
        "attack",
        help="Attack a player ranked above you",
        description='Attack a player ranked above the current account (choose --rank or --user-id).\n--dry-run resolves the target and checks range without attacking; --force only applies with --from-snapshot.',
        epilog='examples:\n  hw-genie arena attack --rank 12 -a Alice --dry-run\n  hw-genie arena attack --user-id 12345678 -a Alice',
    )
    target_group = p_arena_attack.add_mutually_exclusive_group(required=True)
    target_group.add_argument("--rank", type=_positive_int, help="Target rank (must be above yours)")
    target_group.add_argument(
        "--user-id", dest="user_id", type=_positive_int, help="Target userId (must be above yours)"
    )
    p_arena_attack.add_argument("--team", help="Team preset name (default: in-game saved Arena team)")
    p_arena_attack.add_argument(
        "--heroes", nargs=5, type=int, metavar="HERO_ID", help="Override with exactly 5 hero IDs"
    )
    p_arena_attack.add_argument("--pet", type=int, help="Override pet ID (>= 6000)")
    p_arena_attack.add_argument("--banner", type=int, help="Override banner ID")
    p_arena_attack.add_argument(
        "--favor", action="append", metavar="HERO=PATRON", help="Override favor patron (repeatable)"
    )
    _execution_group(p_arena_attack).add_argument(
        "--dry-run", action="store_true", help="Resolve target and check range without attacking"
    )
    p_arena_attack.add_argument(
        "--from-snapshot",
        action="store_true",
        help=(
            "Attack a target from the saved snapshot without calling "
            "arenaFindEnemies (experimental)"
        ),
    )
    _execution_group(p_arena_attack).add_argument(
        "--force",
        action="store_true",
        help=(
            "With --from-snapshot, send even when arenaCheckTargetRange is false "
            "(upper-only is still enforced)"
        ),
    )
    p_arena_attack.add_argument(
        "--candidate-retries",
        type=_non_negative_int,
        default=DEFAULT_CANDIDATE_RETRIES,
        metavar="N",
        help=(
            "Extra arenaFindEnemies refreshes while waiting for the target to "
            "appear in the current candidate list (default: "
            f"{DEFAULT_CANDIDATE_RETRIES}; not used with --from-snapshot)"
        ),
    )
    _add_common_options(p_arena_attack)
    p_arena_attack.set_defaults(func=cmd_arena_attack)

    # Battle log corpus (import replays / aggregate win rates)
    p_battle = _subparser(
        subparsers,
        "battle",
        help="Manage the battle log corpus",
        usage='hw-genie battle [-h] <subcommand>',
        description='Battle log corpus operations: import/import-hwa/stats/simulate/config-getters/watch/prune.\n-a/--account and --debug may be placed before or after a subcommand; the corpus is shared across accounts.',
    )
    _add_common_options(p_battle)
    battle_sub = p_battle.add_subparsers(prog="hw-genie battle", metavar="<subcommand>", dest="battle_command", required=True)

    p_battle_import = _subparser(
        battle_sub,
        "import",
        help="Import battle replays from the game API",
        description='Import battle replays from the game API into the local corpus.\n--dry-run parses and validates without writing. --no-sync defers the Turso replica sync to once at the end; run `hw-genie sync` first if the replica is behind SCHEMA_VERSION.',
        epilog='examples:\n  hw-genie battle import -a Alice\n  hw-genie battle import --type grand --limit 20 -a Alice',
    )
    p_battle_import.add_argument(
        "--type",
        dest="battle_type",
        default="arena",
        choices=["arena", "grand", "titan_arena", "toe"],
        help="Replay type to fetch (default: arena; 'toe' is an alias for titan_arena)",
    )
    p_battle_import.add_argument(
        "--limit",
        type=_positive_int,
        default=20,
        help="Replays to fetch (default: 20, the API maximum for battleGetByType)",
    )
    p_battle_import.add_argument(
        "--offset",
        type=_non_negative_int,
        default=0,
        help="Pagination offset (default: 0)",
    )
    _execution_group(p_battle_import).add_argument(
        "--dry-run", action="store_true", help="Parse and validate without writing"
    )
    _execution_group(p_battle_import).add_argument(
        "--no-sync",
        action="store_true",
        help="Skip the per-connection Turso sync while writing; sync once at the end (ignored with --dry-run)",
    )
    _output_group(p_battle_import).add_argument(
        "--json", action="store_true", help="Print the result as JSON"
    )
    _add_common_options(p_battle_import)
    p_battle_import.set_defaults(func=cmd_battle_import)

    p_battle_stats = _subparser(
        battle_sub,
        "stats",
        help="Show win rates by defender or lineup matchup",
        description='Show win rates from the imported battle corpus, grouped by defender or matchup.\nRead-only; --json prints JSON.',
        epilog='examples:\n  hw-genie battle stats -a Alice --json',
    )
    p_battle_stats.add_argument(
        "--type",
        dest="battle_type",
        default=None,
        choices=["arena", "grand", "titan_arena", "toe"],
        help="Filter by battle type ('toe' is an alias for titan_arena)",
    )
    p_battle_stats.add_argument(
        "--defender-id", dest="defender_id", default=None, help="Filter by defender player id"
    )
    p_battle_stats.add_argument(
        "--by",
        choices=["defender", "matchup"],
        default="defender",
        help="Group by defender (default) or lineup matchup",
    )
    p_battle_stats.add_argument(
        "--min-samples",
        type=_positive_int,
        default=1,
        help="Only show groups with at least N battles",
    )
    p_battle_stats.add_argument(
        "--game-version",
        dest="game_version",
        default=None,
        help="Only count battles from this server version (default: all)",
    )
    p_battle_stats.add_argument(
        "--limit", type=_positive_int, default=25, help="Max rows (default: 25)"
    )
    _output_group(p_battle_stats).add_argument(
        "--json", action="store_true", help="Print the result as JSON"
    )
    _add_common_options(p_battle_stats)
    p_battle_stats.set_defaults(func=cmd_battle_stats)

    from hw_genie.battle.engine import (
        SIMULATE_CONFIG_GETTERS as _SIMULATE_CONFIG_GETTERS,
    )

    p_battle_simulate = _subparser(
        battle_sub,
        "simulate",
        help="Re-simulate fetched replays with the headless oracle and record parity",
        description='Re-simulate fetched replays with the headless oracle and record parity results.\n--dry-run simulates without writing sim/comparison rows. --no-sync defers the Turso replica sync to once at the end; run `hw-genie sync` first if the replica is behind SCHEMA_VERSION.',
        epilog='examples:\n  hw-genie battle simulate -a Alice --dry-run',
    )
    p_battle_simulate.add_argument(
        "--type",
        dest="battle_type",
        default="titan_arena",
        choices=["arena", "grand", "titan_arena", "toe"],
        help=(
            "Replay type to simulate (default: titan_arena; 'toe' is an "
            "alias). Arena/grand auto-use get_pvp; --config-getter overrides."
        ),
    )
    p_battle_simulate.add_argument(
        "--limit",
        type=_positive_int,
        default=20,
        help="Replays to simulate (default: 20; 1-20, the API maximum)",
    )
    p_battle_simulate.add_argument(
        "--offset", type=_non_negative_int, default=0, help="Pagination offset (default: 0)"
    )
    p_battle_simulate.add_argument(
        "--battle-id", default=None, help="Simulate only this replay id"
    )
    p_battle_simulate.add_argument(
        "--recycle-every",
        type=_non_negative_int,
        default=100,
        help=(
            "Recreate the headless page after N battles "
            "(default: 100; 0 = never recycle)"
        ),
    )
    p_battle_simulate.add_argument(
        "--config-getter",
        default=None,
        choices=_SIMULATE_CONFIG_GETTERS,
        help=(
            "Override the BattleConfigStorage getter. Default: automatic "
            "(arena/grand -> get_pvp, titan_arena -> get_titanClanPvp)."
        ),
    )
    p_battle_simulate.add_argument(
        "--seeds",
        type=_positive_int,
        default=1,
        help=(
            "Total simulations per replay including the observed seed "
            "(default: 1). Extra deterministic seeds estimate the win rate."
        ),
    )
    p_battle_simulate.add_argument(
        "--headed",
        action="store_true",
        help="Run the browser headed (use when WAF blocks headless Chromium)",
    )
    p_battle_simulate.add_argument(
        "--timeout",
        type=float,
        default=None,
        help=(
            "Page load timeout in seconds (default: 30; 120 with --headed). "
            "The in-page simulation has its own 10s timeout."
        ),
    )
    _execution_group(p_battle_simulate).add_argument(
        "--dry-run",
        action="store_true",
        help="Simulate but do not write sim/comparison rows",
    )
    p_battle_simulate.add_argument(
        "--allow-partial",
        action="store_true",
        help=(
            "Exit 0 when only some replays fail to simulate (default: any "
            "failure exits 1)"
        ),
    )
    _execution_group(p_battle_simulate).add_argument(
        "--no-sync",
        action="store_true",
        help="Skip the per-connection Turso sync while writing; sync once at the end (ignored with --dry-run)",
    )
    _output_group(p_battle_simulate).add_argument(
        "--json", action="store_true", help="Print the parity results as JSON"
    )
    _add_common_options(p_battle_simulate)
    p_battle_simulate.set_defaults(func=cmd_battle_simulate)

    p_battle_getters = _subparser(
        battle_sub,
        "config-getters",
        help="List BattleConfigStorage getters from the game page",
        description='List BattleConfigStorage getters available from the game page.\nRead-only.',
    )
    p_battle_getters.add_argument(
        "--headed",
        action="store_true",
        help="Run the browser headed (use when WAF blocks headless Chromium)",
    )
    p_battle_getters.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="Page load timeout in seconds (default: 30; 120 with --headed)",
    )
    _output_group(p_battle_getters).add_argument(
        "--json", action="store_true", help="Print the getter list as JSON"
    )
    _add_common_options(p_battle_getters)
    p_battle_getters.set_defaults(func=cmd_battle_config_getters)

    p_battle_import_hwa = _subparser(
        battle_sub,
        "import-hwa",
        help="Import an HWAssistant *.json.gz snapshot (arena/GA)",
        description='Import an HWAssistant *.json.gz snapshot (arena/GA sections) into the battle corpus.\n--dry-run parses and validates without writing. --no-sync defers the Turso replica sync to once at the end (recommended for large snapshots); run `hw-genie sync` first if the replica is behind SCHEMA_VERSION.',
        epilog='examples:\n  hw-genie battle import-hwa --source hwa-db-2026.01.01.json.gz -a Alice --dry-run',
    )
    p_battle_import_hwa.add_argument(
        "--source", required=True, help="Path to hwa-db-*.json.gz"
    )
    p_battle_import_hwa.add_argument(
        "--types",
        default="arena,grand",
        help="Comma-separated sections (default: arena,grand)",
    )
    p_battle_import_hwa.add_argument(
        "--limit",
        type=_positive_int,
        default=None,
        help="Max battles to process after the cutoff/offset",
    )
    cutoff_group = p_battle_import_hwa.add_mutually_exclusive_group()
    cutoff_group.add_argument(
        "--days",
        type=_non_negative_int,
        default=None,
        help=(
            "Only battles from the last N days (default: 90; 0 = all). "
            "Older battles are counted as filtered."
        ),
    )
    cutoff_group.add_argument(
        "--since",
        default=None,
        help="Only battles on/after YYYY-MM-DD (UTC)",
    )
    p_battle_import_hwa.add_argument(
        "--offset",
        type=_non_negative_int,
        default=0,
        help="Skip this many battles after the cutoff (default: 0)",
    )
    p_battle_import_hwa.add_argument(
        "--batch-size",
        type=_positive_int,
        default=500,
        help="DB batch size (default: 500)",
    )
    _execution_group(p_battle_import_hwa).add_argument(
        "--dry-run", action="store_true", help="Parse and validate without writing"
    )
    _execution_group(p_battle_import_hwa).add_argument(
        "--no-sync",
        action="store_true",
        help="Skip the per-connection Turso sync while writing; sync once at the end (ignored with --dry-run)",
    )
    _output_group(p_battle_import_hwa).add_argument(
        "--json", action="store_true", help="Print the result as JSON"
    )
    _add_common_options(p_battle_import_hwa)
    p_battle_import_hwa.set_defaults(func=cmd_battle_import_hwa)

    p_battle_watch = _subparser(
        battle_sub,
        "watch",
        help="Poll arena/grand replays and import new battles",
        description="Poll arena/grand replays and import new battles. The battle "
            "corpus is shared by every account: -a/--account only scopes "
            "which account is fetched, while --prune deletes old rows for "
            "all accounts.",
        epilog='examples:\n  hw-genie battle watch -a Alice --once\n  hw-genie battle watch -a Alice --prune --keep-days 90',
    )
    p_battle_watch.add_argument(
        "--types",
        default="arena,grand",
        help="Comma-separated types (default: arena,grand)",
    )
    p_battle_watch.add_argument(
        "--interval",
        type=_positive_int,
        default=300,
        help="Seconds between passes (default: 300)",
    )
    p_battle_watch.add_argument(
        "--limit",
        type=_positive_int,
        default=20,
        help="Replays per type per pass (default: 20; 1-20, the API maximum)",
    )
    p_battle_watch.add_argument(
        "--offset",
        type=_non_negative_int,
        default=0,
        help="Pagination offset passed to battleGetByType (default: 0)",
    )
    p_battle_watch.add_argument(
        "--once", action="store_true", help="Run one pass and exit"
    )
    _execution_group(p_battle_watch).add_argument(
        "--prune",
        action="store_true",
        help=(
            "Delete battles older than --keep-days after each pass, for ALL "
            "accounts in the shared corpus (-a/--account only scopes the "
            "fetch; it does not limit the deletion). Default: keep"
        ),
    )
    p_battle_watch.add_argument(
        "--keep-days",
        type=_non_negative_int,
        default=90,
        help=(
            "Retention in days for --prune (default: 90; 0 = keep all). "
            "Only used when --prune is given; the prune is corpus-wide "
            "(all accounts) regardless of -a/--account."
        ),
    )
    _output_group(p_battle_watch).add_argument(
        "--json", action="store_true", help="One JSON object per pass"
    )
    _add_common_options(p_battle_watch)
    p_battle_watch.set_defaults(func=cmd_battle_watch)

    p_battle_prune = _subparser(
        battle_sub,
        "prune",
        help="Report (default) or delete battle rows older than a cutoff "
            "(all accounts; -a/--account is rejected)",
        description="Report (default) or delete battle rows older than a cutoff. The "
            "battle corpus is shared by every account, so this command always "
            "operates corpus-wide; -a/--account is rejected with exit code 2.",
        epilog='examples:\n  hw-genie battle prune --days 90\n  hw-genie battle prune --days 90 --execute',
    )
    prune_cutoff = p_battle_prune.add_mutually_exclusive_group()
    prune_cutoff.add_argument(
        "--days",
        type=_non_negative_int,
        default=None,
        help="Cutoff in days (default: 90; 0 = all rows)",
    )
    prune_cutoff.add_argument(
        "--before",
        default=None,
        help="Cutoff date YYYY-MM-DD (UTC)",
    )
    _execution_group(p_battle_prune).add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Only report what would be deleted (the default; overrides "
            "--execute when both are given)"
        ),
    )
    _execution_group(p_battle_prune).add_argument(
        "--execute",
        action="store_true",
        help="Actually delete the matching rows (without it, nothing is deleted)",
    )
    _output_group(p_battle_prune).add_argument(
        "--json", action="store_true", help="Print the result as JSON"
    )
    _add_common_options(p_battle_prune)
    p_battle_prune.set_defaults(func=cmd_battle_prune)

    # Chat (guild / personal)
    from hw_genie.commands.chat import CHAT_TYPES as _CHAT_TYPES

    p_chat = _subparser(
        subparsers,
        "chat",
        help="Show chat history",
        description='Show guild, Area of Conquest, or personal chat history.\n--raw and --json are mutually exclusive output formats.',
        epilog='examples:\n  hw-genie chat -a Alice --type clan\n  hw-genie chat -a Alice --type personal --json',
    )
    p_chat.add_argument(
        "--type",
        choices=_CHAT_TYPES,
        default="clan",
        help="Chat type (default: clan; clanDomination = Area of Conquest (AoC); personal without --user-id lists recent talks)",
    )
    p_chat.add_argument(
        "--count",
        type=_positive_int,
        default=50,
        help="Number of messages to display (talks for --type personal; default: 50, clamp 1-200; clanDomination always returns the latest 50)",
    )
    p_chat.add_argument(
        "--last-id",
        dest="last_id",
        default=None,
        help="Pagination: fetch messages before this ID (chatGetAll only; not supported for the personal talk list or clanDomination)",
    )
    p_chat.add_argument(
        "--user-id",
        dest="user_id",
        default=None,
        help="Peer userId for --type personal (omit to list recent talks)",
    )
    raw_json_group = p_chat.add_mutually_exclusive_group()
    raw_json_group.add_argument(
        "--raw", action="store_true", help="Print the raw response JSON (chatGetAll / chatGetTalks)"
    )
    raw_json_group.add_argument(
        "--json", action="store_true", help="Print parsed messages/talks as JSON"
    )
    _add_common_options(p_chat)
    p_chat.set_defaults(func=cmd_chat)

    # Friendly challenge (personal chat)
    from hw_genie.commands.challenge import CHALLENGE_TYPES as _CHALLENGE_TYPES

    p_challenge = _subparser(
        subparsers,
        "challenge",
        help="Send, accept, and battle friendly challenges",
        usage='hw-genie challenge [-h] <subcommand>',
        description='Friendly personal-chat challenges (send/accept/list/config/battle).\n-a/--account and --debug may be placed before or after a subcommand.',
    )
    _add_common_options(p_challenge)
    challenge_sub = p_challenge.add_subparsers(prog="hw-genie challenge", metavar="<subcommand>", dest="challenge_command", required=True)

    p_challenge_send = _subparser(
        challenge_sub,
        "send",
        help="Send a challenge to a player (chatSendChallenge)",
        description='Send a friendly challenge to a player (chatSendChallenge).\n--dry-run resolves the team and prints the plan without sending.',
        epilog='examples:\n  hw-genie challenge send --user-id 12345678 -a Alice --dry-run',
    )
    p_challenge_send.add_argument(
        "--user-id",
        default=None,
        help="Target player id (default: challenge_defaults.user_id)",
    )
    p_challenge_send.add_argument(
        "--type",
        choices=_CHALLENGE_TYPES,
        default=None,
        help="Challenge type (default: challenge_defaults.type or titan)",
    )
    p_challenge_send.add_argument(
        "--heroes",
        type=int,
        nargs="+",
        help="Challenge target/defending team override (default: 1 unit from the saved challenge team)",
    )
    _execution_group(p_challenge_send).add_argument(
        "--dry-run", action="store_true", help="Resolve the team and print the plan only"
    )
    _add_common_options(p_challenge_send)
    p_challenge_send.set_defaults(func=cmd_challenge_send)

    p_challenge_accept = _subparser(
        challenge_sub,
        "accept",
        help="Battle the newest pending challenge (chatAcceptChallenge)",
        description='Battle the newest pending received challenge, or a sent challenge with --sent (chatAcceptChallenge).\n--dry-run shows the discovered messageId and team only.',
        epilog='examples:\n  hw-genie challenge accept -a Alice --dry-run',
    )
    p_challenge_accept.add_argument(
        "--user-id",
        default=None,
        help="Peer player id (default: challenge_defaults.user_id)",
    )
    p_challenge_accept.add_argument(
        "--message-id",
        type=_positive_int,
        default=None,
        help="Explicit challenge messageId (default: newest pending message)",
    )
    p_challenge_accept.add_argument(
        "--sent",
        action="store_true",
        help="Battle a challenge this account sent (sender-side battle) instead of one received",
    )
    p_challenge_accept.add_argument(
        "--heroes",
        type=int,
        nargs="+",
        help="Battle team override (default: full saved challenge team)",
    )
    p_challenge_accept.add_argument(
        "--count",
        type=_positive_int,
        default=200,
        help="Personal thread messages to scan for the challenge messageId (default: 200)",
    )
    _execution_group(p_challenge_accept).add_argument(
        "--dry-run", action="store_true", help="Show the discovered messageId and team only"
    )
    _add_common_options(p_challenge_accept)
    p_challenge_accept.set_defaults(func=cmd_challenge_accept)

    p_challenge_list = _subparser(
        challenge_sub,
        "list",
        help="List challenge messages and messageIds in a thread",
        description='List challenge messages and messageIds in a personal thread.\nRead-only; --json prints parsed JSON.',
    )
    p_challenge_list.add_argument(
        "--user-id", default=None, help="Peer player id (default: challenge_defaults.user_id)"
    )
    p_challenge_list.add_argument(
        "--count",
        type=_positive_int,
        default=200,
        help="Personal thread messages to scan (default: 200)",
    )
    _output_group(p_challenge_list).add_argument("--json", action="store_true", help="Print parsed JSON")
    _add_common_options(p_challenge_list)
    p_challenge_list.set_defaults(func=cmd_challenge_list)

    p_challenge_config = _subparser(
        challenge_sub,
        "config",
        help="Show/set the per-account challenge target (challenge_defaults)",
        description='Show or set the per-account challenge defaults (target userId and challenge type).\n--clear removes all stored defaults.',
    )
    p_challenge_config.add_argument(
        "--user-id", default=None, help="Default target player id"
    )
    p_challenge_config.add_argument(
        "--type",
        choices=_CHALLENGE_TYPES,
        default=None,
        help="Default challenge type",
    )
    p_challenge_config.add_argument(
        "--clear", action="store_true", help="Remove all stored challenge defaults"
    )
    _add_common_options(p_challenge_config)
    p_challenge_config.set_defaults(func=cmd_challenge_config)

    p_challenge_battle = _subparser(
        challenge_sub,
        "battle",
        help="Send a challenge and battle it (same account, or --accept-account)",
        description='Send a challenge and battle it in the same account, or with --accept-account another registered account.\n--dry-run resolves accounts and teams and prints the plan only.',
        epilog='examples:\n  hw-genie challenge battle -a Alice --dry-run\n  hw-genie challenge battle --accept-account Bob -a Alice',
    )
    battle_target = p_challenge_battle.add_mutually_exclusive_group()
    battle_target.add_argument(
        "--user-id",
        default=None,
        help="Peer player id; the sender battles its own challenge on -a (default: challenge_defaults.user_id)",
    )
    battle_target.add_argument(
        "--accept-account",
        default=None,
        help="Registered account that receives and battles the challenge",
    )
    p_challenge_battle.add_argument(
        "--type",
        choices=_CHALLENGE_TYPES,
        default=None,
        help="Challenge type (default: challenge_defaults.type or titan)",
    )
    p_challenge_battle.add_argument(
        "--heroes",
        type=int,
        nargs="+",
        help="Challenge target/defending team override (default: 1 unit from the saved challenge team)",
    )
    p_challenge_battle.add_argument(
        "--accept-heroes",
        type=int,
        nargs="+",
        help="Battle team override (default: full saved challenge team)",
    )
    p_challenge_battle.add_argument(
        "--wait",
        type=_non_negative_int,
        default=10,
        help=(
            "Seconds to wait for the challenge to appear in the accepter's thread "
            "(default: 10; 0 = one immediate check only)"
        ),
    )
    _execution_group(p_challenge_battle).add_argument(
        "--dry-run", action="store_true", help="Resolve accounts/teams and print the plan only"
    )
    _add_common_options(p_challenge_battle)
    p_challenge_battle.set_defaults(func=cmd_challenge_battle)

    # Titan Arena (ToE)
    p_toe = _subparser(
        subparsers,
        "toe",
        help="Run Titan Arena (ToE) operations",
        usage='hw-genie toe [-h] <subcommand>',
        description='Titan Arena (ToE) operations.\n-a/--account and --debug may be placed before or after a subcommand.',
    )
    _add_common_options(p_toe)
    toe_sub = p_toe.add_subparsers(prog="hw-genie toe", metavar="<subcommand>", dest="toe_type", help="ToE operation", required=True)
    p_toe_attack = _subparser(
        toe_sub,
        "attack",
        help="Start a Titan Arena battle with arbitrary titans",
        description='Start a Titan Arena battle with arbitrary titans.\n--dry-run verifies startBattle only; --estimate-only estimates without endBattle. The estimate engine is power-based and the server rejects its EndBattle, so it only plans. --engine hybrid delegates to the userscript via the auth server, and playwright uses headless Chromium (no manual screen required).',
        epilog='examples:\n  hw-genie toe attack -a Alice --dry-run\n  hw-genie toe attack -a Alice --engine hybrid --titans 201 202 203 204 205',
    )
    p_toe_attack.add_argument(
        "--rival",
        required=False,
        default=None,
        help="Rival ID (omitted → auto-select lowest score wall/player via titanArenaGetStatus, threshold=250)",
    )
    p_toe_attack.add_argument(
        "--titans",
        nargs=5,
        type=int,
        required=False,
        default=None,
        metavar="TITAN_ID",
        help="5 titan IDs (omitted → auto-resolve via teamGetAll.titan_arena)",
    )
    _execution_group(p_toe_attack).add_argument("--dry-run", action="store_true", help="Verify startBattle only (no endBattle)")
    p_toe_attack.add_argument("--estimate-only", action="store_true", help="Estimate win/lose without calling endBattle")
    p_toe_attack.add_argument(
        "--engine",
        choices=["estimate", "hybrid", "playwright"],
        default="estimate",
        help="Battle engine: 'estimate' (planning only, default), 'hybrid' (userscript bridge), or 'playwright' (headless Chromium)",
    )
    p_toe_attack.add_argument(
        "--auth-server-url",
        default=_DEFAULT_AUTH_SERVER_URL,
        help="auth server base URL for the JS bridge (used with --engine hybrid)",
    )
    _output_group(p_toe_attack).add_argument(
        "--progress",
        choices=["quiet", "line", "verbose"],
        default="line",
        help="Output compactness: 'quiet' (rival-decided + summary + errors), 'line' (one updating status line per account), or 'verbose' (full per-attempt output)",
    )
    _add_common_options(p_toe_attack)
    p_toe_attack.set_defaults(func=cmd_toe_attack)
    p_toe_run = _subparser(
        toe_sub,
        "run",
        help="Drive a full ToE tier end-to-end (raid + rivals + CompleteTier)",
        description='Drive one Titan Arena (ToE) tier end-to-end: raid, then rivals, then CompleteTier.\nThe default --engine estimate only plans (sends no EndBattle). hybrid delegates sims to the userscript bridge (RAID tiers), playwright uses headless Chromium, and live (EXPERIMENTAL: real battles in the game tab for v302 solo/wall proof) runs in the visible tab and needs re-pinning after game updates. With --engine live, --max-attempts caps the teams tried per round and --seeds/--end-on-loss/--no-end-on-loss/--no-bank-best-loss/--stop-on-loss are ignored (attackScore is max-held).',
        epilog='examples:\n  hw-genie toe run -a Alice                     # estimate (plan only, default)\n  hw-genie toe run -a Alice --engine hybrid     # RAID tier, real sims',
    )
    p_toe_run.add_argument(
        "--titans",
        nargs=5,
        type=int,
        required=False,
        default=None,
        metavar="TITAN_ID",
        help="5 titan IDs (omitted → auto-resolve via teamGetAll.titan_arena)",
    )
    _add_toe_tier_options(
        p_toe_run,
        engine_default="estimate",
        engine_help="Battle engine (default: estimate; see description)",
    )
    p_toe_run.add_argument(
        "--stop-on-loss",
        action="store_true",
        help="Abort the tier after the first losing rival attempt (stops rotation retries; combine --no-end-on-loss and --no-bank-best-loss for no score banking)",
    )

    _add_common_options(p_toe_run)
    p_toe_run.set_defaults(func=cmd_toe_run)
    p_toe_status = _subparser(
        toe_sub,
        "status",
        help="Show Titan Arena status (tier, rivals)",
        description='Show Titan Arena status (tier and rivals) as JSON.\nRead-only.',
    )
    _add_common_options(p_toe_status)
    p_toe_status.set_defaults(func=cmd_toe_status)

    # Daily
    p_daily = _subparser(
        subparsers,
        "daily",
        help="Run the daily routine",
        description='Run the daily routine (item raid plus shopping).\nThe item raid repeats until stamina runs out unless --iterations caps it.',
        epilog='examples:\n  hw-genie daily -a Alice\n  hw-genie daily -a Alice --iterations 5',
    )
    p_daily.add_argument("--curl", "-c", help="Curl command to extract item raid payload")
    p_daily.add_argument(
        "--iterations",
        type=int,
        default=9999,
        help="Item raid iteration count (each request raids 10 times). Default: until stamina runs out.",
    )
    _add_common_options(p_daily)
    p_daily.set_defaults(func=cmd_daily)

    # Quests
    p_quests = _subparser(
        subparsers,
        "quests",
        help="Show quest status and run quest operations",
        description='Show quest status, or execute quest operations to complete quests.\n--execute runs operations (destructive unless --dry-run); --yes skips per-step confirmation. The --set-default/--init-defaults/--edit-defaults options manage account quest configuration in the database.',
        epilog='examples:\n  hw-genie quests -a Alice --dry-run --execute\n  hw-genie quests -a Alice --execute --yes',
    )
    p_quests.add_argument("--show-all", action="store_true", help="Show completed quests too (default: uncompleted only)")
    quests_raw_json_group = p_quests.add_mutually_exclusive_group()
    quests_raw_json_group.add_argument("--raw", action="store_true", help="Print the raw questGetAll response as JSON")
    quests_raw_json_group.add_argument("--json", action="store_true", help="Print the structured quest list as JSON (the data behind the formatted display; --raw prints the raw response)")
    p_quests.add_argument("--category", choices=["daily", "weekly", "guild", "main", "event", "battlepass", "one_time", "unknown"], help="Filter by quest category")
    _execution_group(p_quests).add_argument("--execute", action="store_true", help="Execute operations to complete uncompleted daily quests (destructive; asks confirmation per step unless --yes)")
    _execution_group(p_quests).add_argument("--dry-run", action="store_true", help="Show the quest execution plan without running anything")
    _execution_group(p_quests).add_argument("--yes", action="store_true", help="Skip per-step confirmation (only valid with --execute)")
    p_quests.add_argument("--set-default", nargs=3, metavar=("QUEST_ID", "KEY", "VALUE"), help="Register an account-specific operation arg override (e.g. --set-default 10024 heroId 999, --set-default guild enabled true, or --set-default glyph heroId 46)")
    p_quests.add_argument("--init-defaults", action="store_true", help="Initialize quest_defaults, quest_guild_defaults and guild_glyph_defaults for the account (seed as enabled=false)")
    p_quests.add_argument("--edit-defaults", action="store_true", help="Edit quest_defaults interactively (numbered selection wizard)")
    _add_common_options(p_quests)
    p_quests.set_defaults(func=cmd_quests)

    # Gift (element gift: heroTitanGiftLevelUp / heroTitanGiftDrop)
    p_gift = _subparser(
        subparsers,
        "gift",
        help="Show element gift status and upgrade or reset gifts",
        usage='hw-genie gift [-h] <subcommand>',
        description='Element gift batch operations: status, up, and reset.\n-a/--account and --debug may be placed before or after a subcommand.',
    )
    _add_common_options(p_gift)
    gift_sub = p_gift.add_subparsers(prog="hw-genie gift", metavar="<subcommand>", dest="action", required=True)
    p_gift_status = _subparser(
        gift_sub,
        "status",
        help="Show gift levels, coin balance and what up/reset would do",
        description='Show element gift levels and coin balance, and what up/reset would do.\n--raw prints the parsed gift state as JSON; read-only.',
    )
    _output_group(p_gift_status).add_argument("--raw", "--json", action="store_true", help="Print the parsed gift state as JSON")
    _add_common_options(p_gift_status)
    p_gift_status.set_defaults(func=cmd_gift)
    p_gift_up = _subparser(
        gift_sub,
        "up",
        help="Max the gift for all heroes, strongest first, as far as the coins allow",
        description='Max the element gift for heroes, strongest first, as far as gift coins allow.\n--dry-run shows the plan without sending any gift operation; --yes skips the confirmation prompt.',
        epilog='examples:\n  hw-genie gift up -a Alice --dry-run\n  hw-genie gift up -a Alice --yes',
    )
    p_gift_up.add_argument("--limit", type=int, help="Upgrade at most N heroes in this run")
    _execution_group(p_gift_up).add_argument("--dry-run", action="store_true", help="Show the plan without sending any gift operation")
    _execution_group(p_gift_up).add_argument("--yes", action="store_true", help="Skip the confirmation prompt")
    _add_common_options(p_gift_up)
    p_gift_up.set_defaults(func=cmd_gift)
    p_gift_reset = _subparser(
        gift_sub,
        "reset",
        help="Drop the gift of low-power heroes to recover the coins (gift coins are refunded in full)",
        description='Drop the element gift of low-power heroes to recover gift coins in full.\n--dry-run shows the plan without sending any gift operation; --yes skips the confirmation prompt.',
        epilog='examples:\n  hw-genie gift reset -a Alice --dry-run\n  hw-genie gift reset -a Alice --max-power 50000 --yes',
    )
    p_gift_reset.add_argument(
        "--max-power", type=int, help="Drop heroes whose current power is at or below this value (default: 100000)"
    )
    p_gift_reset.add_argument("--limit", type=int, help="Drop at most N heroes in this run")
    _execution_group(p_gift_reset).add_argument("--dry-run", action="store_true", help="Show the plan without sending any gift operation")
    _execution_group(p_gift_reset).add_argument("--yes", action="store_true", help="Skip the confirmation prompt")
    _add_common_options(p_gift_reset)
    p_gift_reset.set_defaults(func=cmd_gift)

    # Web Gift links (catalog sync / status / claim results)
    p_web_gift = _subparser(
        subparsers,
        "web-gift",
        help="Manage Web Gift links and claim results",
        usage='hw-genie web-gift [-h] <subcommand>',
        description='Sync the Web Gift link catalog from public sources, show pending links for an account, and show recorded claim results.',
    )
    _add_common_options(p_web_gift)
    web_gift_sub = p_web_gift.add_subparsers(
        prog="hw-genie web-gift",
        metavar="<subcommand>",
        dest="web_gift_action",
        required=True,
    )
    p_web_gift_sync = _subparser(
        web_gift_sub,
        "sync",
        help="Sync the Web Gift catalog from all sources",
        description='Fetch the official community API, Solfors, and auxiliary sources, merge them, and update the catalog.\n--dry-run fetches and merges without writing to the database or pruning.\nExits 1 when every source fails.',
        epilog="examples:\n  hw-genie web-gift sync --dry-run\n  hw-genie web-gift sync",
    )
    _execution_group(p_web_gift_sync).add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch and merge without database writes or pruning",
    )
    _add_common_options(p_web_gift_sync, account=False)
    p_web_gift_sync.set_defaults(func=cmd_web_gift_sync)

    p_web_gift_status = _subparser(
        web_gift_sub,
        "status",
        help="Show pending Web Gift links for an account",
        description='Sync the catalog (unless --dry-run) and show valid, unclaimed Web Gift links for the account.\nSource failures (including all sources failing) and best-effort sync warnings (expired-row deletion, protected-gift touch, retention pruning, sync-time load_catalog failures) are warnings only: the stored catalog is still shown and the command exits 0. Other errors (account resolution, upsert_catalog failures, unexpected sync failures, catalog reads while displaying status such as get_pending_gifts) exit 1.\n--raw prints the result as JSON.',
        epilog="examples:\n  hw-genie web-gift status -a Alice\n  hw-genie web-gift status -a Alice --raw",
    )
    _execution_group(p_web_gift_status).add_argument(
        "--dry-run",
        action="store_true",
        help="Use the stored catalog without syncing or writing",
    )
    _output_group(p_web_gift_status).add_argument(
        "--raw",
        "--json",
        action="store_true",
        help="Print the pending links as JSON",
    )
    _add_common_options(p_web_gift_status)
    p_web_gift_status.set_defaults(func=cmd_web_gift_status)

    p_web_gift_result = _subparser(
        web_gift_sub,
        "result",
        help="Show recorded Web Gift claim results",
        description='Show Web Gift claim results recorded by the userscript via the auth server.',
        epilog="examples:\n  hw-genie web-gift result\n  hw-genie web-gift result -a Alice --raw",
    )
    p_web_gift_result.add_argument(
        "--limit",
        "-n",
        type=_positive_int,
        default=50,
        help="Max claim rows to show (default: 50)",
    )
    _output_group(p_web_gift_result).add_argument(
        "--raw",
        "--json",
        action="store_true",
        help="Print claim results as JSON",
    )
    _add_common_options(p_web_gift_result)
    p_web_gift_result.set_defaults(func=cmd_web_gift_result)

    # Hero skill upgrades (heroUpgradeSkill; spend leftover skill points only)
    p_skill = _subparser(
        subparsers,
        "skill",
        help="Show skill status and upgrade hero skills",
        usage='hw-genie skill [-h] <subcommand>',
        description='Hero skill operations: status and up.\nSpends existing skill points on unmaxed hero skills; never buys skill points. -a/--account and --debug may be placed before or after a subcommand.',
    )
    _add_common_options(p_skill)
    skill_sub = p_skill.add_subparsers(prog="hw-genie skill", metavar="<subcommand>", dest="action", required=True)
    p_skill_status = _subparser(
        skill_sub,
        "status",
        help="Show skill points and unmaxed hero skills",
        description='Show skill points (userGetInfo refillable id 2) and unmaxed hero skills.\n--raw prints the parsed skill state as JSON; read-only.',
        epilog="examples:\n  hw-genie skill status -a Alice",
    )
    _output_group(p_skill_status).add_argument("--raw", "--json", action="store_true", help="Print the parsed skill state as JSON")
    _add_common_options(p_skill_status)
    p_skill_status.set_defaults(func=cmd_skill)
    p_skill_up = _subparser(
        skill_sub,
        "up",
        help="Spend leftover skill points on unmaxed hero skills",
        description='Spend available skill points on unmaxed hero skills (never buys skill points).\n--dry-run shows the plan without sending heroUpgradeSkill; --yes skips the confirmation prompt.',
        epilog="examples:\n  hw-genie skill up -a Alice --dry-run\n  hw-genie skill up -a Alice --yes --limit 3",
    )
    p_skill_up.add_argument("--limit", type=int, help="Upgrade at most N skill levels (skill points) in this run")
    _execution_group(p_skill_up).add_argument("--dry-run", action="store_true", help="Show the plan without sending any heroUpgradeSkill call")
    _execution_group(p_skill_up).add_argument("--yes", action="store_true", help="Skip the confirmation prompt")
    _add_common_options(p_skill_up)
    p_skill_up.set_defaults(func=cmd_skill)

    # Sync
    p_sync = _subparser(
        subparsers,
        "sync",
        help="Sync local Turso replica with cloud",
        description='Sync the local Turso replica with the cloud database.\nRun this when the replica is behind the client SCHEMA_VERSION.\n--rebuild backs up and recreates a stale or corrupt embedded replica before syncing and prunes old backups according to backup retention.',
    )
    p_sync.add_argument(
        "--rebuild",
        action="store_true",
        help="Back up the local Turso Sync replica and sidecars, prune old backups per HW_SYNC_BACKUP_KEEP, reset caches, and bootstrap a fresh replica before syncing (plain SQLite is never touched)",
    )
    _add_common_options(p_sync, account=False)
    p_sync.set_defaults(func=cmd_sync)

    # DB check (detect broken config JSON rows)
    p_db_check = _subparser(
        subparsers,
        "db-check",
        help="Scan account_configs for broken config JSON rows",
        description='Scan account_configs for broken config JSON rows.\nExits 1 when any broken row is found; read-only.',
    )
    _output_group(p_db_check).add_argument("--json", action="store_true", help="Print the broken rows as JSON")
    _add_common_options(p_db_check, account=False)
    p_db_check.set_defaults(func=cmd_db_check)

    # Multi (single-process across accounts; concurrency follows each mode's default; one subparser per mode)
    # --parallel / --debug / --quiet are defined on the body and on every
    # mode leaf (via _add_multi_common), so they work before and after the
    # mode name. Positional accounts are defined only on every mode leaf.
    # Mode-specific options exist only on their mode leaf and are rejected by
    # argparse on any other mode. Long options on multi must be spelled in full.
    p_multi = _subparser(
        subparsers,
        "multi",
        help="Run a routine for all accounts inside one process",
        description="Run one routine against every registered account (or the listed accounts) "
            "in a single process, with concurrency following each mode's default "
            "(multi asgard-raid runs one account at a time by default).\n"
            "Choose a mode; accounts are positional arguments of the mode leaf. "
            "--parallel/--debug/--quiet may be placed before or after the mode name.",
        usage="hw-genie multi [-h] <mode> [options]",
        epilog="examples:\n  hw-genie multi daily Alice\n  hw-genie multi toe --engine live --parallel 1 Alice Bob\n  hw-genie multi --parallel 2 battle --prune --keep-days 90",
    )
    _add_multi_common(
        p_multi,
        include_accounts=False,
        parallel_help=_PARALLEL_HELP_MODE_DEFAULT,
    )
    multi_sub = p_multi.add_subparsers(prog="hw-genie multi", dest="mode", metavar="<mode>", help="Mode", required=True)

    p_multi_daily = _subparser(
        multi_sub,
        "daily",
        help="Daily routine for each account",
        description="Run the daily routine (item raid plus shopping) for each selected account.\n--dry-run is not supported in this mode.",
        epilog="examples:\n  hw-genie multi daily\n  hw-genie multi daily Alice --iterations 5",
    )
    p_multi_daily.add_argument(
        "--iterations",
        type=int,
        default=9999,
        help="Item raid iteration count (each request raids 10 times). Default: until stamina runs out.",
    )
    _add_multi_common(p_multi_daily)
    p_multi_daily.set_defaults(func=cmd_multi)

    p_multi_full = _subparser(
        multi_sub,
        "full",
        help="Full routine (hero raid + shop + daily) for each account",
        description="Run the full routine (hero raid, shopping, then daily) for each selected account.\n--dry-run is not supported in this mode.",
        epilog="examples:\n  hw-genie multi full\n  hw-genie multi full Alice Bob --iterations 5",
    )
    p_multi_full.add_argument(
        "--iterations",
        type=int,
        default=9999,
        help="Item raid iteration count (each request raids 10 times). Default: until stamina runs out.",
    )
    _add_multi_common(p_multi_full)
    p_multi_full.set_defaults(func=cmd_multi)

    p_multi_quests = _subparser(
        multi_sub,
        "quests",
        help="Daily quest auto-completion for each account",
        description="Run quest auto-completion for each selected account.\n--dry-run shows the execution plan without running anything.",
        epilog="examples:\n  hw-genie multi quests\n  hw-genie multi quests Alice --dry-run",
    )
    _execution_group(p_multi_quests).add_argument(
        "--dry-run",
        action="store_true",
        help="Show the execution plan without running anything",
    )
    _add_multi_common(
        p_multi_quests, parallel_help=_PARALLEL_HELP_DRY_RUN_SEQUENTIAL
    )
    p_multi_quests.set_defaults(func=cmd_multi)

    p_multi_asgard_shop = _subparser(
        multi_sub,
        "asgard-shop",
        help="Asgard shop auto-buy for each account (Osh/Maestro weeks)",
        description="Buy Asgard shop buffs for each selected account, auto-detecting the Osh/Maestro week.\n--dry-run is not supported in this mode; use --gold/--no-gold to force gold buff purchases.",
        epilog="examples:\n  hw-genie multi asgard-shop\n  hw-genie multi asgard-shop Alice --no-gold",
    )
    _add_gold_options(p_multi_asgard_shop)
    _add_multi_common(p_multi_asgard_shop)
    p_multi_asgard_shop.set_defaults(func=cmd_multi)

    p_multi_asgard_raid = _subparser(
        multi_sub,
        "asgard-raid",
        help="Run registered Asgard boss teams for each account",
        description="Run the enabled Asgard boss-battle teams for each selected account.\nEach account spends boss attempts, so a real run requires --yes; --dry-run shows the plan only.\nAccounts run one at a time by default (HW_MAX_PARALLEL is always ignored for asgard-raid); pass --parallel N (2 or more) to overlap them (--parallel 1 stays sequential, values below 1 exit 2).\n--dry-run still validates --parallel (values below 1 exit 2) but ignores it and always runs sequentially.",
        epilog="examples:\n  hw-genie multi asgard-raid --dry-run\n  hw-genie multi asgard-raid --yes",
    )
    _execution_group(p_multi_asgard_raid).add_argument(
        "--yes",
        action="store_true",
        help="Required to spend boss attempts on every selected account",
    )
    _execution_group(p_multi_asgard_raid).add_argument(
        "--dry-run",
        action="store_true",
        help="Show the plan without starting battles",
    )
    _add_multi_common(
        p_multi_asgard_raid,
        parallel_help=(
            "Max concurrent accounts (asgard-raid defaults to 1 and always "
            "ignores HW_MAX_PARALLEL; --parallel 1 stays sequential, 2 or "
            "more overlaps accounts, values below 1 exit 2; --dry-run "
            "validates then ignores it to run sequentially)"
        ),
    )
    p_multi_asgard_raid.set_defaults(func=cmd_multi)

    p_multi_consumable = _subparser(
        multi_sub,
        "consumable",
        help="Consume registered consumables for each account",
        description="Consume every registered consumable target for each selected account.\n--dry-run shows the consumption plan without consuming anything.",
        epilog="examples:\n  hw-genie multi consumable --dry-run\n  hw-genie multi consumable Alice --lib 1001",
    )
    p_multi_consumable.add_argument(
        "--lib",
        type=int,
        action="append",
        help="Target consumable libId (repeatable; default: registered targets)",
    )
    p_multi_consumable.add_argument(
        "--method",
        help="Override the RPC method (e.g. consumableUseLootBox)",
    )
    _execution_group(p_multi_consumable).add_argument(
        "--dry-run",
        action="store_true",
        help="Show the consumption plan without consuming anything",
    )
    _add_multi_common(
        p_multi_consumable, parallel_help=_PARALLEL_HELP_DRY_RUN_SEQUENTIAL
    )
    p_multi_consumable.set_defaults(func=cmd_multi)

    p_multi_toe = _subparser(
        multi_sub,
        "toe",
        help="Titan Arena tier clear for each account",
        description="Drive one Titan Arena tier end-to-end for each selected account: raid, then rivals, then CompleteTier.\n"
            "The default --engine here is hybrid (unlike single `toe run`, whose default --engine is estimate); "
            "live runs v302 solo/wall real battles in each visible game tab (EXPERIMENTAL: re-pin after game updates). "
            "With --engine live, --max-attempts caps the teams tried per round and --seeds/--end-on-loss/"
            "--no-end-on-loss/--no-bank-best-loss are ignored (attackScore is max-held). "
            "--dry-run is not supported in this mode, so preview a single account with `toe attack --dry-run` first.",
        epilog="examples:\n  hw-genie multi toe Alice Bob\n  hw-genie multi toe --engine live --parallel 1 Alice",
    )
    _add_toe_tier_options(
        p_multi_toe,
        engine_default="hybrid",
        engine_help="Battle engine (default: hybrid; see description)",
    )
    _add_multi_common(p_multi_toe)
    p_multi_toe.set_defaults(func=cmd_multi)

    p_multi_seers_game = _subparser(
        multi_sub,
        "seers-game",
        help="Play Seer's Game for each account until coins run out",
        description="Play Seer's Game for each selected account until its coins run out.\n--dry-run only shows state and coin balance.",
        epilog="examples:\n  hw-genie multi seers-game --dry-run\n  hw-genie multi seers-game Alice --pick 2 --max-games 3",
    )
    p_multi_seers_game.add_argument(
        "--pick",
        type=int,
        default=2,
        help="Card to pick each round (default: 2; validated against live event.size)",
    )
    p_multi_seers_game.add_argument(
        "--max-games",
        type=int,
        default=None,
        help="Max games to play (default: until coins run out)",
    )
    _execution_group(p_multi_seers_game).add_argument(
        "--dry-run",
        action="store_true",
        help="Show state/coin balance without playing",
    )
    _add_multi_common(
        p_multi_seers_game, parallel_help=_PARALLEL_HELP_DRY_RUN_SEQUENTIAL
    )
    p_multi_seers_game.set_defaults(func=cmd_multi)

    p_multi_fates_wish = _subparser(
        multi_sub,
        "fates-wish",
        help="Spin all Wish Coins and play all Treasure of Fate games for each account",
        description="Spin all Wish Coins (up to 10 per request) and complete all Treasure of Fate games for each selected account.\n--dry-run only shows state and balances.",
        epilog="examples:\n  hw-genie multi fates-wish --dry-run\n  hw-genie multi fates-wish Alice",
    )
    _execution_group(p_multi_fates_wish).add_argument(
        "--dry-run",
        action="store_true",
        help="Show state/balances and the plan without spinning or playing",
    )
    _add_multi_common(
        p_multi_fates_wish, parallel_help=_PARALLEL_HELP_DRY_RUN_SEQUENTIAL
    )
    p_multi_fates_wish.set_defaults(func=cmd_multi)

    p_multi_invasion = _subparser(
        multi_sub,
        "invasion",
        help="Clear Invasion chapter 1 for each account",
        description=f"Clear an Invasion chapter for each selected account: auto-detect Titan/Hero, select emblems, buy fragments in the detected stall shop, and battle bosses through the game-engine bridge.\n--farm repeats chapter clears per account by re-entering after chapter completion, lives exhausted, {_INV_MAX_LOSSES_PER_BOSS} consecutive losses to the same boss, insufficient units, or --stop-before-last/--surrender-before-last until the remaining event quest wins are reached (or --max-wins N, which explicitly adds N wins without reading quest progress). When --max-wins is omitted it stops immediately if the win quest is already complete and falls back to {_INV_DEFAULT_FARM_MAX_WINS} wins only when quest progress cannot be determined (invasion_getInfo / questGetAll read or parse failure, unknown event id, etc.).\n--dry-run only shows state/shop/team plans without changing anything.",
        epilog="examples:\n  hw-genie multi invasion --dry-run\n  hw-genie multi invasion Alice",
    )
    _execution_group(p_multi_invasion).add_argument(
        "--dry-run",
        action="store_true",
        help="Show state/shop plan without switching chapters, buying, or battling",
    )
    p_multi_invasion.add_argument(
        "--chapter-id",
        type=_positive_int,
        default=None,
        help="Invasion chapter id (default: auto-detect from active chapter / event id)",
    )
    _execution_group(p_multi_invasion).add_argument(
        "--stop-before-last",
        action="store_true",
        help="Stop before fighting the last boss",
    )
    _execution_group(p_multi_invasion).add_argument(
        "--surrender-before-last",
        action="store_true",
        help="Stop before the last boss and send invasion_resetChapter to surrender",
    )
    _execution_group(p_multi_invasion).add_argument(
        "--farm",
        action="store_true",
        help=f"Repeat chapter clears by re-entering after completion/lives-out/{_INV_MAX_LOSSES_PER_BOSS} consecutive boss losses/insufficient units/stop or surrender until remaining event quest wins (or --max-wins; fallback {_INV_DEFAULT_FARM_MAX_WINS} only if quest progress cannot be determined from invasion_getInfo/questGetAll)",
    )
    _execution_group(p_multi_invasion).add_argument(
        "--max-wins",
        type=_positive_int,
        default=None,
        help=f"Additional wins to stop --farm at (default: remaining event quest wins; fallback {_INV_DEFAULT_FARM_MAX_WINS} only when quest progress cannot be determined from invasion_getInfo/questGetAll; requires --farm)",
    )
    _execution_group(p_multi_invasion).add_argument(
        "--battle-delay",
        type=_non_negative_float,
        default=None,
        help=f"Seconds to wait before each invasion_bossEnd (default: {_INV_DEFAULT_BATTLE_DELAY:g}; for server speed checks)",
    )
    p_multi_invasion.add_argument(
        "--engine",
        choices=("hybrid", "playwright"),
        default="hybrid",
        help="Battle simulation engine for invasion_bossEnd progress (default: hybrid via auth-server + Dev userscript)",
    )
    p_multi_invasion.add_argument(
        "--auth-server-url",
        default=_DEFAULT_AUTH_SERVER_URL,
        help=f"Auth server URL for the hybrid battle bridge (default: {_DEFAULT_AUTH_SERVER_URL})",
    )
    _add_multi_common(
        p_multi_invasion, parallel_help=_PARALLEL_HELP_DRY_RUN_SEQUENTIAL
    )
    p_multi_invasion.set_defaults(func=cmd_multi)

    p_multi_power_tournament = _subparser(
        multi_sub,
        "power-tournament",
        help="Power Tournament status and claimable rewards for each account",
        description="Show Power Tournament state and group ranking for each selected account, and claim available rewards.\n--dry-run is read-only and claims nothing.",
        epilog="examples:\n  hw-genie multi power-tournament --dry-run\n  hw-genie multi power-tournament Alice --top 3",
    )
    p_multi_power_tournament.add_argument(
        "--top",
        type=int,
        default=POWER_TOURNAMENT_DEFAULT_TOP,
        help=f"Group ranking rows to show (default: {POWER_TOURNAMENT_DEFAULT_TOP}, max: {POWER_TOURNAMENT_MAX_TOP})",
    )
    _execution_group(p_multi_power_tournament).add_argument(
        "--dry-run",
        action="store_true",
        help="Show state/ranking/claimable rewards without claiming",
    )
    _add_multi_common(
        p_multi_power_tournament, parallel_help=_PARALLEL_HELP_DRY_RUN_SEQUENTIAL
    )
    p_multi_power_tournament.set_defaults(func=cmd_multi)

    p_multi_web_gift = _subparser(
        multi_sub,
        "web-gift",
        help="Show pending Web Gift links for each account",
        description="Sync the Web Gift catalog once and show valid, unclaimed links for each selected account.\nSource failures (including all sources failing) and best-effort sync warnings (expired-row deletion, protected-gift touch, retention pruning, sync-time load_catalog failures) are warnings only: the stored catalog is still shown and the command exits 0. Other errors (account resolution, upsert_catalog failures, unexpected sync failures, catalog reads while displaying status such as get_pending_gifts) exit 1.\n--dry-run reads the stored catalog without syncing or writing.",
        epilog="examples:\n  hw-genie multi web-gift --dry-run\n  hw-genie multi web-gift Alice",
    )
    _execution_group(p_multi_web_gift).add_argument(
        "--dry-run",
        action="store_true",
        help="Read the stored catalog without syncing or writing",
    )
    _add_multi_common(
        p_multi_web_gift, parallel_help=_PARALLEL_HELP_DRY_RUN_SEQUENTIAL
    )
    p_multi_web_gift.set_defaults(func=cmd_multi)

    p_multi_gift_up = _subparser(
        multi_sub,
        "gift-up",
        help="Max element gifts for each account (requires --yes)",
        description="Max the element gift for heroes of each selected account, strongest first, as far as gift coins allow.\nWrites to every account without prompting, so a real run requires --yes; --dry-run shows the plan only.",
        epilog="examples:\n  hw-genie multi gift-up --dry-run\n  hw-genie multi gift-up Alice --yes --limit 5",
    )
    p_multi_gift_up.add_argument(
        "--limit",
        type=int,
        help="Max heroes per account (default: every hero the coins allow, strongest first)",
    )
    _execution_group(p_multi_gift_up).add_argument(
        "--yes",
        action="store_true",
        help="Required to run without confirmation on every selected account",
    )
    _execution_group(p_multi_gift_up).add_argument(
        "--dry-run",
        action="store_true",
        help="Show the plan without sending any gift operation",
    )
    _add_multi_common(
        p_multi_gift_up, parallel_help=_PARALLEL_HELP_DRY_RUN_SEQUENTIAL
    )
    p_multi_gift_up.set_defaults(func=cmd_multi)

    p_multi_gift_reset = _subparser(
        multi_sub,
        "gift-reset",
        help="Drop low-power element gifts for each account (requires --yes)",
        description="Drop the element gift of low-power heroes for each selected account to recover gift coins in full.\nWrites to every account without prompting, so a real run requires --yes; --dry-run shows the plan only.",
        epilog="examples:\n  hw-genie multi gift-reset --dry-run\n  hw-genie multi gift-reset Alice --yes --max-power 50000",
    )
    p_multi_gift_reset.add_argument(
        "--limit",
        type=int,
        help="Max heroes per account (default: every hero at or below --max-power, power desc)",
    )
    p_multi_gift_reset.add_argument(
        "--max-power",
        type=int,
        help="Power ceiling: drop gifts of heroes at or below this power (default: 100000)",
    )
    _execution_group(p_multi_gift_reset).add_argument(
        "--yes",
        action="store_true",
        help="Required to run without confirmation on every selected account",
    )
    _execution_group(p_multi_gift_reset).add_argument(
        "--dry-run",
        action="store_true",
        help="Show the plan without sending any gift operation",
    )
    _add_multi_common(
        p_multi_gift_reset, parallel_help=_PARALLEL_HELP_DRY_RUN_SEQUENTIAL
    )
    p_multi_gift_reset.set_defaults(func=cmd_multi)

    p_multi_skill_up = _subparser(
        multi_sub,
        "skill-up",
        help="Spend leftover skill points for each account (requires --yes)",
        description="Spend available skill points on unmaxed hero skills for each selected account (never buys skill points).\nWrites to every account without prompting, so a real run requires --yes; --dry-run shows the plan only.\n--watch repeats rounds on an interval until all unlocked skills are maxed, --max-runs is reached, the session expires, or cancelled.",
        epilog="examples:\n  hw-genie multi skill-up --dry-run\n  hw-genie multi skill-up Alice --yes --limit 3\n  hw-genie multi skill-up Alice --yes --watch --interval 10",
    )
    p_multi_skill_up.add_argument(
        "--limit",
        type=int,
        help="Upgrade at most N skill levels (skill points) per account",
    )
    p_multi_skill_up.add_argument(
        "--watch",
        action="store_true",
        help=(
            "Repeat rounds until all unlocked skills are maxed, --max-runs is reached, "
            "the session expires, or cancelled (requires --yes; incompatible with --dry-run)"
        ),
    )
    p_multi_skill_up.add_argument(
        "--interval",
        type=int,
        metavar="MINUTES",
        help=(
            "Minutes between rounds in --watch mode "
            f"(1 or more; requires --watch; default: {SKILL_WATCH_DEFAULT_INTERVAL_MINUTES})"
        ),
    )
    p_multi_skill_up.add_argument(
        "--max-runs",
        type=int,
        metavar="N",
        help="Maximum rounds per account in --watch mode (1 or more; requires --watch; default: unlimited)",
    )
    _execution_group(p_multi_skill_up).add_argument(
        "--yes",
        action="store_true",
        help="Required to run without confirmation on every selected account",
    )
    _execution_group(p_multi_skill_up).add_argument(
        "--dry-run",
        action="store_true",
        help="Show the plan without sending any heroUpgradeSkill call",
    )
    _add_multi_common(
        p_multi_skill_up, parallel_help=_PARALLEL_HELP_DRY_RUN_SEQUENTIAL
    )
    p_multi_skill_up.set_defaults(func=cmd_multi)

    p_multi_challenge = _subparser(
        multi_sub,
        "challenge",
        help="Send one friendly challenge per account (requires --yes)",
        description="Send a friendly challenge from each selected account to its configured target and battle it there.\nEach account sends a real message, so a real run requires --yes; --dry-run is read-only.",
        epilog="examples:\n  hw-genie multi challenge --dry-run\n  hw-genie multi challenge --user-id 12345678 --yes",
    )
    p_multi_challenge.add_argument(
        "--user-id",
        dest="challenge_user_id",
        default=None,
        help="Target player id (default: each account's challenge_defaults.user_id)",
    )
    p_multi_challenge.add_argument(
        "--type",
        dest="challenge_type",
        choices=list(_CHALLENGE_TYPES),
        default=None,
        help="Challenge type (default: challenge_defaults.type or titan)",
    )
    p_multi_challenge.add_argument(
        "--wait",
        dest="challenge_wait",
        type=_non_negative_int,
        default=10,
        help="Seconds to wait for the challenge message (default: 10; 0 = one immediate check)",
    )
    _execution_group(p_multi_challenge).add_argument(
        "--yes",
        action="store_true",
        help="Required to send a challenge from every selected account",
    )
    _execution_group(p_multi_challenge).add_argument(
        "--dry-run",
        action="store_true",
        help="Resolve teams and print the plan only",
    )
    _add_multi_common(
        p_multi_challenge, parallel_help=_PARALLEL_HELP_DRY_RUN_SEQUENTIAL
    )
    p_multi_challenge.set_defaults(func=cmd_multi)

    p_multi_battle = _subparser(
        multi_sub,
        "battle",
        help="Import battle replays for each account (optional corpus-wide prune)",
        description="Import arena/grand battle replays for each selected account into the shared corpus.\n--prune additionally deletes battles older than --keep-days once, corpus-wide for all accounts; --dry-run is not supported in this mode.",
        epilog="examples:\n  hw-genie multi battle\n  hw-genie multi battle --parallel 2 --prune --keep-days 90",
    )
    p_multi_battle.add_argument(
        "--battle-types",
        default="arena,grand",
        help="Replay types to import (default: arena,grand)",
    )
    p_multi_battle.add_argument(
        "--battle-limit",
        type=_positive_int,
        default=20,
        help="Replays fetched per type per account (default: 20, the API maximum)",
    )
    p_multi_battle.add_argument(
        "--keep-days",
        type=_non_negative_int,
        default=90,
        help="Battle retention in days for --prune (default: 90; 0 = keep all)",
    )
    _execution_group(p_multi_battle).add_argument(
        "--prune",
        action="store_true",
        help="Delete battles older than --keep-days after the run (corpus-wide, not per account)",
    )
    _add_multi_common(p_multi_battle)
    p_multi_battle.set_defaults(func=cmd_multi)

    p_multi_arena_watch = _subparser(
        multi_sub,
        "arena-watch",
        help="Watch saved Arena candidates for each account (default dry-run)",
        description="Watch each account's saved Arena candidates and attack only when a target moves out-of-band.\nDefault is dry-run; --execute sends arenaAttack on every account and requires --yes. Run `arena find-enemies` per account first, or pass --capture.",
        epilog="examples:\n  hw-genie multi arena-watch\n  hw-genie multi arena-watch Alice --execute --yes\n  hw-genie multi arena-watch --capture --target-heroes 101 102 103 104 105 --once",
    )
    p_multi_arena_watch.add_argument(
        "--team",
        default=None,
        help="Arena team preset (default: each account's arena_defaults.team, else its only preset; create one with `arena team set --default`)",
    )
    p_multi_arena_watch.add_argument(
        "--target-heroes",
        nargs=5,
        type=_positive_int,
        default=None,
        metavar=("H1", "H2", "H3", "H4", "H5"),
        help="Defense hero IDs to watch (optional; without it each account watches its highest saved candidate)",
    )
    p_multi_arena_watch.add_argument(
        "--interval",
        type=_positive_int,
        default=60,
        help="Seconds between polls (default: 60)",
    )
    p_multi_arena_watch.add_argument(
        "--max-polls",
        type=_positive_int,
        default=None,
        help="Stop after N polls (default: unlimited until a match/attack)",
    )
    p_multi_arena_watch.add_argument(
        "--once",
        action="store_true",
        help="Run one poll and exit",
    )
    p_multi_arena_watch.add_argument(
        "--capture",
        action="store_true",
        help="Capture and save each account's candidates once before watching (the watch does not re-fetch while polling)",
    )
    _execution_group(p_multi_arena_watch).add_argument(
        "--execute",
        action="store_true",
        help="Send arenaAttack when a watched target moves out-of-band (default: dry-run; requires --yes)",
    )
    _execution_group(p_multi_arena_watch).add_argument(
        "--yes",
        action="store_true",
        help="Required with --execute on every selected account",
    )
    _execution_group(p_multi_arena_watch).add_argument(
        "--dry-run",
        action="store_true",
        help="Watch and report without sending arenaAttack (overrides --execute)",
    )
    _add_multi_common(
        p_multi_arena_watch, parallel_help=_PARALLEL_HELP_ARENA_WATCH
    )
    p_multi_arena_watch.set_defaults(func=cmd_multi)

    p_log = _subparser(
        subparsers,
        "log",
        help="Show execution run logs",
        usage='hw-genie log [-h] <subcommand>',
        description='Show execution run logs stored in the database.\nChoose ls or show. --debug may be placed before or after `ls`/`show`.',
    )
    _add_common_options(p_log, account=False)
    log_sub = p_log.add_subparsers(prog="hw-genie log", metavar="<subcommand>", dest="log_command", required=True)
    p_log_ls = _subparser(
        log_sub,
        "ls",
        help="List recent run logs (newest first)",
        description='List recent multi run logs, newest first.\nRead-only.',
    )
    p_log_ls.add_argument(
        "--limit",
        "-n",
        type=_positive_int,
        default=10,
        help="Max rows to show (default: 10)",
    )
    _output_group(p_log_ls).add_argument("--json", action="store_true", help="Print the run logs as JSON")
    _add_common_options(p_log_ls, account=False)
    p_log_ls.set_defaults(func=cmd_log_ls)
    p_log_show = _subparser(
        log_sub,
        "show",
        help="Show one run log in full",
        description='Show one run log in full (metadata, per-account results, and captured output).\nRead-only.',
    )
    p_log_show.add_argument("run_id", type=int, help="Run log ID from `log ls`")
    _output_group(p_log_show).add_argument("--json", action="store_true", help="Print the run log as JSON")
    _add_common_options(p_log_show, account=False)
    p_log_show.set_defaults(func=cmd_log_show)

    p_completion = _subparser(
        subparsers,
        "completion",
        help="Print shell completion script",
        usage='hw-genie completion [-h] <subcommand>',
        description='Print a bash or zsh completion script generated from the parser tree.\nAccount names for -a/--account and multi accounts are completed from `hw-genie auth --list-names` at completion time. In bash, account names containing spaces are not offered (word splitting); in zsh they are kept as single line-based candidates.',
    )
    _add_common_options(p_completion, account=False)
    completion_sub = p_completion.add_subparsers(prog="hw-genie completion", metavar="<subcommand>", dest="completion_shell", required=True)
    p_completion_bash = _subparser(
        completion_sub,
        "bash",
        help="Print the bash completion script",
        description='Print the bash completion script.\nInstall it as _hwgenie in a bash completion directory.',
    )
    _add_common_options(p_completion_bash, account=False)
    p_completion_bash.set_defaults(func=cmd_completion)
    p_completion_zsh = _subparser(
        completion_sub,
        "zsh",
        help="Print the zsh completion script",
        description='Print the zsh completion script.\nInstall it as _hwgenie in a zsh completion directory (fpath).',
    )
    _add_common_options(p_completion_zsh, account=False)
    p_completion_zsh.set_defaults(func=cmd_completion)
    _group_subcommands(subparsers)
    _order_parser_option_groups(parser)
    return parser


def main(argv: Iterable[str] | None = None) -> None:
    parser = _build_parser()
    effective_argv = list(sys.argv[1:]) if argv is None else list(argv)
    args = parser.parse_args(effective_argv)
    _normalize_parsed_args(args)
    args._cli_argv = _normalize_fates_wish_alias(effective_argv)
    if not getattr(args, "command", None):
        parser.print_help()
        sys.exit(0)

    if getattr(args, "account", None) is not None and args.command in _ACCOUNT_LESS_COMMANDS:
        print(
            f"Error: --account is not supported for '{args.command}'.",
            file=sys.stderr,
        )
        sys.exit(2)
    if (
        args.command == "web-gift"
        and getattr(args, "web_gift_action", None) == "sync"
        and getattr(args, "account", None) is not None
    ):
        print(
            "Error: --account is not supported for 'web-gift sync'.",
            file=sys.stderr,
        )
        sys.exit(2)

    # Automatic replica pull/push reads this flag when a connection is opened,
    # checked out, or committed, so set it before init_db() opens the engine.
    # Existing pooled connections observe the change on commit/checkout, but the
    # standard replica's pull-on-connect only runs when a new connection opens.
    # Handlers that need a terminal sync also wrap their writes in
    # ``_suppress_remote_sync``. A dry run writes nothing, so it keeps automatic
    # sync to read a fresh replica (there is no terminal sync to replace it).
    from hw_genie.core.database import ensure_env_loaded

    ensure_env_loaded()
    if getattr(args, "no_sync", False) and not getattr(args, "dry_run", False):
        # .env は読み込み済みのため、この上書きは後段のロードで上書きされない。
        os.environ["TURSO_SYNC_ON_CONNECT"] = "false"

    from hw_genie.battle.engine import BridgeError
    from hw_genie.commands.arena import ArenaError
    from hw_genie.commands.asgard_raid import AsgardRaidError
    from hw_genie.commands.element_gift import GiftReadError
    from hw_genie.commands.fates_wish import FatesWishReadError
    from hw_genie.commands.hero_skill import SkillReadError
    from hw_genie.commands.seers_game import SeersGameReadError
    from hw_genie.core.battle_log import BattleLogError
    from hw_genie.commands.challenge import ChallengeError
    from hw_genie.core.client import HWAuthError
    from hw_genie.core.database import (
        ReplicaRecoveryError,
        SchemaVersionError,
        append_replica_recovery_guidance,
        init_db,
        replica_recovery_guidance,
    )
    from hw_genie.core.library import LibraryError

    setup_logging(getattr(args, "debug", False), quiet=getattr(args, "quiet", False))
    set_quiet(
        bool(getattr(args, "quiet", False)) and not bool(getattr(args, "debug", False))
    )

    # Mask Turso auth tokens that may appear in logged DB connection URLs.
    from hw_genie.core.database import install_token_masking_filter

    install_token_masking_filter()

    try:
        # ``sync`` is the recovery path for a fail-closed version check, so it
        # initializes without enforcing the stored schema version and then
        # refreshes the replica. Every other command enforces it.
        if args.command == "sync":
            init_db(enforce_version=False)
        elif args.command in {"completion", "library"}:
            # completion is parser-only; library manages its own local cache.
            pass
        else:
            init_db()

        if hasattr(args, "func"):
            args.func(args)
        else:
            print(f"Error: Command {args.command} not implemented yet.", file=sys.stderr)
            sys.exit(2)
    except HWAuthError as e:
        print(f"\n{Emojis.ERROR}Authentication Error: {e}", file=sys.stderr)
        sys.exit(1)
    except (
        HWCliError,
        ChallengeError,
        BattleLogError,
        BridgeError,
        AsgardRaidError,
        ArenaError,
        GiftReadError,
        SkillReadError,
        SeersGameReadError,
        FatesWishReadError,
        LibraryError,
    ) as e:
        print(f"\n{Emojis.ERROR}{e}", file=sys.stderr)
        sys.exit(1)
    except SchemaVersionError as e:
        print(f"\n{Emojis.ERROR}{e}", file=sys.stderr)
        print(
            "  • "
            + (
                e.hint
                or "Upgrade HW-Genie to the latest version, or restore a "
                "database that matches this client."
            ),
            file=sys.stderr,
        )
        sys.exit(1)
    except ReplicaRecoveryError as e:
        print(f"\n{Emojis.ERROR}{e}", file=sys.stderr)
        guidance = replica_recovery_guidance(e)
        if guidance is not None and append_replica_recovery_guidance(
            str(e), e
        ) != str(e):
            print(f"  • {guidance}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nInterrupted (Ctrl+C).", file=sys.stderr)
        sys.exit(130)
    except Exception as e:
        guidance = replica_recovery_guidance(e)
        if guidance is not None:
            print(f"\n{Emojis.ERROR}{e}", file=sys.stderr)
            if append_replica_recovery_guidance(str(e), e) != str(e):
                print(f"  • {guidance}", file=sys.stderr)
        else:
            print(f"\n{Emojis.ERROR}Unexpected Error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()


def setup_logging(debug: bool = False, quiet: bool = False) -> None:
    """Configure root logging.

    Defaults to INFO so the runner's progress and summary table are shown
    (concurrency depends on the mode; ``asgard-raid`` is sequential by
    default). ``quiet`` selects WARNING (debug takes precedence over quiet).
    ``install_token_masking_filter`` (called later in ``main``) only
    calls ``basicConfig`` when no handler exists yet, so this INFO setup wins.

    ``HWGENIE_LOG_FORMAT=json`` selects one-JSON-object-per-line output
    (with per-account correlation in multi runs); any other value keeps
    the plain-text format.
    """
    level = logging.DEBUG if debug else logging.WARNING if quiet else logging.INFO
    if os.environ.get("HWGENIE_LOG_FORMAT", "").strip().lower() == "json":
        handler = logging.StreamHandler()
        handler.setFormatter(JsonLogFormatter())
        root = logging.getLogger()
        # 既存ハンドラに付いているフィルタ（トークンマスク等）を重複なく引き継ぐ。
        seen_filter_ids: set[int] = set()
        for old_handler in root.handlers:
            for log_filter in old_handler.filters:
                if id(log_filter) not in seen_filter_ids:
                    handler.addFilter(log_filter)
                    seen_filter_ids.add(id(log_filter))
        root.handlers = [handler]
        root.setLevel(level)
        return
    # basicConfig only acts when no handler exists yet; force the level so the
    # runner's progress/summary is shown (concurrency depends on the mode) even
    # if a handler (e.g. the token-masking filter) was already attached.
    logging.basicConfig(level=level, format="%(levelname)s: %(message)s")
    logging.getLogger().setLevel(level)
