"""Invasion の自動実行（チャプター1）。

``invasion_getInfo`` で現在の章・ボス・フラグメント・残りライフを確認し、
1 ボスごとに次のループを実行する。

1. ``invasion_rollEmblems`` でエンブレム候補があれば先頭を
   ``invasion_selectEmblem`` で選択する。
2. ``shopGetAll`` から ``invasionFragment*`` 報酬を持つストールショップを
   動的に検出して在庫を読み、ターゲットチタン / Hero のフラグメント
   （最大レベル 7）やランダム枠を購入する。買えるめぼしい枠が無ければ
   ``shopRefresh`` で更新し、コインの範囲で購入を続ける。
3. 現在のフラグメントから 5 体のチームを選び、``invasion_bossStart`` で
   バトルを開始する。サーバーは ``progress`` を再シミュレーションして検証
   するため、結果は選択したゲームエンジン（``hybrid``: Dev userscript ブリッジ /
   ``playwright``）で計算し、
   ``invasion_bossEnd`` に送る。固定の ``progress`` を送ると ``invalidBattle``
   になる。
4. ``invasion_getInfo`` で次のボスを確認し、全ボス撃破まで繰り返す。

``--dry-run`` は読み取り RPC（``invasion_getInfo`` / ``shopGetAll`` /
``inventoryGet`` / ``shopGet``、Hero イベントでは ``heroGetAll`` も、farm の
目標取得時は ``questGetAll`` も）だけを送り、状態を変更しない。認証エラー
（``HWAuthError``）は握りつぶさず再送出する。
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any

from hw_genie.battle.engine import (
    DEFAULT_AUTH_SERVER_URL,
    INVASION_HERO_CONFIG_GETTER,
    INVASION_TITAN_CONFIG_GETTER,
)
from hw_genie.core.client import (
    ApiAction,
    Emojis,
    ErrorName,
    HWAuthError,
    HWClient,
    get_header,
    load_session_headers,
    raise_if_unexpected,
    response_error_name,
)
from hw_genie.core.library import id_label
from hw_genie.core.shop import ShopReadError, fetch_shops, is_bought
from hw_genie.core.utils import merge_reward_entries, safe_int

logger = logging.getLogger(__name__)

def _format_team_ids(team: tuple[int, ...] | list[int]) -> str:
    return ",".join(id_label("hero", unit_id) for unit_id in team)


def _format_fragment_levels(levels: dict[Any, Any]) -> str:
    if not levels:
        return "-"
    return ", ".join(
        f"{id_label('hero', unit_id)}: Lv{level}" for unit_id, level in levels.items()
    )


#: ストールコインの coin ID。
EVENT_COIN_ID = 1080
#: ショップ更新の消費コイン。
SHOP_REFRESH_COST = 3
#: リフレッシュを判断する際の最低購入可能額（割引枠 12 コインを基準）。
SHOP_MIN_SLOT_COST = 12
#: 1 ボスあたりのショップ更新上限（無限にコインを溶かさないため）。
MAX_REFRESHES_PER_BATTLE = 3
#: ボス数×連敗上限の反復数に加えるマージン（暴走防止）。
BATTLE_ITERATION_MARGIN = 6
#: --farm の既定目標勝利数（invasion_getInfo / questGetAll の取得・パース失敗、
#: イベント ID 不明などでクエスト進捗を判定できない場合のフォールバック）。
DEFAULT_FARM_MAX_WINS = 59
#: --farm で章を再エントリーする最大周回数（無限ループ防止）。
MAX_FARM_CYCLES = 500
#: --farm で連続して 0 勝のまま再エントリーした場合に打ち切る回数。
MAX_FARM_ZERO_WIN_CYCLES = 3
#: 1 ボス戦の開始から結果送信までの既定待機秒数（サーバーの速度検知対策）。
DEFAULT_BATTLE_DELAY_SECONDS = 30.0
#: 速度検知（NotAvailable / abnormal speed）時の待機秒数と再試行回数。
DEFAULT_SPEED_LIMIT_WAIT_SECONDS = 120.0
MAX_SPEED_LIMIT_RETRIES = 2
#: 同じボスに連続で敗北した場合の打ち切り回数（ライフが減らないボス対策）。
MAX_LOSSES_PER_BOSS = 3
#: userscript bridge の job queue stall 時の再計算回数と待機秒数。
MAX_BRIDGE_CALC_RETRIES = 2
BRIDGE_CALC_RETRY_WAIT_SECONDS = 10.0
#: --farm で速度検知後に同じ章のまま再試行する回数と遅延増分。
MAX_FARM_SPEED_LIMIT_RETRIES = 2
FARM_SPEED_LIMIT_BACKOFF_STEP = 15.0
FARM_SPEED_LIMIT_MAX_DELAY = 90.0
#: ショップで強化できる 1 ユニットあたりの最大レベル。
MAX_UNIT_LEVEL = 7
#: チーム編成人数。
TEAM_SIZE = 5
#: ライフの初期値（``lives`` が欠落した場合の既定値）。
DEFAULT_LIVES = 3
#: Titan イベントで優先する目標チーム。この順序で 5 体を選ぶ。
TARGET_TITAN_IDS: tuple[int, ...] = (4054, 4014, 4052, 4051, 4050)
#: バトル開始時に既定で指定する精霊。
DEFAULT_FIRST_SPIRIT_ELEMENT = "distortion"
DEFAULT_SECOND_SPIRIT_ELEMENT = "fire"
#: キャラクター種別ごとの fragments ID 帯。
TITAN_ID_MIN = 4000
TITAN_ID_MAX = 4500
HERO_ID_MIN = 1
HERO_ID_MAX = 1000
#: Invasion ショップの reward に現れるキー。
INVASION_SHOP_REWARD_KEYS = frozenset(
    {
        "invasionFragmentHero",
        "invasionFragmentHeroRand",
        "invasionFragmentTitan",
        "invasionFragmentTitanRand",
        "invasionFragmentPet",
        "invasionFragmentPetRand",
        "invasionFragmentSkill",
        "invasionFragmentSkillRand",
    }
)


class InvasionReadError(Exception):
    """Invasion RPC の取得・パース・検証失敗（認証エラーは HWAuthError のまま）。"""


class InvasionSpeedLimitError(InvasionReadError):
    """サーバーの Invasion 速度検知（abnormal speed）による拒否。"""


class InvasionInterruptedError(Exception):
    """協調キャンセル（Ctrl+C）による中断。"""


def _cancel_requested() -> bool:
    try:
        from hw_genie.runner import is_cancelled

        return bool(is_cancelled())
    except Exception:  # noqa: BLE001 - direct library use without runner cancel state
        return False


def _interruptible_sleep(seconds: float) -> None:
    """Cancel flag を監視しながら sleep する（Ctrl+C で速やかに止まる）。"""
    remaining = max(0.0, float(seconds))
    while remaining > 0:
        if _cancel_requested():
            raise InvasionInterruptedError("interrupted by user")
        step = min(0.5, remaining)
        time.sleep(step)
        remaining -= step
    if _cancel_requested():
        raise InvasionInterruptedError("interrupted by user")


def _print_interrupted(prefix: str) -> None:
    print(f"{Emojis.WARNING}{prefix}Interrupted by user.", flush=True)


@dataclass
class InvasionResult:
    """Invasion 実行結果サマリー（単体 CLI / multi 共通）。"""

    chapter_id: int
    dry_run: bool = False
    dry_run_reentry: bool = False
    battle_kind: str | None = None
    shop_id: int | None = None
    bosses_won: int = 0
    losses: int = 0
    battles_attempted: int = 0
    emblems_selected: list[int] = field(default_factory=list)
    items_bought: int = 0
    refreshes: int = 0
    coins_spent: int = 0
    coins_earned: int = 0
    coin_balance: int | None = None
    team: tuple[int, ...] = ()
    fragments: dict[int, int] = field(default_factory=dict)
    rewards: dict[str, int] = field(default_factory=dict)
    already_complete: bool = False
    chapter_completed: bool = False
    lives_exhausted: bool = False
    insufficient_units: bool = False
    speed_limited: bool = False
    boss_stalled: bool = False
    interrupted: bool = False
    stopped_before_last: bool = False
    surrendered: bool = False
    reached_max_wins: bool = False
    max_wins: int | None = None
    cycles: int = 0
    error: str | None = None
    last_error: str | None = None
    failed: int = 0

    @property
    def is_failure(self) -> bool:
        """コマンド全体を失敗（exit 1）とするべき結果か。"""
        return bool(self.error) or self.failed > 0


def _response_from_detail(detail: Any, action: str) -> dict[str, Any]:
    """単一コールの ``res.detail`` から ``response`` dict を取り出す。"""
    if not isinstance(detail, dict):
        raise InvasionReadError(f"{action} returned unexpected response (detail is not a dict)")
    response = detail.get("response")
    if not isinstance(response, dict):
        raise InvasionReadError(f"{action} returned unexpected response (missing 'response' dict)")
    if response.get("error"):
        reason = response.get("reason") or response.get("description") or "error"
        raise InvasionReadError(f"{action} failed ({reason})")
    return response


def attach_auth_refresher(client: HWClient, account_alias: str | None) -> None:
    """長い周回中に x-auth-token がローテーションしても追従できる callback を付ける。"""
    if not account_alias:
        return

    def _refresh() -> dict[str, str] | None:
        try:
            fresh = load_session_headers(account_alias, fresh=True)
        except Exception as exc:  # noqa: BLE001 - auth retry is best-effort here
            logger.warning(
                "Invasion auth refresh load failed for %s: %s", account_alias, exc
            )
            return None
        if not isinstance(fresh, dict) or not get_header(fresh, "x-auth-token"):
            return None
        client.update_headers(fresh)
        listeners = getattr(client, "_invasion_engine_header_listeners", None)
        if isinstance(listeners, list):
            for listener in list(listeners):
                try:
                    listener(fresh)
                except Exception as exc:  # noqa: BLE001 - engine refresh is best-effort
                    logger.warning(
                        "Invasion engine header refresh listener failed for %s: %s",
                        account_alias,
                        exc,
                    )
        return fresh

    setattr(client, "_invasion_refresh_auth", _refresh)


def _refresh_headers_best_effort(refresh: Any, *, context: str) -> dict[str, str] | None:
    """認証リフレッシュ callback を呼び、失敗時は None を返す。"""
    try:
        candidate = refresh()
    except InvasionInterruptedError:
        raise
    except Exception as exc:  # noqa: BLE001 - refresh is best-effort and must not abort the RPC
        logger.warning("Invasion auth refresh failed during %s: %s", context, exc)
        return None
    return candidate if isinstance(candidate, dict) else None


def _poll_refreshed_auth_token(
    client: HWClient,
    refresh: Any,
    previous_token: str | None,
) -> str | None:
    """期限切れ後に userscript が書き込む新トークンを上限付きで待つ。

    待機回数・間隔は ``runner`` の認証リトライ定数に従う。キャンセル要求は
    待機中にも確認し、総待機時間は ``polls * wait`` 秒で打ち切る。
    """
    from hw_genie.runner import _AUTH_REFRESH_POLLS, _AUTH_REFRESH_WAIT

    polls = max(0, int(_AUTH_REFRESH_POLLS))
    wait = max(0.0, float(_AUTH_REFRESH_WAIT))
    if polls == 0:
        logger.warning("Invasion auth refresh has a zero poll budget; not retrying")
        return None
    logger.warning(
        "Invasion x-auth-token expired; polling for refreshed session token "
        "up to %d time(s) (%ss each)",
        polls,
        wait,
    )
    for attempt in range(1, polls + 1):
        _interruptible_sleep(wait)
        candidate = _refresh_headers_best_effort(refresh, context="auth retry")
        if _cancel_requested():
            raise InvasionInterruptedError("interrupted by user")
        if candidate is None:
            current = getattr(client, "headers", None)
            candidate = current if isinstance(current, dict) else None
        token = (
            get_header(candidate, "x-auth-token")
            if isinstance(candidate, dict)
            else None
        )
        if token and token != previous_token:
            if _cancel_requested():
                raise InvasionInterruptedError("interrupted by user")
            logger.warning(
                "Invasion refreshed x-auth-token detected after %d/%d poll(s); retrying RPC",
                attempt,
                polls,
            )
            return token
    if _cancel_requested():
        raise InvasionInterruptedError("interrupted by user")
    logger.warning(
        "Invasion auth refresh could not confirm a refreshed x-auth-token after "
        "%d poll(s); giving up auth retry",
        polls,
    )
    return None


def _send(
    client: HWClient,
    action: ApiAction | str,
    args: dict[str, Any] | None = None,
    *,
    max_retries: int | None = None,
) -> Any:
    """単一 RPC を送信し、レートリミットを待って応答を返す。"""
    payload = {"calls": [{"name": action, "args": args or {}, "ident": "body"}]}
    refresh = getattr(client, "_invasion_refresh_auth", None)
    if callable(refresh):
        _refresh_headers_best_effort(refresh, context="pre-request sync")
    try:
        res = client.call(payload, max_retries=max_retries)
    except HWAuthError:
        if not callable(refresh):
            raise
        prev_headers = getattr(client, "headers", None)
        prev_token = (
            get_header(prev_headers, "x-auth-token")
            if isinstance(prev_headers, dict)
            else None
        )
        new_token = _poll_refreshed_auth_token(client, refresh, prev_token)
        if not new_token:
            raise
        if _cancel_requested():
            raise InvasionInterruptedError("interrupted by user")
        res = client.call(payload, max_retries=max_retries)
    client.sleep()
    return res


def _success_response(
    client: HWClient,
    action: ApiAction,
    args: dict[str, Any] | None = None,
    *,
    max_retries: int | None = None,
) -> dict[str, Any]:
    """読み取り/操作 RPC を送り、成功時の ``response`` dict を返す。

    Raises:
        HWAuthError: 認証エラー（再送出）
        InvasionReadError: transport/API エラーまたは想定外レスポンス
    """
    try:
        res = _send(client, action, args, max_retries=max_retries)
    except (HWAuthError, InvasionInterruptedError):
        raise
    except Exception as exc:  # noqa: BLE001
        raise InvasionReadError(f"{action.value} failed: {exc}") from exc
    raise_if_unexpected(res, action.value, InvasionReadError)
    if not res.is_success:
        raise InvasionReadError(
            f"{action.value} failed ({response_error_name(res)})"
        )
    return _response_from_detail(res.detail, action.value)


def fetch_invasion_info(client: HWClient) -> dict[str, Any]:
    """``invasion_getInfo`` を呼び、検証済みの ``response`` dict を返す。"""
    response = _success_response(client, ApiAction.INVASION_GET_INFO)
    actions = response.get("actions")
    if not isinstance(actions, list):
        raise InvasionReadError(
            "invasion_getInfo returned unexpected response (invalid 'actions')"
        )
    for action in actions:
        if not isinstance(action, dict):
            raise InvasionReadError(
                "invasion_getInfo returned unexpected response (invalid action entry)"
            )
    return response


def _parse_int_id_map(value: Any) -> dict[int, int]:
    """``{"4050": 3}`` 形式を ``{4050: 3}`` に正規化する（非数値は無視）。"""
    result: dict[int, int] = {}
    if not isinstance(value, dict):
        return result
    for key, amount in value.items():
        try:
            item_id = int(key)
        except (TypeError, ValueError):
            continue
        result[item_id] = safe_int(amount)
    return result


def extract_unit_levels(info: dict[str, Any], kind: str) -> dict[int, int]:
    """``fragments`` から指定種別のユニットレベル（1 以上）を取り出す。

    Titan は 4000-4499、Hero は 1-999 の ID 帯を対象にする。精霊スキル
    （45xx）やペット（6000 番台）は含めない。0 は未所持なので省く。
    """
    fragments = info.get("fragments")
    if not isinstance(fragments, dict):
        return {}
    levels: dict[int, int] = {}
    for unit_id, level in _parse_int_id_map(fragments).items():
        if level <= 0:
            continue
        if kind == "titan":
            if TITAN_ID_MIN <= unit_id < TITAN_ID_MAX:
                levels[unit_id] = level
        elif kind == "hero":
            if HERO_ID_MIN <= unit_id < HERO_ID_MAX:
                levels[unit_id] = level
    return levels


def detect_invasion_kind(info: dict[str, Any]) -> str | None:
    """fragments の ID 帯から Titan / Hero イベントを判定する。"""
    fragments = info.get("fragments")
    if not isinstance(fragments, dict):
        return None
    parsed = _parse_int_id_map(fragments)
    nonzero = [unit_id for unit_id, level in parsed.items() if level > 0]
    candidates = nonzero or list(parsed)
    titan = any(TITAN_ID_MIN <= unit_id < TITAN_ID_MAX for unit_id in candidates)
    hero = any(HERO_ID_MIN <= unit_id < HERO_ID_MAX for unit_id in candidates)
    if titan and not hero:
        return "titan"
    if hero and not titan:
        return "hero"
    return None


def resolve_chapter_id(info: dict[str, Any], requested: int | None) -> int:
    """対象 chapterId を解決する。

    明示指定があればそれを使う。未指定なら進行中の activeChapterId、なければ
    ``invasion_getInfo`` のイベント ID（下 2 桁が 34 のとき -10 がチャプター ID）
    から求める。解決できない場合は ``InvasionReadError`` を送出する。
    """
    if requested:
        return int(requested)
    active = safe_int(info.get("activeChapterId"), 0)
    if active > 0:
        return active
    event_id = safe_int(info.get("id"), 0)
    if event_id >= 100 and event_id % 100 == 34:
        return event_id - 10
    raise InvasionReadError(
        "could not resolve Invasion chapter id (specify --chapter-id)"
    )


def _lives(info: dict[str, Any]) -> int:
    """``invasion_getInfo.lives`` を返す（欠落時は初期値の 3）。"""
    return safe_int(info.get("lives"), DEFAULT_LIVES)


def _max_battle_iterations(info: dict[str, Any]) -> int:
    """取得したボス数と ``MAX_LOSSES_PER_BOSS`` から反復上限を算出する。"""
    bosses = max(1, len(_boss_actions(info)))
    return bosses * MAX_LOSSES_PER_BOSS + BATTLE_ITERATION_MARGIN


def _kind_from_slot_reward(reward: dict[str, Any]) -> str | None:
    if "invasionFragmentHero" in reward or "invasionFragmentHeroRand" in reward:
        return "hero"
    if "invasionFragmentTitan" in reward or "invasionFragmentTitanRand" in reward:
        return "titan"
    return None


def resolve_invasion_shop(
    client: HWClient, expected_kind: str | None = None
) -> tuple[int, str | None]:
    """``shopGetAll`` から Invasion フラグメントを売るショップ ID を探す。

    イベントごとに shopId が変わるため、在庫に ``invasionFragment*`` が
    現れるショップを動的に選ぶ。イベント種別が確定している場合は同じ種別の
    ショップを優先し、未確定でも Hero / Titan の known kind ショップを
    Pet / Skill 専用ショップより優先する（Pet / Skill のみの場合はその
    ショップを選ぶ）。
    """
    try:
        response = fetch_shops(
            client,
            call=lambda c: _send(c, ApiAction.SHOP_GET_ALL),
            passthrough_exceptions=(InvasionInterruptedError,),
        )
    except ShopReadError as exc:
        raise InvasionReadError(str(exc)) from exc
    best_id: int | None = None
    best_kind: str | None = None
    best_score: tuple[bool, bool, int] | None = None
    for raw_id, shop in response.items():
        if not isinstance(shop, dict):
            continue
        slots = shop.get("slots")
        if not isinstance(slots, dict):
            continue
        count = 0
        kind: str | None = None
        for slot in slots.values():
            if not isinstance(slot, dict):
                continue
            reward = slot.get("reward")
            if not isinstance(reward, dict):
                continue
            if any(key in reward for key in INVASION_SHOP_REWARD_KEYS):
                count += 1
                slot_kind = _kind_from_slot_reward(reward)
                if slot_kind is not None:
                    kind = slot_kind
        if count <= 0:
            continue
        try:
            shop_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        matches_expected = expected_kind is not None and kind == expected_kind
        score = (matches_expected, kind is not None, count)
        if best_score is None or score > best_score:
            best_id = shop_id
            best_kind = kind
            best_score = score
    if best_id is None:
        raise InvasionReadError("no active Invasion shop found in shopGetAll")
    return best_id, best_kind


def fetch_shop(client: HWClient, shop_id: int) -> dict[str, Any]:
    """指定 shopId の在庫を取得する。"""
    return _success_response(client, ApiAction.SHOP_GET, {"shopId": shop_id})


def fetch_hero_powers(client: HWClient) -> dict[int, int]:
    """``heroGetAll`` から heroId -> power の辞書を作る。

    ``type`` が明示的に ``hero`` 以外（ペット等）の項目と Hero ID 帯外の
    項目は除外する。有効なヒーローが 0 件なら ``InvasionReadError``。
    """
    response = _success_response(client, ApiAction.HERO_GET_ALL)
    powers: dict[int, int] = {}
    for raw_id, hero in response.items():
        if not isinstance(hero, dict):
            continue
        hero_type = hero.get("type")
        if hero_type is not None and hero_type != "hero":
            continue
        hero_id = safe_int(hero.get("id"), safe_int(raw_id, 0))
        if not (HERO_ID_MIN <= hero_id < HERO_ID_MAX):
            continue
        power = safe_int(hero.get("power"), 0)
        if power > 0:
            powers[hero_id] = power
    if not powers:
        raise InvasionReadError("heroGetAll returned no valid hero entries")
    return powers


def _fetch_quests(client: HWClient) -> list[dict[str, Any]]:
    """``questGetAll`` の配列を返す。"""
    try:
        res = _send(client, ApiAction.QUEST_GET_ALL)
    except (HWAuthError, InvasionInterruptedError):
        raise
    except Exception as exc:  # noqa: BLE001
        raise InvasionReadError(f"questGetAll failed: {exc}") from exc
    raise_if_unexpected(res, "questGetAll", InvasionReadError)
    if not res.is_success:
        raise InvasionReadError(
            f"questGetAll failed ({response_error_name(res)})"
        )
    detail = res.detail
    response = detail.get("response") if isinstance(detail, dict) else detail
    if not isinstance(response, list):
        raise InvasionReadError("questGetAll returned unexpected response")
    quests: list[dict[str, Any]] = []
    for quest in response:
        if not isinstance(quest, dict):
            raise InvasionReadError(
                "questGetAll returned unexpected response (invalid quest entry)"
            )
        quests.append(quest)
    return quests


def _required_quest_int(value: Any, label: str, *, minimum: int = 0) -> int:
    """クエストの必須整数フィールドを検証して返す（不正ならパース失敗）。"""
    parsed = safe_int(value, None)
    if parsed is None or parsed < minimum:
        raise InvasionReadError(
            f"questGetAll returned unexpected response ({label})"
        )
    return parsed


def detect_invasion_win_progress(
    quests: list[dict[str, Any]], event_id: int
) -> int | None:
    """イベント勝利数クエストの現在 progress を返す。

    ``questGetAll`` には目標値が無く、勝利数クエスト群はイベント報酬コインの
    通貨 ID（イベント ID の先頭 6 桁と一致）を持ち、ID 末尾 0001〜0015 の
    最初の 15 連番で構成される。イベント系クエストが 0 件（全件が受取済みで
    消えた場合を含む）や勝利数クエスト群が残っていない場合は目標到達済み
    （``DEFAULT_FARM_MAX_WINS``）とみなす。戻り値が ``None`` になるのは
    イベント ID からプレフィックスを作れない（イベント ID 不明）場合のみ。
    イベント系クエストの reward/id/progress が不正な場合は
    ``InvasionReadError`` を送出し、``resolve_farm_target`` が
    ``DEFAULT_FARM_MAX_WINS`` にフォールバックする。
    """
    prefix = str(event_id)[:6] if event_id > 0 else ""
    if not prefix:
        return None
    season_quests: list[tuple[int, int]] = []
    for quest in quests:
        reward = quest.get("reward")
        if not isinstance(reward, dict):
            continue
        coin = reward.get("coin")
        if not isinstance(coin, dict):
            continue
        if not any(str(key).startswith(prefix) for key in coin):
            continue
        qid = _required_quest_int(quest.get("id"), "invalid quest id", minimum=1)
        progress = _required_quest_int(
            quest.get("progress"), "invalid quest progress", minimum=0
        )
        season_quests.append((qid, progress))
    if not season_quests:
        return DEFAULT_FARM_MAX_WINS
    base = (min(qid for qid, _ in season_quests) // 10000) * 10000
    win_progress = [
        progress
        for qid, progress in season_quests
        if 1 <= qid - base <= 15
    ]
    if not win_progress:
        return DEFAULT_FARM_MAX_WINS
    return max(win_progress)


def resolve_farm_target(
    client: HWClient, max_wins: int | None
) -> tuple[int, int | None, str]:
    """--farm の目標勝利数・クエスト progress・決定根拠を返す。

    明示 ``--max-wins`` があればそれを優先する。未指定ならイベント勝利数
    クエストの進捗を読み、必要勝利数 ``DEFAULT_FARM_MAX_WINS`` までの残り回数を
    目標にする。``questGetAll`` が成功してイベント系クエストが 0 件の場合は
    クエスト完了（残り 0）として扱い、``invasion_getInfo`` / ``questGetAll`` の
    取得・パース失敗やイベント ID 不明などでクエスト進捗を判定できない場合のみ
    ``DEFAULT_FARM_MAX_WINS`` にフォールバックする（イベント未開催はエラー）。
    """
    if max_wins is not None:
        return int(max_wins), None, "option"
    try:
        info = fetch_invasion_info(client)
    except (HWAuthError, InvasionInterruptedError):
        raise
    except Exception as exc:  # noqa: BLE001 - target detection must not abort farming
        logger.warning(
            "Invasion target detection failed while reading event info: %s", exc
        )
        return DEFAULT_FARM_MAX_WINS, None, "fallback"
    if _event_inactive(info):
        raise InvasionReadError("Invasion event is not active")
    try:
        event_id = safe_int(info.get("id"), 0)
        progress = detect_invasion_win_progress(_fetch_quests(client), event_id)
    except (HWAuthError, InvasionInterruptedError):
        raise
    except Exception as exc:  # noqa: BLE001 - parse/RPC failures use the default fallback
        logger.warning(
            "Invasion target detection failed while reading quests; "
            "using %d-win fallback: %s",
            DEFAULT_FARM_MAX_WINS,
            exc,
        )
        return DEFAULT_FARM_MAX_WINS, None, "fallback"
    if progress is None:
        return DEFAULT_FARM_MAX_WINS, None, "fallback"
    remaining = max(0, DEFAULT_FARM_MAX_WINS - progress)
    return remaining, progress, "quest"


def select_battle_team(
    levels: dict[int, int],
    target_ids: tuple[int, ...] = TARGET_TITAN_IDS,
    kind: str = "titan",
    hero_powers: dict[int, int] | None = None,
) -> tuple[int, ...]:
    """所持フラグメントから 5 体のバトルチームを選ぶ。

    Titan は目標編成の順序を優先し、未所持の目標は飛ばして、残りをレベル降順・
    ID 昇順で補完する。Hero は実際の heroGetAll の power 降順（同率はフラグメント
    レベル降順・ID 昇順）で上位 5 体を選ぶ。5 体に満たない場合は空タプルを返す。
    """
    if len(levels) < TEAM_SIZE:
        return ()
    if kind == "hero":
        powers = hero_powers or {}
        ordered = sorted(
            levels,
            key=lambda hid: (-powers.get(hid, 0), -levels.get(hid, 0), hid),
        )
        return tuple(ordered[:TEAM_SIZE])
    team: list[int] = []
    for titan_id in target_ids:
        if titan_id in levels and titan_id not in team:
            team.append(titan_id)
        if len(team) >= TEAM_SIZE:
            return tuple(team)
    others = sorted(
        (tid for tid in levels if tid not in team),
        key=lambda tid: (-levels[tid], tid),
    )
    for titan_id in others:
        team.append(titan_id)
        if len(team) >= TEAM_SIZE:
            break
    return tuple(team)


def _boss_actions(info: dict[str, Any]) -> list[dict[str, Any]]:
    """``actions`` から type == boss の payload 一覧を返す。"""
    payloads: list[dict[str, Any]] = []
    for action in info.get("actions", []):
        if not isinstance(action, dict) or action.get("type") != "boss":
            continue
        payload = action.get("payload")
        if isinstance(payload, dict):
            payloads.append(payload)
    return payloads


def next_available_boss(info: dict[str, Any]) -> dict[str, Any] | None:
    """次に挑戦可能なボスの payload を返す。全撃破済みなら None。

    先頭ボスは常に挑戦可能。以降は wins == 0 かつ prevBossDefeated が True
    のものを返す。wins > 0 のボスは撃破済みとして読み飛ばす。
    """
    for index, payload in enumerate(_boss_actions(info)):
        wins = safe_int(payload.get("wins"), 0)
        if wins > 0:
            continue
        if index == 0 or bool(payload.get("prevBossDefeated")):
            return payload
        return None
    return None


def _next_boss_id(info: dict[str, Any]) -> int | None:
    """表示用に次の挑戦可能ボスの ID を返す（不在・不正なら None）。"""
    boss = next_available_boss(info)
    if boss is None:
        return None
    boss_id = safe_int(boss.get("id"), 0)
    return boss_id if boss_id > 0 else None


def _all_bosses_defeated(info: dict[str, Any]) -> bool:
    payloads = _boss_actions(info)
    return bool(payloads) and all(
        safe_int(payload.get("wins"), 0) > 0 for payload in payloads
    )


def _chapter_already_complete(info: dict[str, Any], chapter_id: int) -> bool:
    """対象チャプターが既にクリア済みか。

    全ボス撃破（actions が残っている場合）は ``activeChapterId`` が対象
    チャプターと一致するときだけクリア済みとみなす。別チャプターが active
    な状態で対象を撃破済みの履歴と混同しないため。既に章選択を閉じて
    ``activeChapterId == 0`` になり actions が空で、``finishedChapters`` に
    対象 ID が記録されている状態も「クリア済み」とみなす（再選択で進行を
    リセットしないため）。
    """
    active = safe_int(info.get("activeChapterId"), 0)
    if _all_bosses_defeated(info):
        return active == chapter_id
    if _boss_actions(info):
        return False
    if active != 0:
        return False
    finished = info.get("finishedChapters")
    if not isinstance(finished, list):
        return False
    return any(safe_int(item, 0) == chapter_id for item in finished)


def _parse_event_coin_balance(response: dict[str, Any]) -> int:
    """``inventoryGet`` 応答からストールコイン残高を取り出す。"""
    coins = response.get("coin")
    if not isinstance(coins, dict):
        raise InvasionReadError(
            "inventoryGet returned unexpected response (missing 'coin')"
        )
    for key in (str(EVENT_COIN_ID), EVENT_COIN_ID):
        if key in coins:
            return safe_int(coins[key])
    return 0


def fetch_event_coin_balance(client: HWClient) -> int:
    """``inventoryGet`` の coin からストールコイン残高を返す。"""
    response = _success_response(client, ApiAction.INVENTORY_GET)
    return _parse_event_coin_balance(response)


def _parse_slots(shop_response: dict[str, Any]) -> dict[int, dict[str, Any]]:
    """shop レスポンスの ``slots`` を ``{slot_id: slot}`` に正規化する。"""
    raw_slots = shop_response.get("slots")
    if not isinstance(raw_slots, dict):
        raise InvasionReadError(
            "shop response returned unexpected shape (missing 'slots')"
        )
    slots: dict[int, dict[str, Any]] = {}
    for raw_key, slot in raw_slots.items():
        if not isinstance(slot, dict):
            continue
        try:
            slot_id = int(raw_key)
        except (TypeError, ValueError):
            continue
        slots[slot_id] = slot
    return slots


def _slot_cost(slot: dict[str, Any]) -> int | None:
    """slot のコスト（coin 1080）を返す。別通貨・欠落は None。"""
    cost = slot.get("cost")
    if not isinstance(cost, dict):
        return None
    coin = cost.get("coin")
    if not isinstance(coin, dict):
        return None
    for key in (str(EVENT_COIN_ID), EVENT_COIN_ID):
        if key in coin:
            return safe_int(coin[key])
    return None


def _reward_specific_increments(
    slot: dict[str, Any], kind: str
) -> dict[int, int] | None:
    """特定ユニットのフラグメント報酬なら ``{unit_id: amount}`` を返す。"""
    reward = slot.get("reward")
    if not isinstance(reward, dict):
        return None
    key = "invasionFragmentHero" if kind == "hero" else "invasionFragmentTitan"
    specific = reward.get(key)
    if isinstance(specific, dict):
        return {
            unit_id: amount
            for unit_id, amount in _parse_int_id_map(specific).items()
            if amount > 0
        }
    return None


def _reward_is_random_unit(slot: dict[str, Any], kind: str) -> bool:
    reward = slot.get("reward")
    if not isinstance(reward, dict):
        return False
    key = "invasionFragmentHeroRand" if kind == "hero" else "invasionFragmentTitanRand"
    value = reward.get(key)
    if isinstance(value, list) and value:
        return safe_int(value[0], 0) > 0
    return False


def _needs_more_shopping(
    levels: dict[int, int],
    target_ids: tuple[int, ...] = TARGET_TITAN_IDS,
    kind: str = "titan",
    hero_powers: dict[int, int] | None = None,
) -> bool:
    """まだ購入の余地があるか。

    5 体未満、現在の編成にレベル 7 未満がいる場合に加え、``_desired_slot_key``
    が購入対象にする未所持ユニット（Hero は編成最弱より高 power、Titan は
    未取得の目標 ID）も対象にする。
    """
    if len(levels) < TEAM_SIZE:
        return True
    team = select_battle_team(levels, target_ids, kind, hero_powers)
    if any(levels.get(unit_id, 0) < MAX_UNIT_LEVEL for unit_id in team):
        return True
    if kind == "hero":
        powers = hero_powers or {}
        weakest_power = min(powers.get(unit_id, 0) for unit_id in team)
        return any(
            power > 0
            and HERO_ID_MIN <= hero_id < HERO_ID_MAX
            and hero_id not in levels
            and power > weakest_power
            for hero_id, power in powers.items()
        )
    return any(target_id not in levels for target_id in target_ids)


def _desired_slot_key(
    slot_id: int,
    slot: dict[str, Any],
    levels: dict[int, int],
    target_ids: tuple[int, ...],
    kind: str = "titan",
    hero_powers: dict[int, int] | None = None,
) -> tuple[int, int, int, int, int] | None:
    """購入したい slot の優先度キー（小さいほど優先）。不要なら None。

    優先度:
      0: 目標チタン / 強化したいヒーローの特定フラグメント
      1: ランダムフラグメント
      2: 編成内の目標外ユニットの特定フラグメント（5 体未満時の補充を含む）
    """
    if is_bought(slot):
        return None
    cost = _slot_cost(slot)
    if cost is None or cost <= 0:
        return None
    increments = _reward_specific_increments(slot, kind)
    if increments is not None:
        if not increments:
            return None
        if kind == "hero":
            powers = hero_powers or {}
            team = select_battle_team(levels, target_ids, kind, powers)
            weakest_power = (
                min(powers.get(unit_id, 0) for unit_id in team)
                if len(team) == TEAM_SIZE
                else 0
            )
            benefit = 0
            new_ids: list[int] = []
            for hero_id, amount in increments.items():
                power = powers.get(hero_id, 0)
                if power <= 0:
                    continue
                if hero_id not in levels:
                    # 5体未満でも未所持ヒーローは編成候補になる。
                    if len(levels) < TEAM_SIZE or power > weakest_power:
                        benefit += power * amount
                        new_ids.append(hero_id)
                else:
                    level = levels.get(hero_id, 0)
                    if level < MAX_UNIT_LEVEL:
                        # increments は正の amount のみ、level は MAX 未満なので gain は正。
                        gain = min(amount, MAX_UNIT_LEVEL - level)
                        # 5体未満でも所持済みヒーローは強化対象にする
                        # （低レベル5体より最大強化1体が強い場合がある）。
                        if (
                            len(levels) < TEAM_SIZE
                            or hero_id in team
                            or power > weakest_power
                        ):
                            benefit += power * gain
            if benefit > 0:
                return (0, -benefit, -len(new_ids), cost, slot_id)
            return None
        target_hits = [
            tid
            for tid in increments
            if tid in target_ids and levels.get(tid, 0) < MAX_UNIT_LEVEL
        ]
        if target_hits:
            lowest = min(levels.get(tid, 0) for tid in target_hits)
            return (0, -len(target_hits), lowest, cost, slot_id)
        team = select_battle_team(levels, target_ids, kind, hero_powers)
        team_hits = [
            tid
            for tid in increments
            if tid in team and levels.get(tid, 0) < MAX_UNIT_LEVEL
        ]
        if team_hits:
            lowest = min(levels.get(tid, 0) for tid in team_hits)
            return (2, -len(team_hits), lowest, cost, slot_id)
        if len(levels) < TEAM_SIZE and any(
            levels.get(tid, 0) < MAX_UNIT_LEVEL for tid in increments
        ):
            return (2, 0, 0, cost, slot_id)
        return None
    if _reward_is_random_unit(slot, kind):
        if _needs_more_shopping(levels, target_ids, kind, hero_powers):
            return (1, 0, 0, cost, slot_id)
        return None
    return None


def _apply_buy_response(
    response: dict[str, Any], levels: dict[int, int], kind: str = "titan"
) -> None:
    """``shopBuy`` 応答に含まれる獲得フラグメントをローカルレベルに反映する。"""
    key = "invasionFragmentHero" if kind == "hero" else "invasionFragmentTitan"
    increments = response.get(key)
    if isinstance(increments, dict):
        for unit_id, amount in _parse_int_id_map(increments).items():
            if amount <= 0:
                continue
            updated_level = max(0, levels.get(unit_id, 0) + amount)
            levels[unit_id] = min(MAX_UNIT_LEVEL, updated_level)
    fragments = response.get("fragments")
    if isinstance(fragments, dict):
        updated = extract_unit_levels({"fragments": fragments}, kind)
        for unit_id, level in updated.items():
            levels[unit_id] = min(MAX_UNIT_LEVEL, level)


def _merge_battle_reward(result: InvasionResult, reward: Any) -> None:
    """``invasion_bossEnd`` の reward dict を集計し、ストールコイン獲得を記録する。"""
    if not isinstance(reward, dict):
        return
    merge_reward_entries(result.rewards, reward)
    coin = reward.get("coin")
    if isinstance(coin, dict):
        for key in (str(EVENT_COIN_ID), EVENT_COIN_ID):
            if key in coin:
                result.coins_earned += safe_int(coin[key])
                break


def _run_emblem_step(
    client: HWClient, result: InvasionResult, prefix: str
) -> None:
    """エンブレム候補があれば 1 つ選ぶ。"""
    if _cancel_requested():
        raise InvasionInterruptedError("interrupted by user")
    roll_response = _success_response(
        client, ApiAction.INVASION_ROLL_EMBLEMS, {}, max_retries=0
    )
    emblem_ids = roll_response.get("emblemIds")
    if not isinstance(emblem_ids, list):
        raise InvasionReadError(
            "invasion_rollEmblems returned unexpected response (invalid 'emblemIds')"
        )
    if not emblem_ids:
        return
    emblem_id = safe_int(emblem_ids[0], 0)
    if emblem_id <= 0:
        raise InvasionReadError(
            "invasion_rollEmblems returned unexpected response (invalid emblem id)"
        )
    if _cancel_requested():
        raise InvasionInterruptedError("interrupted by user")
    res = _send(
        client,
        ApiAction.INVASION_SELECT_EMBLEM,
        {"emblemId": emblem_id},
        max_retries=0,
    )
    raise_if_unexpected(res, "invasion_selectEmblem", InvasionReadError)
    if not res.is_success:
        raise InvasionReadError(
            f"invasion_selectEmblem failed ({response_error_name(res)})"
        )
    detail = res.detail
    select_response = detail.get("response") if isinstance(detail, dict) else None
    if isinstance(select_response, dict) and select_response.get("error"):
        reason = (
            select_response.get("reason")
            or select_response.get("description")
            or response_error_name(res)
            or "error"
        )
        raise InvasionReadError(f"invasion_selectEmblem failed ({reason})")
    result.emblems_selected.append(emblem_id)
    print(
        f"{Emojis.INFO}{prefix}Selected emblem: {emblem_id}",
        flush=True,
    )


def run_shop_phase(
    client: HWClient,
    info: dict[str, Any],
    result: InvasionResult,
    prefix: str,
    target_ids: tuple[int, ...] = TARGET_TITAN_IDS,
    *,
    kind: str = "titan",
    shop_id: int | None = None,
    hero_powers: dict[int, int] | None = None,
) -> dict[str, Any]:
    """ストールショップで購入・更新を行い、最新の ``invasion_getInfo`` を返す。"""
    if shop_id is None:
        raise InvasionReadError("invasion shop id is required")
    if _cancel_requested():
        raise InvasionInterruptedError("interrupted by user")
    try:
        coin = fetch_event_coin_balance(client)
    except InvasionReadError as exc:
        raise InvasionReadError(
            f"Failed to fetch stall coin balance from inventoryGet: {exc}"
        ) from exc
    result.coin_balance = coin
    levels = extract_unit_levels(info, kind)
    effective_shop_id = shop_id
    if _needs_more_shopping(levels, target_ids, kind, hero_powers):
        try:
            slots = _parse_slots(fetch_shop(client, effective_shop_id))
        except InvasionReadError as exc:
            print(f"{Emojis.WARNING}{prefix}Failed to fetch invasion shop: {exc}", flush=True)
            return fetch_invasion_info(client)
        refreshes = 0
        while True:
            if _cancel_requested():
                raise InvasionInterruptedError("interrupted by user")
            # 買えるめぼしい枠を優先度順に購入する。
            while True:
                if _cancel_requested():
                    raise InvasionInterruptedError("interrupted by user")
                candidates: list[tuple[tuple[int, int, int, int, int], int, int]] = []
                for slot_id, slot in slots.items():
                    key = _desired_slot_key(
                        slot_id, slot, levels, target_ids, kind, hero_powers
                    )
                    if key is None:
                        continue
                    cost = _slot_cost(slot)
                    if cost is None or cost > coin:
                        continue
                    candidates.append((key, slot_id, cost))
                if not candidates:
                    break
                _, slot_id, cost = min(candidates)
                slot = slots[slot_id]
                if _cancel_requested():
                    raise InvasionInterruptedError("interrupted by user")
                res = _send(
                    client,
                    ApiAction.SHOP_BUY,
                    {
                        "shopId": effective_shop_id,
                        "slot": slot_id,
                        "cost": slot.get("cost"),
                        "reward": {},
                    },
                    max_retries=0,
                )
                raise_if_unexpected(res, "shopBuy", InvasionReadError)
                if not res.is_success:
                    error_name = response_error_name(res)
                    if error_name == ErrorName.NOT_ENOUGH.value:
                        result.last_error = f"shopBuy failed ({error_name})"
                        print(
                            f"{Emojis.WARNING}{prefix}shopBuy slot {slot_id} "
                            f"failed ({error_name}); stopping purchases.",
                            flush=True,
                        )
                        coin = 0
                        result.coin_balance = 0
                        break
                    raise InvasionReadError(f"shopBuy failed ({error_name})")
                raw_detail = res.detail if isinstance(res.detail, dict) else {}
                raw_response = raw_detail.get("response")
                if isinstance(raw_response, dict) and raw_response.get("error"):
                    reason = str(
                        raw_response.get("reason")
                        or raw_response.get("description")
                        or response_error_name(res)
                        or "error"
                    )
                    if reason == ErrorName.NOT_ENOUGH.value:
                        result.last_error = f"shopBuy failed ({reason})"
                        print(
                            f"{Emojis.WARNING}{prefix}shopBuy slot {slot_id} "
                            f"failed ({reason}); stopping purchases.",
                            flush=True,
                        )
                        coin = 0
                        result.coin_balance = 0
                        break
                    raise InvasionReadError(f"shopBuy failed ({reason})")
                response = _response_from_detail(res.detail, "shopBuy")
                coin -= cost
                result.items_bought += 1
                result.coins_spent += cost
                result.coin_balance = coin
                _apply_buy_response(response, levels, kind)
                slot["bought"] = True
                print(
                    f"  Result: {prefix}{Emojis.SUCCESS}shopBuy slot {slot_id} "
                    f"(-{cost} coin, left {coin}).",
                    flush=True,
                )
            # 買えるめぼしい枠が無くなったら、まだ強化余地があり更新できる場合だけ更新する。
            if (
                refreshes < MAX_REFRESHES_PER_BATTLE
                and _needs_more_shopping(levels, target_ids, kind, hero_powers)
                and coin >= SHOP_REFRESH_COST + SHOP_MIN_SLOT_COST
            ):
                if _cancel_requested():
                    raise InvasionInterruptedError("interrupted by user")
                try:
                    refreshed = _success_response(
                        client,
                        ApiAction.SHOP_REFRESH,
                        {"shopId": effective_shop_id},
                        max_retries=0,
                    )
                except InvasionReadError as exc:
                    print(
                        f"{Emojis.WARNING}{prefix}shopRefresh failed: {exc}",
                        flush=True,
                    )
                    break
                # The server already consumed the refresh cost; account for it
                # before validating the returned slots.
                refreshes += 1
                coin -= SHOP_REFRESH_COST
                result.refreshes += 1
                result.coins_spent += SHOP_REFRESH_COST
                result.coin_balance = coin
                print(
                    f"  Result: {prefix}{Emojis.SUCCESS}shopRefresh "
                    f"(refresh {refreshes}/{MAX_REFRESHES_PER_BATTLE}, "
                    f"-{SHOP_REFRESH_COST} coin, left {coin}).",
                    flush=True,
                )
                try:
                    slots = _parse_slots(refreshed)
                except InvasionReadError as exc:
                    print(
                        f"{Emojis.WARNING}{prefix}shopRefresh failed: {exc}",
                        flush=True,
                    )
                    break
                continue
            break
    return fetch_invasion_info(client)


def _boss_start_args(
    chapter_id: int,
    boss_id: int,
    team: tuple[int, ...],
    kind: str = "titan",
) -> dict[str, Any]:
    args: dict[str, Any] = {
        "id": boss_id,
        "chapterId": chapter_id,
        "heroes": list(team),
        "favor": {},
    }
    if kind == "titan":
        args.update(
            {
                "firstSpiritElement": DEFAULT_FIRST_SPIRIT_ELEMENT,
                "firstSpiritSkills": {},
                "secondSpiritElement": DEFAULT_SECOND_SPIRIT_ELEMENT,
                "secondSpiritSkills": {},
            }
        )
    return args


def _is_last_boss(info: dict[str, Any], boss_id: int) -> bool:
    """``boss_id`` がチャプターの最後のボスか。"""
    payloads = _boss_actions(info)
    if not payloads:
        return False
    return safe_int(payloads[-1].get("id"), 0) == boss_id


def _surrender_chapter(
    client: HWClient, result: InvasionResult, prefix: str
) -> None:
    """``invasion_resetChapter`` で現在のチャプターをサレンダーする。"""
    if _cancel_requested():
        raise InvasionInterruptedError("interrupted by user")
    res = _send(
        client, ApiAction.INVASION_RESET_CHAPTER, {}, max_retries=0
    )
    raise_if_unexpected(res, "invasion_resetChapter", InvasionReadError)
    if not res.is_success:
        raise InvasionReadError(
            f"invasion_resetChapter failed ({response_error_name(res)})"
        )
    detail = res.detail
    response = detail.get("response") if isinstance(detail, dict) else None
    if isinstance(response, dict) and response.get("error"):
        reason = (
            response.get("reason")
            or response.get("description")
            or response_error_name(res)
            or "error"
        )
        raise InvasionReadError(f"invasion_resetChapter failed ({reason})")
    result.surrendered = True
    print(f"{Emojis.INFO}{prefix}Chapter surrendered (invasion_resetChapter).", flush=True)


def _progress_has_heroes(progress: Any) -> bool:
    if not isinstance(progress, list) or not progress:
        return False
    for entry in progress:
        if not isinstance(entry, dict):
            continue
        for side in ("attackers", "defenders"):
            side_data = entry.get(side)
            if not isinstance(side_data, dict):
                continue
            heroes = side_data.get("heroes")
            if isinstance(heroes, dict) and heroes:
                return True
            if isinstance(heroes, list) and heroes:
                return True
    return False


def _result_payload_from_estimate(est: Any) -> dict[str, Any]:
    """BattleEstimate から ``invasion_bossEnd`` の ``result`` を作る。"""
    payload: dict[str, Any] = {
        "win": bool(getattr(est, "win", False)),
        "stars": safe_int(getattr(est, "stars", 0), 0),
    }
    server_version = getattr(est, "server_version", None)
    if (
        isinstance(server_version, int)
        and not isinstance(server_version, bool)
        and server_version > 0
    ):
        payload["serverVersion"] = server_version
    else:
        progress = getattr(est, "progress", None)
        if isinstance(progress, list):
            for entry in progress:
                if isinstance(entry, dict):
                    value = entry.get("v")
                    if (
                        isinstance(value, int)
                        and not isinstance(value, bool)
                        and value > 0
                    ):
                        payload["serverVersion"] = value
                        break
    return payload


def _boss_end_error_info(res: Any) -> tuple[str, str, int | None]:
    """``invasion_bossEnd`` 応答からエラー種別・説明・serverVersion を取り出す。

    非成功応答（``res.is_success == False``）と成功枠内の
    ``response.error == True`` を共通に扱う。エラーが無ければ
    ``("", "", None)`` を返す。
    """
    detail_obj = res.detail if isinstance(res.detail, dict) else {}
    response_obj = detail_obj.get("response")
    if not isinstance(response_obj, dict):
        response_obj = {}
    success = bool(getattr(res, "is_success", False))
    if success and not response_obj.get("error"):
        return "", "", None
    raw_name = "" if success else response_error_name(res, "")
    error_kind = str(
        response_obj.get("reason")
        or detail_obj.get("reason")
        or (detail_obj.get("name") if not success else "")
        or raw_name
        or ""
    ).strip()
    description = str(
        response_obj.get("description")
        or detail_obj.get("description")
        or ""
    ).strip()
    if not description and not success:
        description = str(detail_obj.get("reason") or "").strip()
    raw_version = response_obj.get("serverVersion")
    server_version = (
        raw_version
        if isinstance(raw_version, int) and not isinstance(raw_version, bool)
        else None
    )
    return error_kind or raw_name or "error", description, server_version


def _end_boss_battle(
    client: HWClient,
    boss_id: int,
    est: Any,
    prefix: str,
    *,
    battle_delay: float = DEFAULT_BATTLE_DELAY_SECONDS,
    speed_limit_wait: float = DEFAULT_SPEED_LIMIT_WAIT_SECONDS,
    speed_limit_retries: int = MAX_SPEED_LIMIT_RETRIES,
) -> dict[str, Any]:
    """計算済みの progress/result を ``invasion_bossEnd`` に送る。

    ``battle_delay`` 秒待ってから結果を送り、ゲームクライアントのバトル時間に
    近づける。サーバーが速度検知（``NotAvailable`` + ``abnormal speed``）を返した
    場合は ``speed_limit_wait`` 秒待って同じ結果を再送する。
    """
    speed_limit_retries = max(0, int(speed_limit_retries))
    if _cancel_requested():
        raise InvasionInterruptedError("interrupted by user")
    progress = getattr(est, "progress", None)
    if not _progress_has_heroes(progress):
        diag = getattr(est, "diag", None)
        message = "battle engine returned empty progress (refusing to call invasion_bossEnd)"
        if diag:
            message += f": {diag}"
        raise InvasionReadError(message)
    args = {
        "id": boss_id,
        "result": _result_payload_from_estimate(est),
        "progress": progress,
    }
    if _cancel_requested():
        raise InvasionInterruptedError("interrupted by user")
    if battle_delay > 0:
        _interruptible_sleep(battle_delay)
    res: Any = None
    for attempt in range(speed_limit_retries + 1):
        if _cancel_requested():
            raise InvasionInterruptedError("interrupted by user")
        res = _send(client, ApiAction.INVASION_BOSS_END, args, max_retries=0)
        raise_if_unexpected(res, "invasion_bossEnd", InvasionReadError)
        error_kind, description, server_version = _boss_end_error_info(res)
        if not error_kind:
            break
        if (
            error_kind == ErrorName.NOT_AVAILABLE.value
            and "abnormal speed" in description.lower()
        ):
            if attempt < speed_limit_retries:
                print(
                    f"{Emojis.WARNING}{prefix}Invasion speed limit detected; "
                    f"waiting {speed_limit_wait:g}s before retry "
                    f"({attempt + 1}/{speed_limit_retries}).",
                    flush=True,
                )
                if speed_limit_wait > 0:
                    _interruptible_sleep(speed_limit_wait)
                continue
            raise InvasionSpeedLimitError(
                "invasion_bossEnd failed (NotAvailable: abnormal speed limit; "
                f"wait and retry with --battle-delay): {description}"
            )
        detail = (
            f"{error_kind}: {description}"
            if description and description != error_kind
            else error_kind
        )
        if server_version is not None:
            detail = f"{detail} (serverVersion {server_version})"
        raise InvasionReadError(f"invasion_bossEnd failed ({detail})")
    response = _response_from_detail(res.detail, "invasion_bossEnd")
    result_emoji = (
        Emojis.VICTORY if bool(getattr(est, "win", False)) else Emojis.WARNING
    )
    print(
        f"  Result: {prefix}{result_emoji}boss {boss_id} "
        f"win={bool(getattr(est, 'win', False))} stars={safe_int(getattr(est, 'stars', 0), 0)}.",
        flush=True,
    )
    return response


def _register_engine_header_listener(client: HWClient, engine: Any) -> None:
    """認証リフレッシュ時に engine.headers も更新する listener を登録する。"""
    updater = getattr(engine, "update_headers", None)
    if not callable(updater):
        return
    listeners = getattr(client, "_invasion_engine_header_listeners", None)
    if not isinstance(listeners, list):
        listeners = []
        setattr(client, "_invasion_engine_header_listeners", listeners)
    listeners.append(updater)


def build_invasion_engine(
    headers: dict[str, str],
    *,
    engine_mode: str = "hybrid",
    auth_server_url: str = DEFAULT_AUTH_SERVER_URL,
    account_alias: str | None = None,
    client: HWClient | None = None,
) -> Any:
    """Invasion のバトル計算エンジンを返す（hybrid は userscript ブリッジ）。"""
    from hw_genie.battle.engine import PlaywrightBattleEngine, get_default_engine

    if engine_mode == "playwright":
        engine = PlaywrightBattleEngine(headers=dict(headers))
        if client is not None:
            _register_engine_header_listener(client, engine)
        return engine
    user_id = str(get_header(headers, "x-auth-user-id") or "")
    if not user_id:
        try:
            from hw_genie.core.session_manager import SessionManager

            data = SessionManager.load(account_alias or "")
            player = data.get("player") if isinstance(data, dict) else None
            if isinstance(player, dict):
                user_id = str(player.get("id") or player.get("userId") or "")
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Invasion user_id fallback session load failed for %s: %s",
                account_alias,
                exc,
            )
            user_id = ""
    return get_default_engine(
        mode="hybrid",
        auth_server_url=auth_server_url,
        user_id=user_id,
    )


def _is_bridge_timeout_error(exc: BaseException) -> bool:
    """userscript bridge の job 待ちタイムアウト/queue stall か。"""
    try:
        from hw_genie.battle.engine import BridgeTimeoutError

        if isinstance(exc, BridgeTimeoutError):
            return True
    except Exception:  # noqa: BLE001
        pass
    lowered = str(exc).lower()
    return (
        "job queue stalled" in lowered
        or "userscript did not finish battle within" in lowered
    )


def _event_inactive(info: dict[str, Any]) -> bool:
    """イベント終了後の空状態か。

    イベント自体は開催中でも、まだチャプター未エントリーだと actions が空で
    fragments も空・activeChapterId=0 になる。その場合は ``id`` が残るため
    開催中と判定し、再エントリーで開始できるようにする。
    """
    if safe_int(info.get("id"), 0) > 0:
        return False
    return (
        not _boss_actions(info)
        and not info.get("fragments")
        and safe_int(info.get("activeChapterId"), 0) == 0
        and not info.get("finishedChapters")
    )


def _run_invasion_impl(
    client: HWClient,
    result: InvasionResult,
    *,
    dry_run: bool = False,
    chapter_id: int | None = None,
    engine: Any | None = None,
    account_alias: str | None = None,
    target_titan_ids: tuple[int, ...] = TARGET_TITAN_IDS,
    stop_before_last: bool = False,
    surrender_before_last: bool = False,
    max_wins: int | None = None,
    battle_delay: float = DEFAULT_BATTLE_DELAY_SECONDS,
    speed_limit_wait: float = DEFAULT_SPEED_LIMIT_WAIT_SECONDS,
    speed_limit_retries: int = MAX_SPEED_LIMIT_RETRIES,
) -> InvasionResult:
    """Internal implementation for :func:`run_invasion`."""
    prefix = f"[{account_alias}] " if account_alias else ""

    print(f"\n{Emojis.STEP}{prefix}--- Fetching Invasion state ---", flush=True)
    try:
        info = fetch_invasion_info(client)
    except InvasionReadError as exc:
        print(f"{Emojis.ERROR}{prefix}Error: Failed to fetch Invasion state. {exc}", flush=True)
        result.error = str(exc)
        return result
    if _cancel_requested():
        result.interrupted = True
        print(f"{Emojis.WARNING}{prefix}Interrupted by user.", flush=True)
        return result

    if _event_inactive(info):
        result.error = "Invasion event is not active"
        print(f"{Emojis.ERROR}{prefix}Error: {result.error}", flush=True)
        return result

    try:
        resolved_chapter = resolve_chapter_id(info, chapter_id)
    except InvasionReadError as exc:
        result.error = str(exc)
        print(f"{Emojis.ERROR}{prefix}Error: {result.error}", flush=True)
        return result
    result.chapter_id = resolved_chapter
    active_chapter = safe_int(info.get("activeChapterId"), 0)
    already_complete = _chapter_already_complete(info, resolved_chapter)
    if dry_run:
        if already_complete:
            kind = detect_invasion_kind(info)
            result.already_complete = True
            result.chapter_completed = True
            result.battle_kind = kind
            if kind is not None:
                result.fragments = extract_unit_levels(info, kind)
            print(f"{Emojis.INFO}{prefix}Chapter is already complete.", flush=True)
            print(f"{Emojis.INFO}{prefix}Dry-run: no Invasion operations executed.", flush=True)
            return result
        if _lives(info) <= 0:
            result.lives_exhausted = True
            result.error = "no lives left"
            print(f"{Emojis.WARNING}{prefix}No lives left; cannot continue.", flush=True)
            print(f"{Emojis.INFO}{prefix}Dry-run: no Invasion operations executed.", flush=True)
            return result
        if active_chapter != resolved_chapter:
            result.last_error = f"dry-run: would set active chapter to {resolved_chapter}"
            print(
                f"{Emojis.INFO}{prefix}Dry-run: would set active chapter to {resolved_chapter}.",
                flush=True,
            )
            print(f"{Emojis.INFO}{prefix}Dry-run: no Invasion operations executed.", flush=True)
            return result
        kind = detect_invasion_kind(info)
        shop_hint: int | None = None
        if kind is None:
            try:
                shop_hint, kind = resolve_invasion_shop(client)
            except InvasionReadError as exc:
                print(
                    f"{Emojis.WARNING}{prefix}Could not detect Invasion shop yet: {exc}",
                    flush=True,
                )
        print(
            f"{Emojis.INFO}{prefix}Chapter: active={active_chapter} target={resolved_chapter} "
            f"kind={kind or '-'} | lives={_lives(info)} | "
            f"boss={_next_boss_id(info) or '-'}",
            flush=True,
        )
        if kind is None:
            result.error = "could not detect Invasion battle kind (hero/titan)"
            print(f"{Emojis.ERROR}{prefix}Error: {result.error}", flush=True)
            return result
        result.battle_kind = kind
        shop_id = shop_hint
        if shop_id is None:
            try:
                shop_id, _ = resolve_invasion_shop(client, kind)
            except InvasionReadError as exc:
                result.error = str(exc)
                result.failed += 1
                print(f"{Emojis.ERROR}{prefix}Error: {result.error}", flush=True)
                return result
        result.shop_id = shop_id
        hero_powers: dict[int, int] | None = None
        if kind == "hero":
            try:
                hero_powers = fetch_hero_powers(client)
            except InvasionReadError as exc:
                result.error = f"failed to fetch hero roster: {exc}"
                result.failed += 1
                print(f"{Emojis.ERROR}{prefix}Error: {result.error}", flush=True)
                return result
        levels = extract_unit_levels(info, kind)
        result.fragments = levels
        result.team = select_battle_team(
            levels, target_titan_ids, kind, hero_powers
        )
        try:
            coin = _parse_event_coin_balance(
                _success_response(client, ApiAction.INVENTORY_GET)
            )
        except InvasionReadError as exc:
            result.error = str(exc)
            result.failed += 1
            print(f"{Emojis.ERROR}{prefix}Error: {result.error}", flush=True)
            return result
        result.coin_balance = coin
        slots: dict[int, dict[str, Any]] = {}
        try:
            slots = _parse_slots(fetch_shop(client, shop_id))
        except InvasionReadError as exc:
            print(f"{Emojis.WARNING}{prefix}shopGet failed: {exc}", flush=True)
        desired = [
            slot_id
            for slot_id, slot in slots.items()
            if _desired_slot_key(
                slot_id, slot, levels, target_titan_ids, kind, hero_powers
            )
            is not None
        ]
        team_text = _format_team_ids(result.team) if result.team else "-"
        fragments_text = _format_fragment_levels(levels)
        print(
            f"{Emojis.INFO}{prefix}Fragments: {fragments_text} | team: {team_text} | "
            f"shop: {shop_id} | "
            f"stall coins: {coin} | "
            f"desired shop slots: {desired or 'none'}",
            flush=True,
        )
        print(f"{Emojis.INFO}{prefix}Dry-run: no Invasion operations executed.", flush=True)
        return result

    kind = detect_invasion_kind(info)
    if already_complete:
        result.already_complete = True
        result.chapter_completed = True
        result.battle_kind = kind
        if kind is not None:
            result.fragments = extract_unit_levels(info, kind)
        print(f"{Emojis.INFO}{prefix}Chapter is already complete.", flush=True)
        return result

    if _lives(info) <= 0:
        result.lives_exhausted = True
        result.error = "no lives left"
        print(f"{Emojis.ERROR}{prefix}Error: {result.error}", flush=True)
        return result

    if engine is None:
        result.error = "battle engine is required (use --engine hybrid or --engine playwright)"
        result.failed += 1
        print(f"{Emojis.ERROR}{prefix}Error: {result.error}", flush=True)
        return result

    # 章が違う場合だけ切り替える。同一章の進行中状態は再開する。
    if active_chapter != resolved_chapter:
        if _cancel_requested():
            result.interrupted = True
            print(f"{Emojis.WARNING}{prefix}Interrupted by user.", flush=True)
            return result
        try:
            set_response = _success_response(
                client,
                ApiAction.INVASION_SET_ACTIVE_CHAPTER,
                {"chapterId": resolved_chapter},
                max_retries=0,
            )
            invasion_data = set_response.get("invasion")
            if isinstance(invasion_data, dict):
                print(
                    f"{Emojis.INFO}{prefix}Active chapter set to {resolved_chapter}.",
                    flush=True,
                )
            info = fetch_invasion_info(client)
        except InvasionReadError as exc:
            print(f"{Emojis.ERROR}{prefix}Error: Failed to switch chapter. {exc}", flush=True)
            result.error = str(exc)
            return result
        kind = detect_invasion_kind(info)

    if _chapter_already_complete(info, resolved_chapter):
        result.already_complete = True
        result.chapter_completed = True
        result.battle_kind = kind
        if kind is not None:
            result.fragments = extract_unit_levels(info, kind)
        print(f"{Emojis.INFO}{prefix}Chapter is already complete.", flush=True)
        return result

    try:
        shop_id, shop_kind = resolve_invasion_shop(client, kind)
    except InvasionReadError as exc:
        result.error = str(exc)
        print(f"{Emojis.ERROR}{prefix}Error: {result.error}", flush=True)
        return result
    if kind is None:
        kind = shop_kind
    if kind is None:
        result.error = "could not detect Invasion battle kind (hero/titan)"
        print(f"{Emojis.ERROR}{prefix}Error: {result.error}", flush=True)
        return result
    result.battle_kind = kind
    result.shop_id = shop_id

    hero_powers = None
    if kind == "hero":
        try:
            hero_powers = fetch_hero_powers(client)
        except InvasionReadError as exc:
            result.error = f"failed to fetch hero roster: {exc}"
            result.failed += 1
            print(f"{Emojis.ERROR}{prefix}Error: {result.error}", flush=True)
            return result

    config_getter = (
        INVASION_TITAN_CONFIG_GETTER
        if kind == "titan"
        else INVASION_HERO_CONFIG_GETTER
    )
    if hasattr(engine, "config_getter"):
        setattr(engine, "config_getter", config_getter)

    max_iterations = _max_battle_iterations(info)
    loss_streak_boss_id: int | None = None
    loss_streak = 0
    for iteration in range(1, max_iterations + 1):
        if _cancel_requested():
            result.interrupted = True
            print(f"{Emojis.WARNING}{prefix}Interrupted by user.", flush=True)
            return result
        if _lives(info) <= 0:
            result.lives_exhausted = True
            result.error = "no lives left"
            print(f"{Emojis.ERROR}{prefix}Error: {result.error}", flush=True)
            return result
        boss = next_available_boss(info)
        if boss is None:
            if _chapter_already_complete(info, resolved_chapter):
                result.chapter_completed = True
                result.fragments = extract_unit_levels(info, kind)
                print(f"\n{Emojis.FINISH}{prefix}Invasion chapter {resolved_chapter} complete.", flush=True)
                return result
            result.error = "no available boss found"
            print(f"{Emojis.ERROR}{prefix}Error: {result.error}", flush=True)
            return result
        boss_id = safe_int(boss.get("id"), 0)
        if boss_id <= 0:
            result.error = "invalid boss id in invasion_getInfo"
            print(f"{Emojis.ERROR}{prefix}Error: {result.error}", flush=True)
            return result
        if loss_streak_boss_id != boss_id:
            loss_streak_boss_id = boss_id
            loss_streak = 0
        if (stop_before_last or surrender_before_last) and _is_last_boss(info, boss_id):
            result.stopped_before_last = True
            result.fragments = extract_unit_levels(info, kind)
            print(
                f"{Emojis.INFO}{prefix}Stopping before last boss {boss_id}.",
                flush=True,
            )
            if surrender_before_last:
                try:
                    _surrender_chapter(client, result, prefix)
                except InvasionInterruptedError:
                    result.interrupted = True
                    print(f"{Emojis.WARNING}{prefix}Interrupted by user.", flush=True)
                except InvasionReadError as exc:
                    result.last_error = str(exc)
                    result.failed += 1
                    print(f"{Emojis.ERROR}{prefix}Error: {exc}", flush=True)
            return result
        print(
            f"\n{Emojis.STEP}{prefix}Boss {iteration}: id={boss_id} "
            f"level={boss.get('level')} lives={_lives(info)} kind={kind}",
            flush=True,
        )
        if _cancel_requested():
            result.interrupted = True
            print(f"{Emojis.WARNING}{prefix}Interrupted by user.", flush=True)
            return result
        try:
            _run_emblem_step(client, result, prefix)
            info = run_shop_phase(
                client,
                info,
                result,
                prefix,
                target_titan_ids,
                kind=kind,
                shop_id=shop_id,
                hero_powers=hero_powers,
            )
        except InvasionInterruptedError:
            result.interrupted = True
            print(f"{Emojis.WARNING}{prefix}Interrupted by user.", flush=True)
            return result
        except InvasionReadError as exc:
            result.last_error = str(exc)
            result.failed += 1
            print(f"{Emojis.ERROR}{prefix}Error: {exc}", flush=True)
            return result

        levels = extract_unit_levels(info, kind)
        result.fragments = levels
        team = select_battle_team(levels, target_titan_ids, kind, hero_powers)
        if not team:
            unit_label = "heroes" if kind == "hero" else "titans"
            result.insufficient_units = True
            result.last_error = (
                f"need {TEAM_SIZE} unlocked {unit_label} (have {len(levels)})"
            )
            result.failed += 1
            print(f"{Emojis.ERROR}{prefix}Error: {result.last_error}", flush=True)
            return result
        result.team = team

        if _cancel_requested():
            result.interrupted = True
            print(f"{Emojis.WARNING}{prefix}Interrupted by user.", flush=True)
            return result
        try:
            start_response = _success_response(
                client,
                ApiAction.INVASION_BOSS_START,
                _boss_start_args(resolved_chapter, boss_id, team, kind),
                max_retries=0,
            )
        except InvasionReadError as exc:
            result.last_error = str(exc)
            result.failed += 1
            print(f"{Emojis.ERROR}{prefix}bossStart failed: {exc}", flush=True)
            return result
        result.battles_attempted += 1
        team_text = _format_team_ids(team)
        print(
            f"  Result: {prefix}{Emojis.START}bossStart id={boss_id} "
            f"team={team_text} kind={kind}.",
            flush=True,
        )
        if not start_response.get("type"):
            result.last_error = "invasion_bossStart returned unexpected battle payload"
            result.failed += 1
            print(f"{Emojis.ERROR}{prefix}Error: {result.last_error}", flush=True)
            return result
        if _cancel_requested():
            result.interrupted = True
            print(f"{Emojis.WARNING}{prefix}Interrupted by user.", flush=True)
            return result
        calc_attempt = 0
        while True:
            try:
                est = engine.calc(start_response)
                break
            except KeyboardInterrupt:
                raise
            except InterruptedError:
                result.interrupted = True
                print(f"{Emojis.WARNING}{prefix}Interrupted by user.", flush=True)
                return result
            except Exception as exc:  # noqa: BLE001
                if (
                    _is_bridge_timeout_error(exc)
                    and calc_attempt < MAX_BRIDGE_CALC_RETRIES
                ):
                    calc_attempt += 1
                    print(
                        f"{Emojis.WARNING}{prefix}Userscript battle job stalled; "
                        f"waiting {BRIDGE_CALC_RETRY_WAIT_SECONDS:g}s before retry "
                        f"({calc_attempt}/{MAX_BRIDGE_CALC_RETRIES}). "
                        "Keep a game tab visible.",
                        flush=True,
                    )
                    try:
                        _interruptible_sleep(BRIDGE_CALC_RETRY_WAIT_SECONDS)
                    except InvasionInterruptedError:
                        result.interrupted = True
                        print(f"{Emojis.WARNING}{prefix}Interrupted by user.", flush=True)
                        return result
                    continue
                result.last_error = f"battle simulation failed: {exc}"
                result.failed += 1
                print(f"{Emojis.ERROR}{prefix}Error: {result.last_error}", flush=True)
                return result
        try:
            end_response = _end_boss_battle(
                client,
                boss_id,
                est,
                prefix,
                battle_delay=battle_delay,
                speed_limit_wait=speed_limit_wait,
                speed_limit_retries=speed_limit_retries,
            )
        except InvasionInterruptedError:
            result.interrupted = True
            print(f"{Emojis.WARNING}{prefix}Interrupted by user.", flush=True)
            return result
        except InvasionSpeedLimitError as exc:
            result.last_error = str(exc)
            result.failed += 1
            result.speed_limited = True
            print(f"{Emojis.ERROR}{prefix}{exc}", flush=True)
            return result
        except InvasionReadError as exc:
            result.last_error = str(exc)
            result.failed += 1
            print(f"{Emojis.ERROR}{prefix}{exc}", flush=True)
            return result
        if not getattr(est, "win", False):
            result.losses += 1
            print(
                f"{Emojis.WARNING}{prefix}Simulated loss against boss {boss_id} "
                f"(stars={safe_int(getattr(est, 'stars', 0), 0)}).",
                flush=True,
            )
        _merge_battle_reward(result, end_response.get("reward"))
        if bool(getattr(est, "win", False)):
            result.bosses_won += 1
            loss_streak = 0
            print(
                f"{Emojis.SUCCESS}{prefix}Boss {boss_id} defeated "
                f"(wins this run: {result.bosses_won}).",
                flush=True,
            )
        try:
            info = fetch_invasion_info(client)
        except InvasionReadError as exc:
            result.last_error = str(exc)
            result.failed += 1
            print(f"{Emojis.ERROR}{prefix}Error: {exc}", flush=True)
            return result
        if bool(getattr(est, "win", False)):
            if max_wins is not None and result.bosses_won >= max_wins:
                result.reached_max_wins = True
                if _chapter_already_complete(info, resolved_chapter):
                    result.chapter_completed = True
                result.fragments = extract_unit_levels(info, kind)
                print(
                    f"\n{Emojis.FINISH}{prefix}Reached win target "
                    f"({result.bosses_won}) for this run.",
                    flush=True,
                )
                return result
        else:
            # 敗北後は同じボスへ再挑戦する。ライフ切れなら次周回先頭で停止する。
            if _lives(info) <= 0:
                result.lives_exhausted = True
                result.error = f"lost boss {boss_id} and no lives left"
                print(f"{Emojis.ERROR}{prefix}Error: {result.error}", flush=True)
                return result
            loss_streak += 1
            if loss_streak >= MAX_LOSSES_PER_BOSS:
                result.boss_stalled = True
                result.error = (
                    f"lost boss {boss_id} {loss_streak} times in a row; "
                    "re-enter chapter to continue"
                )
                print(f"{Emojis.WARNING}{prefix}{result.error}", flush=True)
                return result
        if next_available_boss(info) is None and _chapter_already_complete(
            info, resolved_chapter
        ):
            result.chapter_completed = True
            result.fragments = extract_unit_levels(info, kind)
            print(f"\n{Emojis.FINISH}{prefix}Invasion chapter {resolved_chapter} complete.", flush=True)
            return result

    result.error = f"battle iteration limit exceeded ({max_iterations})"
    print(f"{Emojis.ERROR}{prefix}Error: {result.error}", flush=True)
    return result



def run_invasion(
    client: HWClient,
    *,
    dry_run: bool = False,
    chapter_id: int | None = None,
    engine: Any | None = None,
    account_alias: str | None = None,
    target_titan_ids: tuple[int, ...] = TARGET_TITAN_IDS,
    stop_before_last: bool = False,
    surrender_before_last: bool = False,
    max_wins: int | None = None,
    battle_delay: float = DEFAULT_BATTLE_DELAY_SECONDS,
    speed_limit_wait: float = DEFAULT_SPEED_LIMIT_WAIT_SECONDS,
    speed_limit_retries: int = MAX_SPEED_LIMIT_RETRIES,
) -> InvasionResult:
    """Invasion のチャプターを 1 セット自動実行する。

    Titan / Hero のどちらのイベントかは ``invasion_getInfo.fragments`` の ID 帯
    から判定する。Hero イベントでは ``heroGetAll`` の power が高い英雄を優先して
    編成し、ショップでも高 power 英雄のフラグメントを優先購入する。

    Args:
        client: 認証済み API クライアント。
        dry_run: 読み取りのみ。状態を変更する RPC とバトル計算は行わない。
        chapter_id: 対象チャプター ID（None なら active / イベント ID から自動解決。
            解決できない場合は ``--chapter-id`` の指定を促して失敗）。
        engine: ``BattleEstimate`` を返すバトル計算エンジン。dry-run では不要。
        account_alias: ログ用のアカウント別名。
        target_titan_ids: Titan イベントで優先するチタン ID。
        stop_before_last: 最終ボスに挑戦せず停止する。
        surrender_before_last: 最終ボス手前で停止し ``invasion_resetChapter`` を送る。
        max_wins: この呼び出しで停止する勝利数上限（None は章完了/ライフ切れまで）。
        battle_delay: ボス結果送信前の待機秒数（速度検知対策）。
        speed_limit_wait: 速度検知時の再送前待機秒数。
        speed_limit_retries: 速度検知時の最大再送回数。
    """
    prefix = f"[{account_alias}] " if account_alias else ""
    result = InvasionResult(
        chapter_id=chapter_id or 0, dry_run=dry_run, max_wins=max_wins
    )
    if max_wins is not None and int(max_wins) <= 0:
        result.error = "max_wins must be positive"
        result.failed += 1
        print(f"{Emojis.ERROR}{prefix}Error: {result.error}", flush=True)
        return result
    try:
        return _run_invasion_impl(
            client,
            result,
            dry_run=dry_run,
            chapter_id=chapter_id,
            engine=engine,
            account_alias=account_alias,
            target_titan_ids=target_titan_ids,
            stop_before_last=stop_before_last,
            surrender_before_last=surrender_before_last,
            max_wins=max_wins,
            battle_delay=battle_delay,
            speed_limit_wait=speed_limit_wait,
            speed_limit_retries=speed_limit_retries,
        )
    except (InvasionInterruptedError, KeyboardInterrupt):
        _print_interrupted(prefix)
        result.interrupted = True
        return result


def _reenter_invasion_chapter(
    client: HWClient, chapter_id: int, prefix: str
) -> None:
    """``invasion_setActiveChapter`` で章を再エントリーし進行をリセットする。"""
    if _cancel_requested():
        raise InvasionInterruptedError("interrupted by user")
    print(
        f"{Emojis.INFO}{prefix}Re-entering chapter {chapter_id} "
        "(reset progress and recover lives).",
        flush=True,
    )
    set_response = _success_response(
        client,
        ApiAction.INVASION_SET_ACTIVE_CHAPTER,
        {"chapterId": chapter_id},
        max_retries=0,
    )
    invasion_data = set_response.get("invasion")
    if isinstance(invasion_data, dict):
        print(
            f"{Emojis.INFO}{prefix}Active chapter set to {chapter_id}.",
            flush=True,
        )


def _merge_farm_cycle(aggregate: InvasionResult, cycle: InvasionResult) -> None:
    """1 周回分の結果を集計結果へ加算する。"""
    aggregate.bosses_won += cycle.bosses_won
    aggregate.losses += cycle.losses
    aggregate.battles_attempted += cycle.battles_attempted
    aggregate.emblems_selected.extend(cycle.emblems_selected)
    aggregate.items_bought += cycle.items_bought
    aggregate.refreshes += cycle.refreshes
    aggregate.coins_spent += cycle.coins_spent
    aggregate.coins_earned += cycle.coins_earned
    if not (
        cycle.insufficient_units
        or cycle.speed_limited
        or cycle.boss_stalled
    ):
        aggregate.failed += cycle.failed
    if cycle.coin_balance is not None:
        aggregate.coin_balance = cycle.coin_balance
    if cycle.team:
        aggregate.team = cycle.team
    if cycle.fragments:
        aggregate.fragments = cycle.fragments
    if cycle.battle_kind:
        aggregate.battle_kind = cycle.battle_kind
    if cycle.shop_id is not None:
        aggregate.shop_id = cycle.shop_id
    for key, amount in cycle.rewards.items():
        aggregate.rewards[key] = aggregate.rewards.get(key, 0) + amount
    aggregate.already_complete = cycle.already_complete
    aggregate.chapter_completed = cycle.chapter_completed
    aggregate.lives_exhausted = cycle.lives_exhausted
    aggregate.insufficient_units = cycle.insufficient_units
    aggregate.speed_limited = cycle.speed_limited
    aggregate.boss_stalled = cycle.boss_stalled
    aggregate.interrupted = cycle.interrupted
    aggregate.stopped_before_last = cycle.stopped_before_last
    aggregate.surrendered = cycle.surrendered
    aggregate.reached_max_wins = cycle.reached_max_wins
    aggregate.last_error = cycle.last_error


def _run_invasion_farm_impl(
    client: HWClient,
    result: InvasionResult,
    *,
    dry_run: bool = False,
    chapter_id: int | None = None,
    engine: Any | None = None,
    account_alias: str | None = None,
    target_titan_ids: tuple[int, ...] = TARGET_TITAN_IDS,
    stop_before_last: bool = False,
    surrender_before_last: bool = False,
    max_wins: int | None = None,
    battle_delay: float = DEFAULT_BATTLE_DELAY_SECONDS,
    speed_limit_wait: float = DEFAULT_SPEED_LIMIT_WAIT_SECONDS,
    speed_limit_retries: int = MAX_SPEED_LIMIT_RETRIES,
) -> InvasionResult:
    """Internal implementation for :func:`run_invasion_farm`."""
    prefix = f"[{account_alias}] " if account_alias else ""
    if max_wins is not None and int(max_wins) <= 0:
        result.error = "max_wins must be positive"
        result.failed += 1
        print(f"{Emojis.ERROR}{prefix}Error: {result.error}", flush=True)
        return result
    try:
        target, quest_progress, target_source = resolve_farm_target(client, max_wins)
    except InvasionReadError as exc:
        result.error = str(exc)
        print(f"{Emojis.ERROR}{prefix}Error: {result.error}", flush=True)
        return result
    result.max_wins = target
    if target <= 0:
        result.reached_max_wins = True
        print(
            f"{Emojis.INFO}{prefix}Invasion win quest already complete "
            f"({quest_progress}/{DEFAULT_FARM_MAX_WINS}); nothing to farm.",
            flush=True,
        )
        return result
    if target_source == "quest":
        target_note = (
            f"quest progress {quest_progress}/{DEFAULT_FARM_MAX_WINS} -> "
            f"remaining {target}"
        )
    elif target_source == "option":
        target_note = "--max-wins"
    else:
        target_note = "quest progress unavailable; fallback"

    if dry_run:
        print(f"\n{Emojis.STEP}{prefix}--- Fetching Invasion state (farm dry-run) ---", flush=True)
        try:
            info = fetch_invasion_info(client)
        except InvasionReadError as exc:
            print(f"{Emojis.ERROR}{prefix}Error: Failed to fetch Invasion state. {exc}", flush=True)
            result.error = str(exc)
            return result
        if _cancel_requested():
            result.interrupted = True
            print(f"{Emojis.WARNING}{prefix}Interrupted by user.", flush=True)
            return result
        if _event_inactive(info):
            result.error = "Invasion event is not active"
            print(f"{Emojis.ERROR}{prefix}Error: {result.error}", flush=True)
            return result
        try:
            resolved_chapter = resolve_chapter_id(info, chapter_id)
        except InvasionReadError as exc:
            result.error = str(exc)
            print(f"{Emojis.ERROR}{prefix}Error: {result.error}", flush=True)
            return result
        result.chapter_id = resolved_chapter
        active_chapter = safe_int(info.get("activeChapterId"), 0)
        lives = _lives(info)
        already_complete = _chapter_already_complete(info, resolved_chapter)
        kind = detect_invasion_kind(info)
        print(
            f"{Emojis.INFO}{prefix}Chapter: active={active_chapter} target={resolved_chapter} "
            f"kind={kind or '-'} | lives={_lives(info)} | "
            f"boss={_next_boss_id(info) or '-'}",
            flush=True,
        )
        print(
            f"{Emojis.INFO}{prefix}Farm target: {target} win(s) "
            f"({target_note}; stop/surrender before last: "
            f"{stop_before_last or surrender_before_last}).",
            flush=True,
        )
        if active_chapter != resolved_chapter or already_complete or lives <= 0:
            result.dry_run_reentry = True
            result.already_complete = already_complete
            if already_complete:
                result.chapter_completed = True
            result.lives_exhausted = lives <= 0
            result.battle_kind = kind
            if kind is not None:
                result.fragments = extract_unit_levels(info, kind)
            if already_complete or lives > 0:
                result.last_error = (
                    f"dry-run: would re-enter chapter {resolved_chapter}"
                )
            print(
                f"{Emojis.INFO}{prefix}Dry-run: would re-enter chapter {resolved_chapter} "
                "(reset progress and recover lives).",
                flush=True,
            )
            print(f"{Emojis.INFO}{prefix}Dry-run: no Invasion operations executed.", flush=True)
            return result
        single = run_invasion(
            client,
            dry_run=True,
            chapter_id=resolved_chapter,
            engine=engine,
            account_alias=account_alias,
            target_titan_ids=target_titan_ids,
            stop_before_last=stop_before_last,
            surrender_before_last=surrender_before_last,
        )
        single.max_wins = target
        return single

    if engine is None:
        result.error = "battle engine is required (use --engine hybrid or --engine playwright)"
        result.failed += 1
        print(f"{Emojis.ERROR}{prefix}Error: {result.error}", flush=True)
        return result

    total_wins = 0
    cycles = 0
    consecutive_zero = 0
    speed_limit_retries_used = 0
    inner_speed_limit_retries_enabled = True
    reenter_next = False
    max_cycles = MAX_FARM_CYCLES
    print(
        f"\n{Emojis.STEP}{prefix}--- Invasion farm: target {target} win(s) "
        f"({target_note}) ---",
        flush=True,
    )

    while True:
        if _cancel_requested():
            result.interrupted = True
            print(f"{Emojis.WARNING}{prefix}Interrupted by user.", flush=True)
            return result
        if cycles >= max_cycles:
            result.error = f"farm cycle limit exceeded ({max_cycles})"
            print(f"{Emojis.ERROR}{prefix}Error: {result.error}", flush=True)
            return result
        try:
            info = fetch_invasion_info(client)
        except InvasionReadError as exc:
            print(f"{Emojis.ERROR}{prefix}Error: Failed to fetch Invasion state. {exc}", flush=True)
            result.error = str(exc)
            return result
        if _cancel_requested():
            result.interrupted = True
            print(f"{Emojis.WARNING}{prefix}Interrupted by user.", flush=True)
            return result
        if _event_inactive(info):
            result.error = "Invasion event is not active"
            print(f"{Emojis.ERROR}{prefix}Error: {result.error}", flush=True)
            return result
        try:
            resolved_chapter = resolve_chapter_id(info, chapter_id)
        except InvasionReadError as exc:
            result.error = str(exc)
            print(f"{Emojis.ERROR}{prefix}Error: {result.error}", flush=True)
            return result
        result.chapter_id = resolved_chapter
        active_chapter = safe_int(info.get("activeChapterId"), 0)
        lives = _lives(info)
        already_complete = _chapter_already_complete(info, resolved_chapter)
        need_reenter = (
            reenter_next
            or active_chapter != resolved_chapter
            or already_complete
            or lives <= 0
        )
        if need_reenter:
            try:
                _reenter_invasion_chapter(client, resolved_chapter, prefix)
            except InvasionInterruptedError:
                result.interrupted = True
                print(f"{Emojis.WARNING}{prefix}Interrupted by user.", flush=True)
                return result
            except InvasionReadError as exc:
                print(f"{Emojis.ERROR}{prefix}Error: Failed to re-enter chapter. {exc}", flush=True)
                result.error = str(exc)
                return result
            reenter_next = False

        remaining = target - total_wins
        cycle = run_invasion(
            client,
            dry_run=False,
            chapter_id=resolved_chapter,
            engine=engine,
            account_alias=account_alias,
            target_titan_ids=target_titan_ids,
            stop_before_last=stop_before_last,
            surrender_before_last=surrender_before_last,
            max_wins=remaining,
            battle_delay=battle_delay,
            speed_limit_wait=speed_limit_wait,
            speed_limit_retries=(
                speed_limit_retries if inner_speed_limit_retries_enabled else 0
            ),
        )
        if cycle.speed_limited:
            # run_invasion の max_wins により目標達成時は通常完了で返るため、
            # speed_limited は残り勝利数未満の結果だけを表す。
            _merge_farm_cycle(result, cycle)
            total_wins = result.bosses_won
            if cycle.bosses_won > 0:
                consecutive_zero = 0
            speed_limit_retries_used += 1
            if speed_limit_retries_used > MAX_FARM_SPEED_LIMIT_RETRIES:
                result.error = cycle.last_error or "invasion speed limit persisted"
                print(f"{Emojis.ERROR}{prefix}Error: {result.error}", flush=True)
                return result
            inner_speed_limit_retries_enabled = False
            battle_delay = max(
                battle_delay,
                min(
                    FARM_SPEED_LIMIT_MAX_DELAY,
                    battle_delay + FARM_SPEED_LIMIT_BACKOFF_STEP,
                ),
            )
            print(
                f"{Emojis.WARNING}{prefix}Speed limit still active; "
                f"waiting {speed_limit_wait:g}s then retrying same chapter "
                f"with battle_delay={battle_delay:g}s "
                f"({speed_limit_retries_used}/{MAX_FARM_SPEED_LIMIT_RETRIES}).",
                flush=True,
            )
            try:
                if speed_limit_wait > 0:
                    _interruptible_sleep(speed_limit_wait)
            except InvasionInterruptedError:
                result.interrupted = True
                print(f"{Emojis.WARNING}{prefix}Interrupted by user.", flush=True)
                return result
            reenter_next = False
            continue

        cycles += 1
        result.cycles = cycles
        _merge_farm_cycle(result, cycle)
        total_wins = result.bosses_won
        speed_limit_retries_used = 0
        inner_speed_limit_retries_enabled = True

        if cycle.is_failure and not (
            cycle.lives_exhausted
            or cycle.insufficient_units
            or cycle.boss_stalled
        ):
            result.error = cycle.error
            result.last_error = cycle.last_error
            print(
                f"{Emojis.ERROR}{prefix}Error: farm stopped: "
                f"{result.error or result.last_error or 'operation failed'}",
                flush=True,
            )
            return result

        if cycle.interrupted or _cancel_requested():
            result.interrupted = True
            if not cycle.interrupted:
                print(f"{Emojis.WARNING}{prefix}Interrupted by user.", flush=True)
            return result

        if total_wins >= target:
            result.reached_max_wins = True
            result.error = None
            result.last_error = None
            result.failed = 0
            print(
                f"\n{Emojis.FINISH}{prefix}Invasion farm complete: "
                f"{total_wins}/{target} win(s) in {cycles} cycle(s).",
                flush=True,
            )
            return result

        if not (
            cycle.chapter_completed
            or cycle.lives_exhausted
            or cycle.insufficient_units
            or cycle.boss_stalled
            or cycle.stopped_before_last
            or cycle.surrendered
        ):
            # Defensive guard: run_invasion's normal return states are all
            # covered above; a bare/unexpected result stops farming visibly.
            result.error = (
                cycle.error
                or cycle.last_error
                or "farm cycle stopped unexpectedly"
            )
            print(f"{Emojis.ERROR}{prefix}Error: {result.error}", flush=True)
            return result
        reenter_next = True

        if cycle.bosses_won == 0:
            consecutive_zero += 1
            if consecutive_zero >= MAX_FARM_ZERO_WIN_CYCLES:
                result.error = (
                    f"no boss wins in {consecutive_zero} consecutive farm cycles"
                )
                print(f"{Emojis.ERROR}{prefix}Error: {result.error}", flush=True)
                return result
        else:
            consecutive_zero = 0


def run_invasion_farm(
    client: HWClient,
    *,
    dry_run: bool = False,
    chapter_id: int | None = None,
    engine: Any | None = None,
    account_alias: str | None = None,
    target_titan_ids: tuple[int, ...] = TARGET_TITAN_IDS,
    stop_before_last: bool = False,
    surrender_before_last: bool = False,
    max_wins: int | None = None,
    battle_delay: float = DEFAULT_BATTLE_DELAY_SECONDS,
    speed_limit_wait: float = DEFAULT_SPEED_LIMIT_WAIT_SECONDS,
    speed_limit_retries: int = MAX_SPEED_LIMIT_RETRIES,
) -> InvasionResult:
    """章を再エントリーしながら目標勝利数まで Invasion を周回する。

    章完了・ライフ切れ・同じボスへの ``MAX_LOSSES_PER_BOSS`` 連敗・編成不能・
    最終ボス手前停止/サレンダーで 1 周回を終了し、まだ勝利数が足りなければ
    ``invasion_setActiveChapter`` で章を再エントリーして進行をリセット＆
    ライフを回復し、次の周回へ進む。目標勝利数は ``questGetAll`` の
    クエスト残り勝利数（明示 ``max_wins`` 優先）で、クエスト完了時は即終了、
    進捗を取得・パースできない場合のみ ``DEFAULT_FARM_MAX_WINS`` 勝に
    フォールバックする。
    """
    prefix = f"[{account_alias}] " if account_alias else ""
    result = InvasionResult(chapter_id=chapter_id or 0, dry_run=dry_run)
    try:
        return _run_invasion_farm_impl(
            client,
            result,
            dry_run=dry_run,
            chapter_id=chapter_id,
            engine=engine,
            account_alias=account_alias,
            target_titan_ids=target_titan_ids,
            stop_before_last=stop_before_last,
            surrender_before_last=surrender_before_last,
            max_wins=max_wins,
            battle_delay=battle_delay,
            speed_limit_wait=speed_limit_wait,
            speed_limit_retries=speed_limit_retries,
        )
    except (InvasionInterruptedError, KeyboardInterrupt):
        _print_interrupted(prefix)
        result.interrupted = True
        return result
