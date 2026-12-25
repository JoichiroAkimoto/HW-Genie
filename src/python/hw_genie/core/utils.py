import json
import logging
import os
import shutil
import sys
import unicodedata

from contextvars import ContextVar, Token
from datetime import datetime, timezone

from typing import TYPE_CHECKING, Any, TextIO, overload
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

if TYPE_CHECKING:
    from hw_genie.core.client import PlayerStatus

# 構造化ログのアカウント相関ID。multi 実行時はワーカーごとに設定され、
# JsonLogFormatter が全ログ行へ ``account`` として埋め込む。
log_account_var: ContextVar[str | None] = ContextVar(
    "hw_genie_log_account", default=None
)


def set_log_account(account: str | None) -> Token[str | None]:
    """Set the account correlation id for subsequent log records."""
    return log_account_var.set(account)


def get_log_account() -> str | None:
    """Return the current log correlation id, if any."""
    return log_account_var.get()


def reset_log_account(token: Token[str | None]) -> None:
    """Restore the previous log correlation id."""
    log_account_var.reset(token)


def find_pkg_root(start: str) -> str:
    """``start`` からプロジェクトルート（``data/`` や ``.env`` の基点）を解決する。

    1) ``.git``（ディレクトリまたは worktree の gitdir ポインタファイル）が
    ある階層を優先する。
    2) ``.git`` が無い環境（コンテナ等）は ``hw_genie`` パッケージを直接
    含む階層（例: ``/app``）をルートとする。
    """
    current = os.path.dirname(os.path.abspath(start))
    while True:
        if os.path.exists(os.path.join(current, ".git")):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            # start = .../hw_genie/core/<module>.py -> 3階層上がパッケージの親。
            return os.path.dirname(
                os.path.dirname(os.path.dirname(os.path.abspath(start)))
            )
        current = parent


PKG_ROOT = find_pkg_root(__file__)


@overload
def safe_int(value: Any) -> int: ...


@overload
def safe_int(value: Any, default: int) -> int: ...


@overload
def safe_int(value: Any, default: None) -> int | None: ...


@overload
def safe_int(value: Any, default: int | None) -> int | None: ...


def safe_int(value: Any, default: int | None = 0) -> int | None:
    """int 安全変換（失敗時は default）。bool は数値化しない。"""
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        pass
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return default


def merge_reward_entries(accum: dict[str, int], reward: Any) -> None:
    """``{"consumable": {"20": 7500}, ...}`` 形式の報酬 1 件を ``accum`` に加算する。

    累積スナップショット（各応答がそれまでの合計を返す形式）はそのまま渡すと
    二重計上になるため、呼び出し側で 1 件分だけを渡すこと。
    """
    if not isinstance(reward, dict):
        return
    for category, items in reward.items():
        if not isinstance(items, dict):
            continue
        for item_id, amount in items.items():
            key = f"{category}:{item_id}"
            accum[key] = accum.get(key, 0) + safe_int(amount)


class JsonLogFormatter(logging.Formatter):
    """Format each log record as one JSON object per line."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        account = get_log_account()
        if account is not None:
            payload["account"] = account
        if record.exc_info and record.exc_info[0] is not None:
            payload["exception"] = self.formatException(record.exc_info)
        if record.stack_info:
            payload["stack"] = self.formatStack(record.stack_info)
        text = json.dumps(payload, ensure_ascii=False)
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:
            text = json.dumps(payload)
        return text

# ANSI SGR 基本色（旧端末でも安全な 8 色のみ使用）
_FG_CODES = {
    "red": 31,
    "green": 32,
    "yellow": 33,
    "cyan": 36,
}


def supports_color(stream: TextIO | None = None) -> bool:
    """Whether ANSI color codes should be emitted for ``stream`` (default stdout).

    Disabled when the stream is not a TTY (e.g. piped output), when
    ``NO_COLOR`` is set (industry convention), or when ``TERM=dumb``.
    ``FORCE_COLOR`` overrides the TTY check (opt-in for piped output) but
    loses to ``NO_COLOR``; ``"0"`` (like chalk) or an empty value keeps the
    TTY check.
    """
    if stream is None:
        stream = sys.stdout
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR") not in (None, "", "0"):
        return True
    if os.environ.get("TERM") == "dumb":
        return False
    try:
        return bool(stream.isatty())
    except Exception:
        return False


def style(text: str, *, bold: bool = False, dim: bool = False, fg: str | None = None) -> str:
    """Wrap ``text`` in ANSI SGR codes, composing all flags into one sequence.

    Returns ``text`` unchanged when color is disabled, so callers can apply
    styling unconditionally. Style the PADDED plain string (as the renderers
    do) so the width helpers never see escape codes.
    """
    if not supports_color():
        return text
    codes = []
    if bold:
        codes.append("1")
    if dim:
        codes.append("2")
    if fg:
        codes.append(str(_FG_CODES[fg]))
    if not codes:
        return text
    return f"\033[{';'.join(codes)}m{text}\033[0m"


def rank_color(rank: int | None) -> str | None:
    """Color for an arena/GA rank: 1 → gold(yellow), 2-14 → green, else None."""
    if isinstance(rank, int) and rank > 0:
        if rank == 1:
            return "yellow"
        if rank <= 14:
            return "green"
    return None


def max_energy_for_level(level: int) -> int:
    """Auto-regen energy cap (``level + 60``) — the single source of truth.

    ``PlayerStatus.max_energy`` (client.py) and ``energy_over_cap`` both
    derive from this helper so the formula never drifts between modules.
    """
    return int(level) + 60


def energy_over_cap(level: int | str | None, energy: int | str | None) -> bool:
    """True when ``energy`` exceeds the auto-regen cap (``max_energy_for_level``).

    Auto-recovery stops once energy is above the cap, so this is a "stuck"
    state worth highlighting red. Unknown/non-numeric level or energy → False.
    """
    if level is None or energy is None:
        return False
    try:
        level_int = int(level)
        energy_int = int(energy)
    except (TypeError, ValueError):
        return False
    return energy_int > max_energy_for_level(level_int)


def format_number_with_suffix(num: int) -> str:
    """数値を K, M, B, T などの接尾辞付きでフォーマットする"""
    if num < 1000:
        return str(num)
    
    suffixes = ["", "K", "M", "B", "T"]
    magnitude = 0
    num_float = float(num)
    
    while abs(num_float) >= 1000 and magnitude < len(suffixes) - 1:
        magnitude += 1
        num_float /= 1000.0
        
    return f"{num_float:.1f}{suffixes[magnitude]}"


def display_timezone_name() -> str:
    """Return the configured display timezone label for column headers.

    Honors the ``HWGENIE_TZ`` env var (IANA name such as ``Asia/Tokyo``) and
    returns that name verbatim. When unset or invalid, returns ``"UTC"``. This
    is the single source of truth for the tz label shown by ``auth --list``.
    """
    tz_env = os.environ.get("HWGENIE_TZ")
    if not tz_env:
        return "UTC"
    try:
        ZoneInfo(tz_env)  # validate
    except (ZoneInfoNotFoundError, ValueError):
        return "UTC"
    return tz_env


def format_timestamp_for_display(iso: str) -> str:
    """Convert a stored UTC ISO timestamp to the configured display timezone.

    Stored timestamps are UTC (``datetime.now(timezone.utc).isoformat()``).
    Returns a compact ``YYYY-MM-DD HH:MM:SS`` string in the timezone named by
    ``HWGENIE_TZ`` (default UTC), with no timezone suffix (the caller is
    expected to label the column once). Invalid/missing values pass through.
    """
    if not iso or iso == "Never":
        return iso
    try:
        # Tolerate both "2026-07-20T04:55:42" and "...+00:00" forms.
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return iso
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    tz_env = os.environ.get("HWGENIE_TZ")
    if tz_env:
        try:
            dt = dt.astimezone(ZoneInfo(tz_env))
        except (ZoneInfoNotFoundError, ValueError):
            dt = dt.astimezone(timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _char_width(ch: str, *, ambiguous_wide: bool = True) -> int:
    """Terminal display width of a single character.

    - Wide/full-width East Asian (W/F: Japanese, most emoji) -> 2 columns.
    - Combining marks (Mn/Me) and format chars (Cf: ZWJ U+200D, LRM, BOM) -> 0.
    - Ambiguous (A) characters (``±``, ``→``, Cyrillic-adjacent symbols) -> 2
      when ``ambiguous_wide`` is True, 1 when False.

    ``ambiguous_wide=True`` (the default) is the CJK-terminal policy: A chars
    render full-width in the user-facing ``HWGENIE_TZ=Asia/Tokyo`` context and
    ``wcwidth`` counts them as 1, so on Western terminals long runs of A chars
    wrap one column early; this is a deliberate, documented trade-off.
    Player-name tables whose data is mostly narrow (Cyrillic, Greek, etc.) can
    pass ``ambiguous_wide=False`` so columns stay aligned on the common narrow
    rendering; a terminal explicitly configured with ambiguous-width=double
    will then misalign in the opposite direction (one column short per A char).
    """
    if unicodedata.category(ch) in ("Mn", "Me", "Cf"):
        return 0
    east_asian = unicodedata.east_asian_width(ch)
    if east_asian in ("W", "F"):
        return 2
    if east_asian == "A":
        return 2 if ambiguous_wide else 1
    return 1


def display_width(text: str, *, ambiguous_wide: bool = True) -> int:
    """Terminal display width of ``text`` (double-width chars count as 2).

    ``ambiguous_wide`` follows ``_char_width``: True (default) is the CJK
    terminal policy where East Asian Ambiguous chars count as 2; pass False for
    tables of mostly narrow text (player names) that should count A chars as 1.
    """
    return sum(_char_width(ch, ambiguous_wide=ambiguous_wide) for ch in text)


def pad(text: str, width: int, *, ambiguous_wide: bool = True) -> str:
    """Left-justify ``text`` to ``width`` display columns (width-aware).

    ``ambiguous_wide`` is forwarded to ``display_width``; pass False to keep
    player-name columns aligned on terminals that render ambiguous-width chars
    (Cyrillic, Greek, ...) as single width.
    """
    current = display_width(text, ambiguous_wide=ambiguous_wide)
    return text + " " * max(0, width - current)


def wrap_display(text: str, width: int) -> list[str]:
    """Wrap ``text`` to ``width`` display columns, preserving existing newlines.

    CR/LF/tab are normalized away (CRLF -> LF, tabs are word separators);
    tokens longer than the column are hard-broken so nothing is ever lost.
    Trailing blank lines (from a trailing newline) are dropped. Always
    returns at least one line.
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if width < 1:
        lines = text.split("\n")
        _drop_trailing_empty_lines(lines)
        return lines
    out: list[str] = []
    for para in text.split("\n"):
        line = ""
        for word in para.split():
            if not line or display_width(line) + 1 + display_width(word) <= width:
                line = (line + " " + word) if line else word
            else:
                out.append(line)
                line = word
            while display_width(line) > width:
                chunk, line = _cut(line, width)
                out.append(chunk)
        out.append(line)
    _drop_trailing_empty_lines(out)
    return out


def _drop_trailing_empty_lines(lines: list[str]) -> None:
    """Remove trailing empty entries, always keeping at least one line."""
    while len(lines) > 1 and lines[-1] == "":
        lines.pop()


def truncate_display(text: str, width: int, *, ellipsis: str = "…") -> str:
    """Truncate ``text`` to at most ``width`` display columns.

    All whitespace is collapsed to single spaces so callers can put the
    result in a single-line table cell. When shortened, appends ``ellipsis``
    after the longest prefix that leaves room for it; if ``ellipsis`` itself
    is wider than ``width``, returns only a prefix of ``ellipsis`` that fits
    in ``width`` columns (possibly empty). The result never exceeds ``width``
    display columns.
    """
    if width <= 0:
        return ""
    single = " ".join(text.split())
    if display_width(single) <= width:
        return single
    ellipsis_width = display_width(ellipsis)
    if ellipsis_width > width:
        return _prefix_within_width(ellipsis, width)
    return _prefix_within_width(single, width - ellipsis_width) + ellipsis


def _prefix_within_width(text: str, width: int) -> str:
    """Longest prefix of ``text`` that fits in ``width`` display columns."""
    acc = 0
    for index, ch in enumerate(text):
        char_width = _char_width(ch)
        if acc + char_width > width:
            return text[:index]
        acc += char_width
    return text


def _cut(text: str, width: int) -> tuple[str, str]:
    """Split ``text`` at ``width`` display columns; always advances by 1 char."""
    if not text:
        return "", ""
    acc = 0
    for i, ch in enumerate(text):
        if acc + _char_width(ch) > width:
            if i > 0:
                return text[:i], text[i:]
            # A single char is wider than the column: take it anyway to
            # guarantee progress (no infinite loop).
            return text[0], text[1:]
        acc += _char_width(ch)
    return text, ""


def terminal_columns(fallback: int = 100) -> int:
    """Number of terminal columns, honoring ``COLUMNS`` then the OS.

    Returns ``fallback`` when the size cannot be determined or is not a
    usable positive value.
    """
    env = os.environ.get("COLUMNS")
    if env:
        try:
            cols = int(env)
            if cols > 0:
                return cols
        except ValueError:
            pass
    try:
        cols = shutil.get_terminal_size((fallback, 24)).columns
    except Exception:
        return fallback
    return cols if cols > 0 else fallback

def print_player_status(status: "PlayerStatus") -> None:
    """
    プレイヤー情報を標準出力に表示する。
    Args:
        status (PlayerStatus): PlayerStatus インスタンス
    """
    gold_str = format_number_with_suffix(status.gold)
    gems_str = format_number_with_suffix(status.gems)

    print("\n📊 --- Account Status ---")
    print(f"  👤 Name: {status.name} (Lv.{status.level})")
    print(f"  🏆 Arena Rank: {status.arena_rank}")
    print(f"  👑 Grand Rank: {status.grand_rank}")
    print(f"  ⚡️ Energy: {status.energy_text}")
    print(f"  💰 Gold: {gold_str}")
    print(f"  💎 Emeralds: {gems_str}")
