import copy
import logging
import time
import random
from dataclasses import dataclass, asdict
from enum import Enum
from collections.abc import Mapping
from typing import Any, ClassVar

import requests
from requests.exceptions import Timeout, ConnectionError, HTTPError
from hw_genie.core.session_manager import SessionManager
from hw_genie.core.signing import (
    ensure_json_content_type,
    get_header,
    is_invalid_signature_response,
    serialize_body,
    set_header,
    sign_headers,
)
from hw_genie.core.utils import max_energy_for_level, safe_int

#: ``battleGetByType`` が 1 回に受け付ける ``limit`` の上限。サーバーは 21 以上を
#: ``ArgumentError`` で拒否するため、送信前にクライアント側でも検証する。
BATTLE_GET_MAX_LIMIT = 20


# 既存の ``hw_genie.core.client._safe_int`` import 経路向けの別名（実体は共有実装）。
_safe_int = safe_int


def _refillable_energy(user_data: Mapping[str, Any]) -> int:
    """Extract energy (refillable id=1 amount) from a userGetInfo response."""
    refillable = user_data.get("refillable")
    if not isinstance(refillable, list):
        return 0
    for item in refillable:
        if not isinstance(item, dict):
            continue
        item_id = item.get("id")
        if (
            isinstance(item_id, int)
            and not isinstance(item_id, bool)
            and item_id == 1
        ):
            return safe_int(item.get("amount"))
    return 0


def resolve_account(account_alias: str | None = None) -> str:
    """Resolve the effective account alias for a command.

    An explicit alias is used as-is when it exactly matches a registered
    alias. When the casing or surrounding whitespace differs, the canonical
    (registered) alias is returned so downstream ``update_config_merged``
    calls do not fail with ``Account not found`` (see run_logs failed cases
    for ``carol`` / ``Carol␣``). When ``None`` (no ``--account`` given), the
    single registered account is selected automatically; multiple registered
    accounts raise ``AccountAmbiguityError`` asking for an explicit
    ``--account`` and no registered accounts raise ``AccountNotFoundError``.

    An explicit empty or whitespace-only alias (e.g. ``""`` / ``"   "``)
    never falls back to the single-account auto-selection: it always raises
    ``AccountNotFoundError``.

    The ``default`` pseudo-alias is gone: every account is stored under its real
    player name (or an explicitly chosen alias), so nothing falls back to a
    literal ``"default"`` row.
    """
    if account_alias is not None:
        stripped = account_alias.strip()
        # 空白のみの明示指定は None 指定（単一アカウント自動選択）へ
        # フォールバックさせず常にエラーにする。
        if not stripped:
            raise AccountNotFoundError(
                f"Account alias is blank after trimming ({account_alias!r}). "
                "Pass a non-blank --account."
            )
        accounts = SessionManager.list_accounts()
        if stripped in accounts:
            return stripped
        # case-insensitive / whitespace-insensitive fallback to canonical alias.
        # Multiple aliases differing only by case/whitespace are ambiguous.
        matches = [
            a for a in accounts if a.strip().lower() == stripped.lower()
        ]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise AccountAmbiguityError(matches)
        return stripped
    accounts = SessionManager.list_accounts()
    if len(accounts) == 1:
        return accounts[0]
    if len(accounts) > 1:
        raise AccountAmbiguityError(accounts)
    raise AccountNotFoundError(
        "No accounts found in database. Register one with `auth --curl` first."
    )


class HWCliError(Exception):
    """Base for CLI-facing errors that main() converts to exit code 1."""


class AccountResolutionError(HWCliError):
    """Raised when the effective account cannot be resolved for a command,
    or when no session is stored for it."""


class AccountNotFoundError(AccountResolutionError):
    """Raised when no account exists (or the named account is not registered)."""


class AccountAmbiguityError(AccountResolutionError):
    """Raised when accounts are ambiguous (omitted ``--account`` with multiple
    accounts, or an explicit alias matching multiple case/whitespace variants)."""

    def __init__(self, accounts: list[str]):
        self.accounts = accounts
        super().__init__(
            f"Multiple accounts registered ({', '.join(accounts)}). "
            "Specify one with --account <name>."
        )


class SessionNotFoundError(AccountResolutionError):
    """Raised when no stored session headers exist for the resolved account."""


def _session_not_found_prefix(account: str) -> str:
    """Return the shared ``Session not found for account`` message prefix."""
    return f"Session not found for account '{account}'. "


def session_not_found_message(account: str) -> str:
    """Return the shared missing-session message for ``account``.

    Used by multi preflight/runner paths, Web Gift claim, and ``auth --fresh``
    (``core/auth.py`` refresh paths), where the stored session is missing or
    lacks ``x-auth-*`` headers and recovery is via auth-server/curl.
    """
    return f"{_session_not_found_prefix(account)}Re-sync via auth-server/curl, then retry."


def strip_session_not_found_prefix(message: str, account: str) -> str:
    """Return ``message`` without leading account-specific prefixes.

    Strips the missing-session prefix emitted by
    :func:`session_not_found_message` and a leading
    ``Account '<account>' `` prefix (for example an unregistered-account
    error). Multi summaries and warnings that already display the account
    separately call this so the account name is shown once.
    """
    prefixes = (
        _session_not_found_prefix(account),
        f"Account '{account}' ",
    )
    changed = True
    while changed:
        changed = False
        for prefix in prefixes:
            if message.startswith(prefix):
                message = message[len(prefix):]
                changed = True
    return message


def session_not_found_curl_message(account: str) -> str:
    """Return the missing-session message for CLI ``--curl`` recovery paths."""
    return f"{_session_not_found_prefix(account)}Please provide a valid curl with --curl."


def resolve_registered_account(account_alias: str | None = None) -> str:
    """Resolve an account alias to a canonical alias registered in the DB.

    ``None`` auto-selects the single registered account (multiple accounts
    raise ``AccountAmbiguityError``). Explicit aliases are matched exactly
    first, then case/whitespace-insensitively; duplicate case variants are
    ambiguous. Raises ``AccountNotFoundError`` when the alias is not registered.
    """
    # resolve_account already canonicalizes case/whitespace variants and raises
    # AccountAmbiguityError for duplicate variants. Re-read the aliases here so
    # a concurrent registration between the two reads is still accepted,
    # including a concurrently registered case/whitespace variant.
    resolved = resolve_account(account_alias)
    aliases = [
        alias for alias in SessionManager.list_accounts() if isinstance(alias, str)
    ]
    if resolved in aliases:
        return resolved
    wanted = resolved.strip().lower()
    matches = [
        alias
        for alias in aliases
        if alias.strip().lower() == wanted
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise AccountAmbiguityError(matches)
    raise AccountNotFoundError(
        f"Account '{resolved}' is not registered in the database. "
        "Use `auth --list` to see registered accounts."
    )


class CurlExtractionError(HWCliError):
    """Raised when auth headers cannot be extracted or parsed from user input."""


class SessionUpdateError(HWCliError):
    """Raised when a session update attempt (--curl/--update) fails."""


def load_session_headers(
    account_alias: str | None = None, *, fresh: bool = False
) -> dict[str, str] | None:
    """SessionManager を使用して DB からヘッダー情報を読み込む

    ``fresh=True`` asks the embedded Turso replica to re-sync first (the sync is
    rate-limited to at most once per ~30s), so a long-running process follows
    the game's ``x-auth-token`` rotation instead of reading the process-start
    snapshot.
    """
    if fresh:
        try:
            from hw_genie.core.database import sync_replica

            sync_replica()
        except Exception:  # pragma: no cover - best-effort
            pass
    account = resolve_account(account_alias)
    data = SessionManager.load(account)
    return data.get("headers") if data else None


class ResponseStatus(str, Enum):
    SUCCESS = "success"
    ERROR = "error"
    UNEXPECTED = "unexpected"
    LIMIT_REACHED = "limit_reached"
    STAMINA_ERROR = "stamina_error"
    AUTH_ERROR = "auth_error"
    SKIPPED = "skipped"


@dataclass
class PlayerStatus:
    UNKNOWN_NAME: ClassVar[str] = "Unknown"

    id: str = "Unknown"
    name: str = "Unknown"
    level: int = 0
    gold: int = 0
    gems: int = 0
    energy: int = 0
    arena_rank: int = 0
    grand_rank: int = 0
    timezone: int = 0
    next_day_ts: int = 0

    @property
    def is_valid(self) -> bool:
        """ステータス情報が正常に取得できているか判定。

        名前がデフォルト値（``Unknown``）でなく、かつレベルが 1 以上の場合にのみ
        ``True`` を返す。どちらか一方でも不正値の場合は ``False``。
        """
        return self.name != self.UNKNOWN_NAME and self.level > 0

    @property
    def max_energy(self) -> int:
        """レベルから上限を自動計算"""
        return max_energy_for_level(self.level)

    @property
    def energy_text(self) -> str:
        """表示用のエナジー文字列を生成"""
        return f"{self.energy} / {self.max_energy}"

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "PlayerStatus":
        """辞書データからインスタンスを生成"""
        # 既存データのキーに合わせてマッピング
        gems_raw = data.get("gems")
        if gems_raw is None:
            gems_raw = data.get("starMoney")
        raw_id = data.get("id")
        if isinstance(raw_id, str):
            normalized_id = raw_id.strip()
        elif isinstance(raw_id, int) and not isinstance(raw_id, bool):
            normalized_id = str(raw_id)
        else:
            normalized_id = ""
        raw_name = data.get("name")
        normalized_name = raw_name.strip() if isinstance(raw_name, str) else ""
        return cls(
            id=normalized_id or "Unknown",
            name=normalized_name or cls.UNKNOWN_NAME,
            level=safe_int(data.get("level")),
            gold=safe_int(data.get("gold")),
            gems=safe_int(gems_raw),  # core.auth では gems ではなく starMoney
            energy=safe_int(data.get("energy")),
            arena_rank=safe_int(data.get("arena_rank", data.get("arenaPlace"))),
            grand_rank=safe_int(data.get("grand_rank", data.get("grandPlace"))),
            timezone=safe_int(data.get("timezone", data.get("timeZone"))),
            next_day_ts=safe_int(data.get("next_day_ts", data.get("nextDayTs"))),
        )

    def to_dict(self) -> dict[str, Any]:
        """JSON保存用に辞書形式へ変換"""
        return asdict(self)


class ApiAction(str, Enum):
    ARENA_GET_ALL = "arenaGetAll"
    ARENA_FIND_ENEMIES = "arenaFindEnemies"
    ARENA_CHECK_TARGET_RANGE = "arenaCheckTargetRange"
    ARENA_ATTACK = "arenaAttack"
    GRAND_FIND_ENEMIES = "grandFindEnemies"
    GRAND_CHECK_TARGET_RANGE = "grandCheckTargetRange"
    GRAND_ATTACK = "grandAttack"
    TOP_GET = "topGet"
    TEAM_GET_ALL = "teamGetAll"
    TEAM_GET_FAVOR = "teamGetFavor"
    TEAM_GET_BANNERS = "team_getBanners"
    MISSION_GET_ALL = "missionGetAll"
    MISSION_RAID = "missionRaid"
    QUEST_GET_ALL = "questGetAll"
    QUEST_FARM = "questFarm"
    GACHA_OPEN = "gacha_open"
    HERO_GET_ALL = "heroGetAll"
    HERO_ARTIFACT_LEVEL_UP = "heroArtifactLevelUp"
    TITAN_ARTIFACT_LEVEL_UP = "titanArtifactLevelUp"
    HERO_SKIN_UPGRADE = "heroSkinUpgrade"
    HERO_UPGRADE_SKILL = "heroUpgradeSkill"
    HERO_TITAN_GIFT_LEVEL_UP = "heroTitanGiftLevelUp"
    HERO_TITAN_GIFT_DROP = "heroTitanGiftDrop"
    HERO_ENCHANT_RUNE = "heroEnchantRune"
    CONSUMABLE_USE_STAMINA = "consumableUseStamina"
    INVENTORY_GET = "inventoryGet"
    INVENTORY_EXCHANGE_STONES = "inventoryExchangeStones"
    SHOP_GET_ALL = "shopGetAll"
    SHOP_GET = "shopGet"
    SHOP_BUY = "shopBuy"
    SHOP_REFRESH = "shopRefresh"
    USER_GET_INFO = "userGetInfo"
    CLAN_GET_INFO = "clanGetInfo"
    CLAN_INVITES_SEARCH = "clanInvites_search"
    CLAN_RAID_GET_INFO = "clanRaid_getInfo"
    CLAN_RAID_SHOP_BUY = "clanRaid_shopBuy"
    CLAN_RAID_START_BOSS_BATTLE = "clanRaid_startBossBattle"
    CLAN_RAID_END_BOSS_BATTLE = "clanRaid_endBossBattle"
    CLAN_RAID_FARM_RATING_REWARD = "clanRaid_farmRatingReward"
    CLAN_RAID_FARM_BOSS_REWARD = "clanRaid_farmBossReward"
    CLAN_RAID_FARM_BOSS_DAMAGE_REWARD = "clanRaid_farmBossDamageReward"
    CLAN_RAID_LOG_BOSS = "clanRaid_logBoss"
    CHAT_GET_ALL = "chatGetAll"
    CHAT_GET_TALKS = "chatGetTalks"
    CHAT_SEND_CHALLENGE = "chatSendChallenge"
    CHAT_ACCEPT_CHALLENGE = "chatAcceptChallenge"
    USER_GET_INFO_BY_IDS = "userGetInfoByIds"
    # TODO: chatServerSubscribe は現在未使用（将来的なリアルタイム購読用に予約）。不要になれば削除を検討。
    CHAT_SERVER_SUBSCRIBE = "chatServerSubscribe"
    BATTLE_GET_BY_TYPE = "battleGetByType"
    TITAN_ARENA_GET_STATUS = "titanArenaGetStatus"
    TITAN_ARENA_START_BATTLE = "titanArenaStartBattle"
    TITAN_ARENA_END_BATTLE = "titanArenaEndBattle"
    TITAN_ARENA_START_RAID = "titanArenaStartRaid"
    TITAN_ARENA_END_RAID = "titanArenaEndRaid"
    TITAN_ARENA_COMPLETE_TIER = "titanArenaCompleteTier"
    TITAN_ARENA_FARM_DAILY_REWARD = "titanArenaFarmDailyReward"
    EVENT_PICKER_GET_STATE = "eventPicker_getState"
    EVENT_PICKER_START_GAME = "eventPicker_startGame"
    EVENT_PICKER_PLAY_ROUND = "eventPicker_playRound"
    EVENT_PICKER_FINISH_GAME = "eventPicker_finishGame"
    POWER_TOURNAMENT_GET_STATE = "powerTournament_getState"
    POWER_TOURNAMENT_GET_GROUP_INFO = "powerTournament_getGroupInfo"
    POWER_TOURNAMENT_DAILY_FARM = "powerTournament_dailyFarm"
    WHEEL_OF_FORTUNE_GET_STATE = "wheelOfFortune_getState"
    WHEEL_OF_FORTUNE_GET_SUPER_PRIZES = "wheelOfFortune_getSuperPrizes"
    WHEEL_OF_FORTUNE_SPIN = "wheelOfFortune_spin"
    WHEEL_OF_FORTUNE_START_SUPER_GAME = "wheelOfFortune_startSuperGame"
    WHEEL_OF_FORTUNE_CHOOSE_SUPER_GAME = "wheelOfFortune_chooseSuperGame"
    INVASION_GET_INFO = "invasion_getInfo"
    INVASION_SET_ACTIVE_CHAPTER = "invasion_setActiveChapter"
    INVASION_ROLL_EMBLEMS = "invasion_rollEmblems"
    INVASION_SELECT_EMBLEM = "invasion_selectEmblem"
    INVASION_BOSS_START = "invasion_bossStart"
    INVASION_BOSS_END = "invasion_bossEnd"
    INVASION_RESET_CHAPTER = "invasion_resetChapter"


class ErrorName(str, Enum):
    NOT_ENOUGH_STAMINA = "notEnoughStamina"
    LIMIT_REACHED = "limitReached"
    NOT_ENOUGH = "NotEnough"
    TOO_MANY = "TooMany"
    REFILLABLE = "Refillable"
    #: 「対象が受理できない」系の実測エラー名（`docs/api/ARENA_API.md` /
    #: `docs/api/GUILD_API.md` で観測済み。ここにある名前だけが既知の業務エラー）。
    NOT_AVAILABLE = "NotAvailable"


#: 認証系エラー名。`HWClient.call` が単一コール／グローバルエラーで HWAuthError に
#: 変換する名前と、batch 内 per-call エラーを呼び出し側で判定する名前を同一定義にする
#: （定義が分散すると「認証切れが認証経路に乗らない」事故が生まれる）。
AUTH_ERROR_NAMES = frozenset({"auth", "InvalidSession"})

#: 資源枯渇エラー名（残高が同じなら次の対象も同じ理由で失敗する）。
#: `quests` のフォールバック候補判定と `element_gift` のコイン枯れ打ち切りが
#: 同じ正を見るための共有定数。
RESOURCE_EXHAUSTED_ERROR_NAMES = frozenset({ErrorName.NOT_ENOUGH.value})

#: 対象（ヒーロー）単位の業務エラー名。この名前に一致した失敗だけが
#: 「その対象だけ失敗、他は試行できる」を意味する。
#: **docs/api か既存コードで実在が確認できる名前だけ**を持つ（推測で増やさない）。
#: 未知の名前・transport 由来の名前（`network_or_parse_error` 等）・読めない形は
#: 呼び出し側で「回復不能（全対象に共通の事故）」として打ち切る側の判定になる。
HERO_SPECIFIC_ERROR_NAMES = frozenset({ErrorName.NOT_AVAILABLE.value})


@dataclass
class ExchangeInfo:
    stones: int


@dataclass
class HWResponse:
    status: ResponseStatus
    detail: Any = None
    error_name: str | None = None
    request_id: int | None = None
    exchange_info: ExchangeInfo | None = None

    @property
    def is_success(self) -> bool:
        return self.status == ResponseStatus.SUCCESS


def response_error_name(res: Any, default: str = "unknown") -> str:
    """HWResponse の ``error_name`` を取り出す（無ければ ``default``）。"""
    name = getattr(res, "error_name", None)
    if name is None or name == "":
        return default
    value = getattr(name, "value", name)
    return str(value)


def raise_if_unexpected(
    res: Any,
    action: str,
    exc_type: type[Exception],
    *,
    default_error_name: str = "unknown",
) -> None:
    """``ResponseStatus.UNEXPECTED`` の応答を ``exc_type`` で失敗させる。"""
    if getattr(res, "status", None) == ResponseStatus.UNEXPECTED:
        error_name = response_error_name(res, default_error_name)
        raise exc_type(f"{action} failed ({error_name})")


class Emojis:
    SUCCESS = "✅ "
    VICTORY = "🏆 "
    ERROR = "❌ "
    WARNING = "⚠️  "
    INFO = "ℹ️  "
    START = "🚀 "
    FINISH = "🏁 "
    STEP = "🔹 "
    RECOVERY = "⚡️ "
    SOUL_STONE = "💎 "
    HERO_RAID = "⚔️ "
    ITEM_RAID = "📦 "
    SHOPPING = "🛍️ "
    QUEST = "📜 "


class Messages:
    AUTH_ERROR = "Session expired or invalid signature. Please update your curl or run auth-server."


class HWAuthError(Exception):
    """認証エラー（セッション切れなど）を示す例外"""

    pass


class _InvalidPayloadError(Exception):
    """``HWClient.call`` 送信前の payload 直列化失敗を表す内部例外。"""


class HWClient:
    """Hero Wars API の共通クライアント"""

    API_URL = "https://heroes-wb.nextersglobal.com/api/"
    DEFAULT_TIMEOUT = 15
    DEFAULT_SLEEP = 0.3
    MAX_RETRIES = 3
    RETRY_BACKOFF = 1.0  # Initial backoff in seconds

    def __init__(self, headers: dict[str, str], session: requests.Session | None = None):
        self.session = session or requests.Session()
        self.headers = dict(headers)
        # 保存済みヘッダーのキーは ``X-Request-Id`` のように大小が混ざり得るため、
        # 大小文字を無視して読み、数値でない値（空文字・"abc" 等）は既定値で補う。
        self.request_id = safe_int(get_header(headers, "x-request-id"), 100)

    def update_headers(self, headers: dict[str, str]) -> None:
        """Replace the stored session headers (e.g. after the userscript re-syncs).

        The game rotates ``x-auth-token`` frequently; long runs must pick up the
        freshest token from the DB before each API call instead of holding the
        one loaded at process start.
        """
        self.headers = dict(headers)
        # Never move the request id backwards: a stale DB snapshot can carry an
        # older ``x-request-id`` than the one this process already sent.
        parsed = safe_int(get_header(headers, "x-request-id"), self.request_id)
        self.request_id = max(self.request_id, parsed)

    def get_headers(self) -> dict[str, str]:
        """現在の request-id を反映したヘッダーを取得

        保存済みヘッダーに ``X-Request-Id`` のような大小文字違いのキーが
        残っていてもよいよう、署名対象＝送信値になる単一キーに正規化する。
        """
        self.request_id += 1
        headers = self.headers.copy()
        set_header(headers, "x-request-id", str(self.request_id))
        return headers

    @staticmethod
    def _update_action_tss(payload: dict[str, Any]) -> None:
        """payload 内の全 call context と stashClient 内部 data の ``actionTs`` を現在時刻に更新する。"""
        now = int(time.time())
        if "calls" in payload:
            for call_item in payload["calls"]:
                if "context" in call_item:
                    call_item["context"]["actionTs"] = now
                # stashClient などの内部データに含まれる actionTs も更新を試みる
                if "args" in call_item and isinstance(call_item["args"], dict) and "data" in call_item["args"]:
                    for data_item in call_item["args"]["data"]:
                        if isinstance(data_item, dict) and "params" in data_item and "actionTs" in data_item["params"]:
                            data_item["params"]["actionTs"] = now

    def _send_once(self, payload: dict[str, Any], headers: dict[str, str]) -> requests.Response:
        """payload を直列化・署名して 1 回だけ送信し、成功ステータスのレスポンスを返す。

        署名は送信するバイト列に対して毎回計算する（キャプチャした署名の再利用や
        ``json=`` での送信は ``Invalid signature`` になる）。直列化できない payload は
        :class:`_InvalidPayloadError` に変換し、リトライ可否の判断は呼び出し側に委ねる。
        """
        try:
            body = serialize_body(payload)
        except (TypeError, ValueError, RecursionError) as e:
            # NaN / Infinity など厳密な JSON でない値や、JSON 直列化できない
            # オブジェクトはリトライしても直らないため、送信せずに payload 不正
            # として呼び出し側で即返す（network_or_parse_error に混ぜない）。
            raise _InvalidPayloadError(str(e)) from e
        # ログにも署名対象と同じバイト列（compact JSON）を出す。
        logging.debug("Payload: %s", body)
        ensure_json_content_type(headers)
        sign_headers(headers, body)
        response = self.session.post(
            self.API_URL, headers=headers, data=body.encode("utf-8"), timeout=self.DEFAULT_TIMEOUT
        )
        if response.status_code == 401:
            raise HWAuthError(Messages.AUTH_ERROR)
        response.raise_for_status()
        return response

    @staticmethod
    def _decode_response_json(response: requests.Response) -> Any:
        """レスポンスを JSON として読み取る。署名不正のプレーンテキストは認証エラーにする。"""
        try:
            return response.json()
        except ValueError:
            # 署名不正はステータス 200 + text/plain で返ることがある。
            # JSON でない応答は従来どおり network_or_parse_error 経路へ流す。
            if is_invalid_signature_response(response.text):
                raise HWAuthError(Messages.AUTH_ERROR)
            raise

    @staticmethod
    def _response_error_name(error: Any) -> Any:
        return error.get("name") if isinstance(error, dict) else str(error)

    @staticmethod
    def _parse_response(res_data: Any, request_id: int) -> HWResponse:
        """デコード済みレスポンスを ``HWResponse`` に変換する。認証エラー名は ``HWAuthError`` を送出する。"""
        # 1. Global error check
        if "error" in res_data:
            error = res_data["error"]
            error_name = HWClient._response_error_name(error)

            if str(error_name) in AUTH_ERROR_NAMES:
                raise HWAuthError(Messages.AUTH_ERROR)

            return HWResponse(status=ResponseStatus.ERROR, error_name=error_name, detail=error, request_id=request_id)

        # 2. Call-level response check
        if "results" in res_data and len(res_data["results"]) > 0:
            results = res_data["results"]

            # 単一コールの場合は従来通り最初の結果を返す (後方互換性)
            if len(results) == 1:
                call_result = results[0]
                if "error" in call_result:
                    error = call_result["error"]
                    error_name = HWClient._response_error_name(error)

                    if str(error_name) in AUTH_ERROR_NAMES:
                        raise HWAuthError(Messages.AUTH_ERROR)

                    return HWResponse(status=ResponseStatus.ERROR, error_name=error_name, detail=error, request_id=request_id)
                elif "result" in call_result:
                    return HWResponse(status=ResponseStatus.SUCCESS, detail=call_result["result"], request_id=request_id)
                else:
                    return HWResponse(
                        status=ResponseStatus.UNEXPECTED, error_name="unknown_format", detail=call_result, request_id=request_id
                    )

            # 複数コールの場合は ident をキーにした辞書を返す
            results_map = {}
            for i, call_result in enumerate(results):
                # ident がない場合はインデックスを使用。payload の calls リストと
                # results リストの順序は一致している前提で、results 内の ident を優先する。
                ident = call_result.get("ident", str(i))
                results_map[ident] = call_result

            return HWResponse(status=ResponseStatus.SUCCESS, detail=results_map, request_id=request_id)
        else:
            return HWResponse(status=ResponseStatus.UNEXPECTED, error_name="empty_results", detail=res_data, request_id=request_id)

    def call(
        self, payload: dict[str, Any], *, max_retries: int | None = None
    ) -> HWResponse:
        """
        APIを呼び出し、統一されたエラーハンドリングを行う。
        一時的なネットワークエラーやレートリミットに対してはリトライを行う。

        Args:
            payload: RPC payload.
            max_retries: Retry budget for transient errors. ``None`` keeps the
                default :attr:`MAX_RETRIES` behaviour; ``0`` means a single
                attempt (required for non-idempotent calls such as attacks,
                where a retry could consume a second attempt).

        Returns:
            HWResponse オブジェクト
        Raises:
            HWAuthError: 認証エラーが発生した場合

        送信・解析系の列挙例外（``requests.RequestException``、JSON・応答構造のエラー）は
        ``HWResponse`` に変換する。それ以外の例外は変換せずに呼び出し側に伝播する。
        """
        retries = self.MAX_RETRIES if max_retries is None else max(0, int(max_retries))
        headers = self.get_headers()
        current_request_id = self.request_id

        attempt = 0
        while True:
            try:
                self._update_action_tss(payload)
                try:
                    response = self._send_once(payload, headers)
                except _InvalidPayloadError as e:
                    return HWResponse(
                        status=ResponseStatus.UNEXPECTED,
                        error_name="invalid_payload",
                        detail=str(e),
                        request_id=current_request_id,
                    )
                res_data = self._decode_response_json(response)

                return self._parse_response(res_data, current_request_id)

            except HWAuthError:
                raise
            except (Timeout, ConnectionError, HTTPError) as e:
                if isinstance(e, HTTPError):
                    status_code = e.response.status_code if e.response is not None else None
                    response_text = (
                        str(e.response.text or "") if e.response is not None else ""
                    )
                    # 署名不正は 401 ではなく 4xx/5xx + text/plain で返ることもある。
                    # リトライしても同じ署名で拒否されるだけなので認証エラーにする。
                    if is_invalid_signature_response(response_text):
                        raise HWAuthError(Messages.AUTH_ERROR)
                    # 429 (Too Many Requests) または 5xx (Server Error) はリトライ
                    if status_code != 429 and (status_code is None or not (500 <= status_code < 600)):
                        detail = f"{str(e)} | Response: {response_text[:500]}"
                        return HWResponse(
                            status=ResponseStatus.UNEXPECTED, error_name="network_or_parse_error", detail=detail, request_id=current_request_id
                        )

                attempt += 1
                if attempt > retries:
                    response_text = ""
                    if isinstance(e, HTTPError) and e.response is not None:
                        response_text = f" | Response: {str(e.response.text or '')[:500]}"
                    
                    detail = f"{str(e)}{response_text}"
                    return HWResponse(
                        status=ResponseStatus.UNEXPECTED, error_name="network_or_parse_error", detail=detail, request_id=current_request_id
                    )

                # Exponential backoff with jitter
                sleep_time = (self.RETRY_BACKOFF * (2 ** (attempt - 1))) + (random.random() * 0.1)
                time.sleep(sleep_time)

                # リトライ時は request-id を更新して新しいリクエストとして送る
                headers = self.get_headers()
                current_request_id = self.request_id

            except (requests.RequestException, ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError, RecursionError) as e:
                # 列挙した送信・解析系の例外は UNEXPECTED に変換し、それ以外は伝播させる。
                logging.debug("HWClient.call failed with unexpected transport/parse error", exc_info=True)
                return HWResponse(status=ResponseStatus.UNEXPECTED, error_name="network_or_parse_error", detail=str(e), request_id=current_request_id)

    def mission_get_all(self) -> HWResponse:
        """キャンペーン（ストーリーモード）の各ステージクリア状況を取得"""
        payload = {"calls": [{"name": ApiAction.MISSION_GET_ALL, "args": {}, "ident": "body"}]}
        return self.call(payload)

    def quest_get_all(self) -> HWResponse:
        """全クエスト（デイリー/メイン/ギルド/イベント/バトルパス等）の進捗を取得"""
        payload = {"calls": [{"name": ApiAction.QUEST_GET_ALL, "args": {}, "ident": "body"}]}
        return self.call(payload)

    def quest_farm(self, quest_id: int) -> HWResponse:
        """クエストの報酬を受け取る（条件達成済み state=2 のもののみ有効）"""
        payload = {
            "calls": [
                {
                    "name": ApiAction.QUEST_FARM,
                    "args": {"questId": quest_id},
                    "ident": "body",
                }
            ]
        }
        return self.call(payload)

    def quest_operation(self, action: ApiAction, args: dict[str, Any]) -> HWResponse:
        """デイリークエストを進めるゲーム操作（強化/召喚/購入等）を実行"""
        payload = {"calls": [{"name": action, "args": args, "ident": "body"}]}
        return self.call(payload)

    def battle_get_by_type(
        self,
        battle_type: str = "arena",
        *,
        limit: int = BATTLE_GET_MAX_LIMIT,
        offset: int = 0,
    ) -> HWResponse:
        """戦闘リプレイ履歴を取得する（battleGetByType）。

        レスポンスの ``response.replays`` には attackers/defenders の完全な
        構成と ``result``（win/stars/serverVersion）、``seed`` が含まれる。
        ``response.users`` は replay に登場する userId のプロフィール。

        Args:
            battle_type: リプレイ種別（``arena`` / ``grand`` など）。
            limit: 取得件数。``1`` 以上 :data:`BATTLE_GET_MAX_LIMIT`
                （20）以下。上限を超える値はサーバーが ``ArgumentError`` で
                拒否するため、送信前に検証する。
            offset: 読み飛ばす件数。

        Raises:
            ValueError: ``limit`` が整数でない、または 1..20 の範囲外の場合。
        """
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise ValueError(
                "battleGetByType limit must be an int between 1 and "
                f"{BATTLE_GET_MAX_LIMIT} (got {limit!r})."
            )
        if not 1 <= limit <= BATTLE_GET_MAX_LIMIT:
            raise ValueError(
                "battleGetByType limit must be between 1 and "
                f"{BATTLE_GET_MAX_LIMIT} (got {limit})."
            )
        payload = {
            "calls": [
                {
                    "name": ApiAction.BATTLE_GET_BY_TYPE,
                    "args": {"type": battle_type, "limit": limit, "offset": int(offset)},
                    "ident": "body",
                }
            ]
        }
        return self.call(payload)

    def clan_get_info(self) -> HWResponse:
        """所属クラン（ギルド）の情報を取得する。

        レスポンス（``detail["response"]``）の ``stat.activityForRuneAvailable``
        が「今日のグリフ強化で得られるギルド活動ポイントをまだ獲得できるか」を
        表す（実測で確認）。``serverResetTime`` は次のサーバーリセット時刻。
        """
        payload = {"calls": [{"name": ApiAction.CLAN_GET_INFO, "args": {}, "ident": "body"}]}
        return self.call(payload)

    def chat_get_all(
        self,
        chat_type: str = "clan",
        count: int = 50,
        last_id: str | None = None,
        user_id: str | None = None,
    ) -> HWResponse:
        """チャット履歴を取得する（chatGetAll）。

        Args:
            chat_type: チャット種別（``clan``/``training``/``xgvg``/``server``/
                ``clanDomination``（AoC の参加者チャット）/``personal``）。
            count: 取得件数（1-200 にクランプ、既定 50）。``clanDomination`` は
                サーバーが件数を無視して常に最新50件を返す。
            last_id: ページネーション用（指定 ID 以前のメッセージを取得。CLI では ``--last-id`` で指定）。
                ``clanDomination`` はサーバーが ``lastId`` を無視して常に最新50件を返すため、
                CLI では指定を受け付けない。
            user_id: 個人チャット（``personal``）の相手 userId。
                省略時は ``userId`` を送らないだけで、会話一覧は返らない
                （一覧は ``chat_get_talks()`` / ``chatGetTalks`` を使う）。
        """
        # count は 1-200 にクランプ（API 負荷とレスポンスサイズを制限）。ValueError 等はデフォルトにフォールバック。
        try:
            count_int = int(count) if count is not None else 50
        except (TypeError, ValueError):
            count_int = 50
        count_int = max(1, min(200, count_int))
        args: dict[str, Any] = {"chatType": chat_type, "count": count_int}
        if last_id is not None:
            args["lastId"] = str(last_id)
        if user_id:
            args["userId"] = str(user_id)
        payload = {
            "calls": [{"name": ApiAction.CHAT_GET_ALL, "args": args, "ident": "body"}]
        }
        return self.call(payload)

    def chat_get_talks(self) -> HWResponse:
        """個人チャットの会話一覧を取得する（chatGetTalks）。

        `response.talks` は ``userId`` / ``lastMessage`` / ``lastMessageType`` /
        ``utime`` / ``seen`` / ``read`` を持ち、``utime`` 降順（最新順）で返る。
        """
        payload = {
            "calls": [{"name": ApiAction.CHAT_GET_TALKS, "args": {}, "ident": "body"}]
        }
        return self.call(payload)

    def chat_send_challenge(
        self,
        user_id: str | int,
        heroes: list[int],
        challenge_type: str = "titan",
        favor: dict[str, int] | None = None,
        text: str = "",
        manual: bool = False,
        max_upgrade: bool = True,
    ) -> HWResponse:
        """個人チャットの相手にフレンドリーチャレンジを送る（chatSendChallenge）。

        チャレンジは相手側の personal スレッドに ``messageType=challenge`` の
        メッセージとして届き、その ``id`` が ``chatAcceptChallenge`` に渡す
        ``messageId`` になる。送信の重複を避けるためリトライしない
        （``max_retries=0``）。
        """
        payload = {
            "calls": [
                {
                    "name": ApiAction.CHAT_SEND_CHALLENGE,
                    "args": {
                        "chatType": "personal",
                        "heroes": [int(h) for h in heroes],
                        "favor": favor or {},
                        "text": text,
                        "type": challenge_type,
                        "manual": manual,
                        "maxUpgrade": max_upgrade,
                        "userId": str(user_id),
                    },
                    "context": {"actionTs": 0},
                    "ident": "body",
                }
            ]
        }
        return self.call(payload, max_retries=0)

    def chat_accept_challenge(
        self,
        user_id: str | int,
        message_id: str | int,
        heroes: list[int],
        favor: dict[str, int] | None = None,
        max_upgrade: bool = True,
    ) -> HWResponse:
        """チャレンジをバトルする（chatAcceptChallenge）。

        受信者専用ではない。受信者・送信者のどちらも実行できる。
        ``user_id`` は personal スレッドの相手（受信者なら送信者、送信者なら
        受信者）、``message_id`` は双方で共有する personal スレッドの
        ``challenge`` メッセージの ``id``、``heroes`` は攻撃側チーム
        （自分の保存チーム全員）。レスポンスの ``response.battle`` に
        ``result.win`` / ``result.stars`` / ``id``（リプレイID）が入る。
        バトルの重複実行を避けるためリトライしない（``max_retries=0``）。
        """
        payload = {
            "calls": [
                {
                    "name": ApiAction.CHAT_ACCEPT_CHALLENGE,
                    "args": {
                        "messageId": message_id,
                        "heroes": [int(h) for h in heroes],
                        "favor": favor or {},
                        "maxUpgrade": max_upgrade,
                        "userId": str(user_id),
                    },
                    "context": {"actionTs": 0},
                    "ident": "body",
                }
            ]
        }
        return self.call(payload, max_retries=0)

    def team_get_all(self) -> HWResponse:
        """保存済みチーム一覧を取得する（teamGetAll）。

        ``response.challenge_titan`` / ``response.challenge`` がフレンドリー
        チャレンジ用の保存チーム。
        """
        payload = {"calls": [{"name": ApiAction.TEAM_GET_ALL, "args": {}, "ident": "body"}]}
        return self.call(payload)

    def user_get_info(self) -> HWResponse:
        """自分のプレイヤー情報を取得する（userGetInfo）。

        ``response.id`` がプレイヤーID（``x-auth-user-id`` ヘッダーとは別物）。
        """
        payload = {"calls": [{"name": ApiAction.USER_GET_INFO, "args": {}, "ident": "body"}]}
        return self.call(payload)

    def user_get_info_by_ids(self, ids: list[str]) -> HWResponse:
        """複数プレイヤーの情報を一括取得する（userGetInfoByIds）。

        Args:
            ids: プレイヤーIDのリスト（最大300件）。
        """
        payload = {
            "calls": [
                {
                    "name": ApiAction.USER_GET_INFO_BY_IDS,
                    "args": {"ids": [str(i) for i in ids]},
                    "ident": "body",
                }
            ]
        }
        return self.call(payload)

    def build_mission_payload(self, mission_id: int, times: int = 3) -> dict[str, Any]:
        """ミッションレイド用ペイロードを生成"""
        if not (1 <= times <= 3):
            raise ValueError(f"times must be between 1 and 3, but got {times}")
        return {"calls": [{"name": ApiAction.MISSION_RAID, "args": {"id": mission_id, "times": times}, "context": {"actionTs": 0}, "ident": "body"}]}

    def prepare_item_payload(self, payload_template: dict[str, Any]) -> dict[str, Any]:
        """アイテムレイド用ペイロードをディープコピー（actionTsの更新はcall()で行うためコピーのみ）"""
        return copy.deepcopy(payload_template)

    def recover_stamina(self, lib_id: int = 17, amount: int = 1) -> HWResponse:
        """スタミナポーションを使用してスタミナを回復する"""
        payload = {
            "calls": [
                {
                    "name": ApiAction.CONSUMABLE_USE_STAMINA,
                    "args": {"libId": lib_id, "amount": amount},
                    "context": {"actionTs": 0},
                    "ident": "stamina_recovery",
                }
            ]
        }
        return self.call(payload)

    def exchange_stones(self) -> HWResponse:
        """ソウルストーンを換金する。結果にストーン数情報を含めて返す。

        Returns:
            HWResponse オブジェクト (成功時は exchange_info に ExchangeInfo が入る)
        """
        payload = {"calls": [{"name": ApiAction.INVENTORY_EXCHANGE_STONES, "args": {}, "ident": "exchange_stones"}]}
        res = self.call(payload)

        if res.is_success:
            try:
                # 換金されたストーンの情報を抽出 (response -> cost -> fragmentHero)
                if res.detail is None:
                    response: Any = {}
                elif isinstance(res.detail, dict):
                    response = res.detail.get("response", {})
                else:
                    raise TypeError(
                        "unexpected exchange_stones detail type: "
                        f"{type(res.detail).__name__}"
                    )
                if not isinstance(response, dict):
                    raise TypeError(
                        "unexpected exchange_stones response type: "
                        f"{type(response).__name__}"
                    )
                cost = response.get("cost", {})
                raw_fragments: list[Any] = []
                if isinstance(cost, dict):
                    raw_fragments.append(cost.get("fragmentHero", {}))
                elif isinstance(cost, list):
                    # サーバーが cost を配列で返す場合がある。空配列は交換なし。
                    for entry in cost:
                        if not isinstance(entry, dict):
                            raise TypeError(
                                "unexpected exchange_stones cost list entry "
                                f"type: {type(entry).__name__}"
                            )
                        raw_fragments.append(entry.get("fragmentHero", {}))
                else:
                    raise TypeError(
                        f"unexpected exchange_stones cost type: {type(cost).__name__}"
                    )

                total_stones = 0
                for fragments in raw_fragments:
                    if not isinstance(fragments, dict):
                        raise TypeError(
                            "unexpected exchange_stones fragmentHero type: "
                            f"{type(fragments).__name__}"
                        )
                    for value in fragments.values():
                        if isinstance(value, bool) or not isinstance(value, int):
                            raise TypeError(
                                "unexpected exchange_stones fragmentHero value "
                                f"type: {type(value).__name__}"
                            )
                        # 同じヒーローIDが複数要素に出ても上書きせず合算する
                        total_stones += value
                res.exchange_info = ExchangeInfo(stones=total_stones)
            except (AttributeError, TypeError, ValueError, KeyError):
                logging.warning(
                    "exchange_stones response parse failed; treating exchanged stones as 0",
                    exc_info=True,
                )
                res.exchange_info = ExchangeInfo(stones=0)

        return res

    def fetch_player_status(self) -> PlayerStatus:
        """現在のプレイヤー情報（名前、レベル、リソース、アリーナ順位）を取得する。

        取得できない name（前後空白を除去して空になる場合を含む）は
        ``PlayerStatus.UNKNOWN_NAME``、取得できない数値項目は 0 を入れた
        :class:`PlayerStatus` を返す。有効な name は前後空白を除去して返す。
        """
        # ユーザー情報とアリーナ情報を1回のリクエストでまとめて取得 (通信効率化)
        payload = {
            "calls": [
                {"name": ApiAction.USER_GET_INFO, "args": {}, "ident": "user"},
                {"name": ApiAction.ARENA_GET_ALL, "args": {}, "ident": "arena"},
            ]
        }
        res = self.call(payload)

        user_data: dict[str, Any] = {}
        arena_data: dict[str, Any] = {}

        def _response_of(ident: str) -> dict[str, Any]:
            item = res.detail.get(ident) if isinstance(res.detail, dict) else None
            if not isinstance(item, dict):
                return {}
            result = item.get("result")
            if not isinstance(result, dict):
                return {}
            response = result.get("response")
            return response if isinstance(response, dict) else {}

        if res.is_success and isinstance(res.detail, dict):
            # ident による結果の抽出
            user_data = _response_of("user")
            arena_data = _response_of("arena")

        # データの抽出（auth.get_user_info と同じ明示キーで from_dict に集約）
        return PlayerStatus.from_dict(
            {
                "id": user_data.get("id"),
                "name": user_data.get("name"),
                "level": user_data.get("level"),
                "gold": user_data.get("gold"),
                "gems": user_data.get("starMoney"),
                "energy": _refillable_energy(user_data),
                "arena_rank": arena_data.get("arenaPlace"),
                "grand_rank": arena_data.get("grandPlace"),
                "timezone": user_data.get("timeZone"),
                "next_day_ts": user_data.get("nextDayTs"),
            }
        )

    def sleep(self) -> None:
        """APIリクエスト間のインターバル（レートリミット回避）"""
        time.sleep(self.DEFAULT_SLEEP)
