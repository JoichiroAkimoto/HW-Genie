"""Fats' Wish (Wheel of Fortune) の spin と Treasure of Fate の自動実行。

イベント API は ``wheelOfFortune_*``。状態確認では ``wheelOfFortune_getState``
と ``wheelOfFortune_getSuperPrizes`` を読み取り、実行時は以下を順に行う。

- 進行中の Treasure of Fate（``event.state == "choosing"``）があれば
  ``wheelOfFortune_chooseSuperGame``（``choice="blackBox"``）で最後まで進める。
- ``wheelTicketBalance``（Wish Coin）が残っているだけ ``wheelOfFortune_spin`` を
  呼ぶ。10 個以上残っていれば 10 個（``MAX_SPIN_COUNT``）ずつ、10 個未満なら
  1 個ずつ消費する（API が受理する spin 数は 1 と 10。2〜9 は ``NotAvailable``）。
- ``superGameTicketBalance``（Vault of Fate）が残っているだけ
  ``wheelOfFortune_startSuperGame`` を開始し、``choosing`` の間は
  ``chooseSuperGame`` を繰り返す。``superGameResult.type == "continued"`` は
  継続可能なので、最終結果（例: ``blackBox``）が出るまで選択する。

資源枯渇の ``NotEnough`` は正常停止として扱い、失敗にしない。
``quests`` 同梱は無視する（``questFarm`` しない）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from hw_genie.core.client import ApiAction, Emojis, HWClient, ResponseStatus

# 1 回の wheelOfFortune_spin で指定できる最大個数。
MAX_SPIN_COUNT = 10
# Treasure of Fate で選ぶ箱。仕様で固定。
SUPER_GAME_CHOICE = "blackBox"
# 資源不足による正常停止として扱う error_name 集合。
CLEAN_DEPLETION_ERRORS: frozenset[str] = frozenset({"NotEnough"})
# chooseSuperGame の暴走防止上限（通常は数回で idle になる）。
MAX_CHOOSE_CALLS = 100
# spin ループの暴走防止上限。
MAX_SPIN_REQUESTS = 1000
# superGameTicketBalance が減らない場合の暴走防止上限。
MAX_SUPER_GAMES = 1000

_VALID_EVENT_STATES: frozenset[str] = frozenset({"idle", "choosing"})


class FatsWishReadError(Exception):
    """Wheel of Fortune API の取得・パース失敗を表す（認証エラーは HWAuthError のまま）。"""


@dataclass
class FatsWishResult:
    """Fats' Wish の実行結果サマリ。"""

    spins: int = 0
    spin_requests: int = 0
    super_games: int = 0
    choose_calls: int = 0
    event_state: str | None = None
    total_spins: int | None = None
    wheel_ticket_balance: int | None = None
    super_game_ticket_balance: int | None = None
    super_game_result: dict[str, Any] | None = None
    super_prizes: list[dict[str, Any]] = field(default_factory=list)
    rewards: dict[str, int] = field(default_factory=dict)
    failed: int = 0
    error: str | None = None
    last_error: str | None = None

    @property
    def is_failure(self) -> bool:
        """コマンド全体を失敗（exit 1）とするべき結果か。"""
        return bool(self.error) or self.failed > 0


def _safe_int(value: Any, default: int = 0) -> int:
    """int 安全変換（失敗時は default）。bool は数値化しない。"""
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _response_from_detail(detail: Any, action: str) -> dict[str, Any]:
    """単一コールの ``res.detail`` から ``response`` dict を取り出す。"""
    if not isinstance(detail, dict):
        raise FatsWishReadError(f"{action} returned unexpected response (detail is not a dict)")
    response = detail.get("response")
    if not isinstance(response, dict):
        raise FatsWishReadError(f"{action} returned unexpected response (missing 'response' dict)")
    return response


def _error_name(res: Any) -> str:
    """HWResponse の error_name を取り出す（無ければ unknown）。"""
    name = getattr(res, "error_name", None)
    if name is None:
        return "unknown"
    value = getattr(name, "value", name)
    return str(value)


def _is_unexpected(res: Any) -> bool:
    """通信・パース失敗などの UNEXPECTED 応答か。"""
    return getattr(res, "status", None) == ResponseStatus.UNEXPECTED


def _raise_if_unexpected(res: Any, action: str) -> None:
    """UNEXPECTED は正常停止と混同せず FatsWishReadError で失敗させる。"""
    if _is_unexpected(res):
        raise FatsWishReadError(f"{action} failed ({_error_name(res)})")


def _send(
    client: HWClient,
    action: ApiAction,
    args: dict[str, Any] | None = None,
    *,
    max_retries: int | None = None,
) -> Any:
    """単一 RPC を送信し、レートリミットを待って応答を返す。"""
    payload = {"calls": [{"name": action, "args": args or {}, "ident": "body"}]}
    res = client.call(payload, max_retries=max_retries)
    client.sleep()
    return res


def _require_nonneg_int(value: Any, *, field_name: str, action: str) -> int:
    """必須の非負整数フィールドを検証して返す。"""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise FatsWishReadError(
            f"{action} returned unexpected response (invalid '{field_name}')"
        )
    return value


def _validate_balances(response: dict[str, Any], action: str) -> None:
    """応答に必須のチケット残高フィールドが正しい型で含まれるか検証する。"""
    for field_name in ("wheelTicketBalance", "superGameTicketBalance"):
        if field_name not in response:
            raise FatsWishReadError(
                f"{action} returned unexpected response (missing '{field_name}')"
            )
        _require_nonneg_int(
            response[field_name], field_name=field_name, action=action
        )


def _event_state(response: dict[str, Any]) -> str | None:
    event = response.get("event")
    if isinstance(event, dict) and isinstance(event.get("state"), str):
        return event["state"]
    return None


def _validate_event_state(response: dict[str, Any], action: str) -> str:
    """``event`` と ``event.state``（``idle`` / ``choosing``）を検証して返す。"""
    event = response.get("event")
    if not isinstance(event, dict):
        raise FatsWishReadError(
            f"{action} returned unexpected response (missing 'event' dict)"
        )
    state = _event_state(response)
    if state not in _VALID_EVENT_STATES:
        raise FatsWishReadError(
            f"{action} returned unexpected response (invalid 'event.state')"
        )
    if "totalSpins" in event and event.get("totalSpins") is not None:
        _require_nonneg_int(
            event.get("totalSpins"), field_name="event.totalSpins", action=action
        )
    return state


def _validate_reward(value: Any, *, action: str, field_name: str) -> None:
    """``{"<category>": {"<id>": <amount>}}`` 形式の報酬を検証する。"""
    if not isinstance(value, dict):
        raise FatsWishReadError(
            f"{action} returned unexpected response (invalid '{field_name}')"
        )
    for category, items in value.items():
        if not isinstance(category, str) or not isinstance(items, dict):
            raise FatsWishReadError(
                f"{action} returned unexpected response (invalid '{field_name}')"
            )
        for item_id, amount in items.items():
            if not isinstance(item_id, str):
                raise FatsWishReadError(
                    f"{action} returned unexpected response (invalid '{field_name}')"
                )
            if isinstance(amount, bool) or not isinstance(amount, (int, str)):
                raise FatsWishReadError(
                    f"{action} returned unexpected response (invalid '{field_name}')"
                )
            try:
                int(amount)
            except (TypeError, ValueError):
                raise FatsWishReadError(
                    f"{action} returned unexpected response (invalid '{field_name}')"
                ) from None


def _validate_super_result(
    response: dict[str, Any],
    action: str,
    *,
    required: bool,
) -> dict[str, Any] | None:
    """``superGameResult`` の型と ``type`` / ``receivedReward`` を検証する。"""
    super_result = response.get("superGameResult")
    if super_result is None:
        if required:
            raise FatsWishReadError(
                f"{action} returned unexpected response (missing 'superGameResult')"
            )
        return None
    if not isinstance(super_result, dict):
        raise FatsWishReadError(
            f"{action} returned unexpected response (invalid 'superGameResult')"
        )
    result_type = super_result.get("type")
    if not isinstance(result_type, str) or not result_type:
        raise FatsWishReadError(
            f"{action} returned unexpected response (invalid 'superGameResult.type')"
        )
    received = super_result.get("receivedReward")
    if received is not None:
        _validate_reward(
            received,
            action=action,
            field_name="superGameResult.receivedReward",
        )
    return super_result


def fetch_fats_wish_state(client: HWClient) -> dict[str, Any]:
    """``wheelOfFortune_getState`` を呼び、検証済みの ``response`` dict を返す。

    Raises:
        HWAuthError: 認証エラー（握りつぶさず再送出）
        FatsWishReadError: 通信・API エラー、または予期しないレスポンス形式
    """
    action = "wheelOfFortune_getState"
    res = _send(client, ApiAction.WHEEL_OF_FORTUNE_GET_STATE)
    _raise_if_unexpected(res, action)
    if not res.is_success:
        raise FatsWishReadError(f"{action} failed ({_error_name(res)})")
    response = _response_from_detail(res.detail, action)
    _validate_event_state(response, action)
    _validate_balances(response, action)
    _validate_super_result(response, action, required=False)
    return response


def fetch_super_prizes(client: HWClient) -> dict[str, Any]:
    """``wheelOfFortune_getSuperPrizes`` を呼び、``response`` dict を返す。"""
    action = "wheelOfFortune_getSuperPrizes"
    res = _send(client, ApiAction.WHEEL_OF_FORTUNE_GET_SUPER_PRIZES)
    _raise_if_unexpected(res, action)
    if not res.is_success:
        raise FatsWishReadError(f"{action} failed ({_error_name(res)})")
    return _response_from_detail(res.detail, action)


def _merge_rewards(accum: dict[str, int], reward: Any) -> None:
    """``{"consumable": {"20": 7500}, ...}`` 形式の報酬を ``accum`` に加算する。"""
    if not isinstance(reward, dict):
        return
    for category, items in reward.items():
        if not isinstance(items, dict):
            continue
        for item_id, amount in items.items():
            key = f"{category}:{item_id}"
            accum[key] = accum.get(key, 0) + _safe_int(amount)


def _collect_spin_rewards(result: FatsWishResult, response: dict[str, Any]) -> None:
    """spin 応答の ``spinResults``（その spin 分）を報酬集計に加える。"""
    spin_results = response.get("spinResults")
    if not isinstance(spin_results, list):
        return
    for entry in spin_results:
        if isinstance(entry, dict):
            _merge_rewards(result.rewards, entry.get("reward"))


def _collect_super_result(result: FatsWishResult, response: dict[str, Any]) -> None:
    """確定した choose 応答の ``superGameResult.receivedReward`` を集計に加える。"""
    super_result = response.get("superGameResult")
    if not isinstance(super_result, dict):
        return
    reward = super_result.get("receivedReward")
    if isinstance(reward, dict):
        _merge_rewards(result.rewards, reward)


def _apply_state(result: FatsWishResult, response: dict[str, Any]) -> None:
    """応答に含まれる状態・残高を result に反映する。"""
    event = response.get("event")
    if isinstance(event, dict):
        state = event.get("state")
        if isinstance(state, str):
            result.event_state = state
        if "totalSpins" in event:
            result.total_spins = _safe_int(event.get("totalSpins"), result.total_spins or 0)
    if "wheelTicketBalance" in response:
        result.wheel_ticket_balance = _safe_int(
            response.get("wheelTicketBalance"), result.wheel_ticket_balance or 0
        )
    if "superGameTicketBalance" in response:
        result.super_game_ticket_balance = _safe_int(
            response.get("superGameTicketBalance"),
            result.super_game_ticket_balance or 0,
        )


def _format_reward_dict(rewards: dict[str, int]) -> str:
    if not rewards:
        return "none"
    return ", ".join(
        f"{key} x{amount}" for key, amount in sorted(rewards.items())
    )


def _print_state(result: FatsWishResult, prefix: str) -> None:
    print(
        f"{Emojis.INFO}{prefix}State: {result.event_state or '-'} "
        f"(total spins: {result.total_spins if result.total_spins is not None else '-'}) | "
        f"Wish Coins: {result.wheel_ticket_balance if result.wheel_ticket_balance is not None else '-'} | "
        f"Vault of Fate: {result.super_game_ticket_balance if result.super_game_ticket_balance is not None else '-'}",
        flush=True,
    )
    if result.super_game_result is not None:
        received: dict[str, int] = {}
        _merge_rewards(received, result.super_game_result.get("receivedReward"))
        result_type = result.super_game_result.get("type") or "-"
        print(
            f"{Emojis.INFO}{prefix}superGameResult: type={result_type}, "
            f"receivedReward: {_format_reward_dict(received)} "
            "(display only; not included in reward totals)",
            flush=True,
        )
    else:
        print(f"{Emojis.INFO}{prefix}superGameResult: none", flush=True)
    print(
        f"{Emojis.INFO}{prefix}Super prize entries: {len(result.super_prizes)}",
        flush=True,
    )


def _validate_choose_response(
    response: dict[str, Any], action: str
) -> tuple[str, str]:
    """choose 応答を検証し ``(state, result_type)`` を返す。"""
    state = _validate_event_state(response, action)
    _validate_balances(response, action)
    super_result = _validate_super_result(response, action, required=True)
    assert super_result is not None
    result_type = str(super_result["type"])
    if result_type != "continued" and state == "idle":
        if not isinstance(super_result.get("receivedReward"), dict):
            raise FatsWishReadError(
                f"{action} returned unexpected response "
                "(missing 'superGameResult.receivedReward')"
            )
    return state, result_type


def _run_choose_loop(client: HWClient, result: FatsWishResult, prefix: str) -> bool:
    """``state == "choosing"`` の間 ``chooseSuperGame`` を繰り返す。

    ``superGameResult.type == "continued"`` は継続可能なので再度選択する。
    最終結果（``blackBox`` 等）または ``idle`` になったら True を返す。
    報酬は最終結果の 1 回分だけを集計する。
    ERROR は失敗計上して False、UNEXPECTED は ``FatsWishReadError`` を送出する。
    """
    action = "wheelOfFortune_chooseSuperGame"
    for _ in range(MAX_CHOOSE_CALLS):
        res = _send(
            client,
            ApiAction.WHEEL_OF_FORTUNE_CHOOSE_SUPER_GAME,
            {"choice": SUPER_GAME_CHOICE},
            max_retries=0,
        )
        _raise_if_unexpected(res, action)
        if not res.is_success:
            error_name = _error_name(res)
            result.last_error = error_name
            result.failed += 1
            print(
                f"{Emojis.ERROR}{prefix}{action} failed ({error_name}).",
                flush=True,
            )
            return False
        response = _response_from_detail(res.detail, action)
        state, result_type = _validate_choose_response(response, action)
        result.choose_calls += 1
        _apply_state(result, response)
        if result_type != "continued" and state == "idle":
            _collect_super_result(result, response)
        print(
            f"{Emojis.INFO}{prefix}Treasure of Fate choice #{result.choose_calls}: "
            f"state={result.event_state or '-'} result={result_type or '-'}.",
            flush=True,
        )
        if state == "choosing" or result_type == "continued":
            continue
        return True

    result.last_error = "chooseSuperGame did not finish"
    result.failed += 1
    print(
        f"{Emojis.ERROR}{prefix}{action} did not finish "
        f"after {MAX_CHOOSE_CALLS} call(s).",
        flush=True,
    )
    return False


def _finish_choosing(client: HWClient, result: FatsWishResult, prefix: str) -> bool:
    """進行中の ``choosing`` を完了させ、1 ゲーム分を計上する。"""
    if not _run_choose_loop(client, result, prefix):
        return False
    result.super_games += 1
    print(
        f"  Result: {prefix}{Emojis.SUCCESS}Treasure of Fate #{result.super_games} finished.",
        flush=True,
    )
    return True


def _start_super_game(client: HWClient, result: FatsWishResult, prefix: str) -> bool:
    """1 回の Treasure of Fate を開始し、choosing なら最後まで選択する。"""
    action = "wheelOfFortune_startSuperGame"
    res = _send(client, ApiAction.WHEEL_OF_FORTUNE_START_SUPER_GAME, max_retries=0)
    _raise_if_unexpected(res, action)
    if not res.is_success:
        error_name = _error_name(res)
        result.last_error = error_name
        if error_name in CLEAN_DEPLETION_ERRORS:
            print(
                f"  Result: {prefix}{Emojis.INFO}Cannot start Treasure of Fate "
                f"({error_name}) - stopping.",
                flush=True,
            )
        else:
            result.failed += 1
            print(
                f"  Result: {prefix}{Emojis.ERROR}{action} failed ({error_name}).",
                flush=True,
            )
        return False
    response = _response_from_detail(res.detail, action)
    _validate_event_state(response, action)
    _validate_balances(response, action)
    _validate_super_result(response, action, required=False)
    _apply_state(result, response)
    print(
        f"{Emojis.STEP}{prefix}Started Treasure of Fate "
        f"(state={result.event_state or '-'}).",
        flush=True,
    )
    if result.event_state == "choosing":
        return _run_choose_loop(client, result, prefix)
    return True


def _validate_spin_response(response: dict[str, Any], action: str) -> None:
    """spin 応答の必須フィールドを検証する。"""
    _validate_event_state(response, action)
    _validate_balances(response, action)
    spin_results = response.get("spinResults")
    if not isinstance(spin_results, list):
        raise FatsWishReadError(
            f"{action} returned unexpected response (invalid 'spinResults')"
        )
    for entry in spin_results:
        if not isinstance(entry, dict):
            raise FatsWishReadError(
                f"{action} returned unexpected response (invalid 'spinResults')"
            )
        if not isinstance(entry.get("reward"), dict):
            raise FatsWishReadError(
                f"{action} returned unexpected response (invalid 'spinResults.reward')"
            )
        _validate_reward(
            entry["reward"],
            action=action,
            field_name="spinResults.reward",
        )


def _spin_all(client: HWClient, result: FatsWishResult, prefix: str) -> None:
    """Wish Coin が残っているだけ最大 10 個ずつ spin する。"""
    action = "wheelOfFortune_spin"
    for _ in range(MAX_SPIN_REQUESTS):
        balance = result.wheel_ticket_balance or 0
        if balance <= 0:
            return
        # API が受理する spin 数は 1 と 10（2〜9 は NotAvailable）。
        # 10 未満の残りは 1 個ずつに分けてすべて消費する。
        count = MAX_SPIN_COUNT if balance >= MAX_SPIN_COUNT else 1
        res = _send(
            client,
            ApiAction.WHEEL_OF_FORTUNE_SPIN,
            {"count": count},
            max_retries=0,
        )
        _raise_if_unexpected(res, action)
        if not res.is_success:
            error_name = _error_name(res)
            result.last_error = error_name
            if error_name in CLEAN_DEPLETION_ERRORS:
                print(
                    f"  Result: {prefix}{Emojis.INFO}Cannot spin ({error_name}) - stopping.",
                    flush=True,
                )
            else:
                result.failed += 1
                print(
                    f"  Result: {prefix}{Emojis.ERROR}{action} failed ({error_name}).",
                    flush=True,
                )
            return
        response = _response_from_detail(res.detail, action)
        _validate_spin_response(response, action)
        result.spin_requests += 1
        result.spins += count
        _apply_state(result, response)
        _collect_spin_rewards(result, response)
        if (result.wheel_ticket_balance or 0) >= balance:
            result.failed += 1
            result.last_error = "wheelTicketBalance did not decrease"
            print(
                f"  Result: {prefix}{Emojis.ERROR}wheelOfFortune_spin returned an "
                "unchanged Wish Coin balance.",
                flush=True,
            )
            return
        print(
            f"  Result: {prefix}{Emojis.SUCCESS}Spun {count} coin(s) "
            f"(Wish Coins left: {result.wheel_ticket_balance}).",
            flush=True,
        )
    result.failed += 1
    result.last_error = "spin request limit exceeded"
    print(
        f"  Result: {prefix}{Emojis.ERROR}{action} did not finish "
        f"after {MAX_SPIN_REQUESTS} request(s).",
        flush=True,
    )


def _print_summary(result: FatsWishResult, prefix: str) -> None:
    print(f"\n{Emojis.FINISH}{prefix}--- Fats Wish Results Summary ---", flush=True)
    print(
        f"  {Emojis.SUCCESS}{prefix}Spins: {result.spins} coin(s) "
        f"in {result.spin_requests} request(s)",
        flush=True,
    )
    print(
        f"  {Emojis.SUCCESS}{prefix}Treasure of Fate: {result.super_games} game(s) "
        f"({result.choose_calls} choice(s))",
        flush=True,
    )
    if result.wheel_ticket_balance is not None:
        print(
            f"  {Emojis.INFO}{prefix}Wish Coins left: {result.wheel_ticket_balance} | "
            f"Vault of Fate left: "
            f"{result.super_game_ticket_balance if result.super_game_ticket_balance is not None else '-'}",
            flush=True,
        )
    if result.rewards:
        rewards_str = ", ".join(
            f"{key} x{amount}" for key, amount in sorted(result.rewards.items())
        )
        print(f"  {Emojis.INFO}{prefix}Rewards: {rewards_str}", flush=True)
    if result.failed:
        print(f"  {Emojis.ERROR}{prefix}Failed: {result.failed}", flush=True)
    if result.last_error:
        print(f"  {Emojis.INFO}{prefix}Stopped: {result.last_error}", flush=True)


def run_fats_wish(
    client: HWClient,
    dry_run: bool = False,
    account_alias: str | None = None,
) -> FatsWishResult:
    """Wish Coin をすべて spin し、Vault of Fate をすべて Treasure of Fate で使う。

    - ``dry_run``: ``wheelOfFortune_getState`` と ``wheelOfFortune_getSuperPrizes``
      （読み取りのみ）を送り、状態と実行計画を表示して何も実行しない。
    - 通常時: 進行中の ``choosing`` があれば先に完了させ、Wish Coin を
      最大 10 個ずつ spin し、得られた Vault of Fate で Treasure of Fate を
      実行する。``NotEnough`` は正常停止、それ以外の ERROR は失敗扱い。
      ``UNEXPECTED`` は正常停止と混同せず ``FatsWishReadError`` を送出する。

    Raises:
        HWAuthError: 認証エラー（握りつぶさず再送出）。
        FatsWishReadError: 状態取得失敗や実行中の通信・パース失敗。
    """
    prefix = f"[{account_alias}] " if account_alias else ""
    result = FatsWishResult()

    print(f"\n{Emojis.STEP}{prefix}--- Fetching Fats Wish state ---", flush=True)
    try:
        state_response = fetch_fats_wish_state(client)
    except FatsWishReadError as exc:
        print(
            f"{Emojis.ERROR}{prefix}Error: Failed to fetch Fats Wish state. {exc}",
            flush=True,
        )
        result.error = str(exc)
        return result
    _apply_state(result, state_response)
    super_game_result = state_response.get("superGameResult")
    if isinstance(super_game_result, dict):
        result.super_game_result = super_game_result

    try:
        prizes_response = fetch_super_prizes(client)
    except FatsWishReadError as exc:
        print(f"{Emojis.WARNING}{prefix}Failed to fetch super prizes: {exc}", flush=True)
    else:
        entries = prizes_response.get("entries")
        if isinstance(entries, list):
            result.super_prizes = [entry for entry in entries if isinstance(entry, dict)]
    _print_state(result, prefix)

    if dry_run:
        print(f"\n{Emojis.STEP}{prefix}--- Dry-run plan ---", flush=True)
        if result.event_state == "choosing":
            print(
                f"{Emojis.INFO}{prefix}Treasure of Fate is in progress: "
                "would choose until it finishes.",
                flush=True,
            )
        balance = result.wheel_ticket_balance or 0
        if balance > 0:
            requests = balance // MAX_SPIN_COUNT + balance % MAX_SPIN_COUNT
            print(
                f"{Emojis.INFO}{prefix}Would spin {balance} Wish Coin(s) "
                f"in {requests} request(s) ({MAX_SPIN_COUNT} at a time, "
                "then 1 at a time for the remainder).",
                flush=True,
            )
        else:
            print(f"{Emojis.INFO}{prefix}No Wish Coins to spin.", flush=True)
        tickets = result.super_game_ticket_balance or 0
        if tickets > 0:
            print(
                f"{Emojis.INFO}{prefix}Would play {tickets} Treasure of Fate game(s) "
                "with Vault of Fate.",
                flush=True,
            )
        else:
            print(
                f"{Emojis.INFO}{prefix}No Vault of Fate to play.",
                flush=True,
            )
        print(
            f"{Emojis.INFO}{prefix}Dry-run: no spins or super games executed.",
            flush=True,
        )
        return result

    if result.event_state == "choosing":
        print(
            f"{Emojis.RECOVERY}{prefix}Resuming in-progress Treasure of Fate...",
            flush=True,
        )
        if not _finish_choosing(client, result, prefix):
            _print_summary(result, prefix)
            return result

    if (result.wheel_ticket_balance or 0) > 0:
        print(f"{Emojis.STEP}{prefix}Spinning Wish Coins...", flush=True)
        _spin_all(client, result, prefix)
        if result.failed:
            _print_summary(result, prefix)
            return result

    if result.event_state == "choosing":
        if not _finish_choosing(client, result, prefix):
            _print_summary(result, prefix)
            return result

    games_started = 0
    while (result.super_game_ticket_balance or 0) > 0:
        if games_started >= MAX_SUPER_GAMES:
            result.failed += 1
            result.last_error = "super game limit exceeded"
            print(
                f"  Result: {prefix}{Emojis.ERROR}Treasure of Fate did not finish "
                f"after {MAX_SUPER_GAMES} game(s).",
                flush=True,
            )
            break
        games_started += 1
        print(
            f"{Emojis.STEP}{prefix}Starting Treasure of Fate #{result.super_games + 1}...",
            flush=True,
        )
        if not _start_super_game(client, result, prefix):
            break
        result.super_games += 1
        print(
            f"  Result: {prefix}{Emojis.SUCCESS}Treasure of Fate #{result.super_games} "
            "finished.",
            flush=True,
        )

    _print_summary(result, prefix)
    return result
