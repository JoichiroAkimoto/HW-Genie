"""Fate's Wish (Wheel of Fortune) の spin と Treasure of Fate の自動実行。

イベント API は ``wheelOfFortune_*``。状態確認では ``wheelOfFortune_getState``
と ``wheelOfFortune_getSuperPrizes`` を読み取り、実行時は以下を順に行う。

- 進行中の Treasure of Fate（``event.state == "choosing"``）があれば
  ``wheelOfFortune_chooseSuperGame``（``choice="blackBox"``）で最後まで進める。
- ``wheelTicketBalance``（Wish Coin）が残っているだけ ``wheelOfFortune_spin`` を
  呼ぶ。10 個以上残っていれば 10 個（``MAX_SPIN_COUNT``）ずつ、10 個未満なら
  1 個ずつ消費する（API が受理する spin 数は 1 と 10。2〜9 は ``NotAvailable``）。
  spin 応答では ``wheelTicketBalance`` が要求した ``count`` だけちょうど減ることを
  要求し、一致しない場合は失敗として停止してその spin の報酬は集計しない。
- ``superGameTicketBalance``（Vault of Fate）が残っているだけ
  ``wheelOfFortune_startSuperGame`` を開始し、``choosing`` の間は
  ``chooseSuperGame`` を繰り返す。``superGameResult.type == "continued"`` は
  継続可能なので、最終結果（例: ``blackBox``）が出るまで選択する。
  開始で ``superGameTicketBalance`` がちょうど 1 減らない場合や、選択中に
  残高が変化した場合は失敗として停止する。
- spin 応答で ``event.state == "choosing"`` になった場合は spin を止めて
  その Treasure of Fate を完了させ、残りの Wish Coin があれば spin を再開する。

``wheelOfFortune_spin`` と ``wheelOfFortune_startSuperGame`` の資源枯渇
``NotEnough`` は正常停止として扱い失敗にしない。``wheelOfFortune_chooseSuperGame``
の ERROR は ``NotEnough`` を含めて失敗扱い。
``quests`` 同梱は無視する（``questFarm`` しない）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, cast

from hw_genie.core.client import (
    RESOURCE_EXHAUSTED_ERROR_NAMES,
    ApiAction,
    Emojis,
    HWClient,
    raise_if_unexpected,
    response_error_name,
)
from hw_genie.core.library import format_reward_key
from hw_genie.core.utils import merge_reward_entries, safe_int

# 1 回の wheelOfFortune_spin で指定できる最大個数。
MAX_SPIN_COUNT = 10
# Treasure of Fate で選ぶ箱。仕様で固定。
SUPER_GAME_CHOICE = "blackBox"
# 資源不足による正常停止として扱う error_name 集合。
# 資源枯渇名の正は core.client.RESOURCE_EXHAUSTED_ERROR_NAMES。
CLEAN_DEPLETION_ERRORS: frozenset[str] = RESOURCE_EXHAUSTED_ERROR_NAMES
# chooseSuperGame の暴走防止上限（通常は数回で idle になる）。
MAX_CHOOSE_CALLS = 100
# 1 回の実行で送る spin リクエスト総数の暴走防止上限。
MAX_SPIN_REQUESTS = 1000
# 1 回の実行で開始する Treasure of Fate の最大ゲーム数（暴走防止上限）。
# 残高が減らない場合は _start_super_game が即座に検出する。
MAX_SUPER_GAMES = 1000

_VALID_EVENT_STATES: frozenset[str] = frozenset({"idle", "choosing"})


class FatesWishReadError(Exception):
    """Wheel of Fortune API の取得・パース・検証失敗を表す（認証エラーは HWAuthError のまま）。"""


@dataclass
class FatesWishResult:
    """Fate's Wish の実行結果サマリ。"""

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
    super_prizes_fetched: bool = False
    rewards: dict[str, int] = field(default_factory=dict)
    failed: int = 0
    error: str | None = None
    last_error: str | None = None

    @property
    def is_failure(self) -> bool:
        """コマンド全体を失敗（exit 1）とするべき結果か。"""
        return bool(self.error) or self.failed > 0


def _response_from_detail(detail: Any, action: str) -> dict[str, Any]:
    """単一コールの ``res.detail`` から ``response`` dict を取り出す。"""
    if not isinstance(detail, dict):
        raise FatesWishReadError(f"{action} returned unexpected response (detail is not a dict)")
    response = detail.get("response")
    if not isinstance(response, dict):
        raise FatesWishReadError(f"{action} returned unexpected response (missing 'response' dict)")
    return response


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
        raise FatesWishReadError(
            f"{action} returned unexpected response (invalid '{field_name}')"
        )
    return value


def _validate_balances(response: dict[str, Any], action: str) -> None:
    """応答に必須のチケット残高フィールドが正しい型で含まれるか検証する。"""
    for field_name in ("wheelTicketBalance", "superGameTicketBalance"):
        if field_name not in response:
            raise FatesWishReadError(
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
        raise FatesWishReadError(
            f"{action} returned unexpected response (missing 'event' dict)"
        )
    state = _event_state(response)
    if state not in _VALID_EVENT_STATES:
        raise FatesWishReadError(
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
        raise FatesWishReadError(
            f"{action} returned unexpected response (invalid '{field_name}')"
        )
    for category, items in value.items():
        if (
            not isinstance(category, str)
            or category.strip() == ""
            or not isinstance(items, dict)
        ):
            raise FatesWishReadError(
                f"{action} returned unexpected response (invalid '{field_name}')"
            )
        for item_id, amount in items.items():
            if not isinstance(item_id, str) or item_id.strip() == "":
                raise FatesWishReadError(
                    f"{action} returned unexpected response (invalid '{field_name}')"
                )
            if isinstance(amount, bool) or not isinstance(amount, (int, str)):
                raise FatesWishReadError(
                    f"{action} returned unexpected response (invalid '{field_name}')"
                )
            try:
                parsed = int(amount)
            except (TypeError, ValueError):
                raise FatesWishReadError(
                    f"{action} returned unexpected response (invalid '{field_name}')"
                ) from None
            if parsed < 0:
                raise FatesWishReadError(
                    f"{action} returned unexpected response (invalid '{field_name}')"
                )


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
            raise FatesWishReadError(
                f"{action} returned unexpected response (missing 'superGameResult')"
            )
        return None
    if not isinstance(super_result, dict):
        raise FatesWishReadError(
            f"{action} returned unexpected response (invalid 'superGameResult')"
        )
    result_type = super_result.get("type")
    if (
        not isinstance(result_type, str)
        or result_type == ""
        or result_type != result_type.strip()
    ):
        raise FatesWishReadError(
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


def fetch_fates_wish_state(client: HWClient) -> dict[str, Any]:
    """``wheelOfFortune_getState`` を呼び、検証済みの ``response`` dict を返す。

    Raises:
        HWAuthError: 認証エラー（握りつぶさず再送出）
        FatesWishReadError: 通信・API エラー、または予期しないレスポンス形式
    """
    action = "wheelOfFortune_getState"
    res = _send(client, ApiAction.WHEEL_OF_FORTUNE_GET_STATE)
    raise_if_unexpected(res, action, FatesWishReadError)
    if not res.is_success:
        raise FatesWishReadError(f"{action} failed ({response_error_name(res)})")
    response = _response_from_detail(res.detail, action)
    _validate_event_state(response, action)
    _validate_balances(response, action)
    _validate_super_result(response, action, required=False)
    return response


def fetch_super_prizes(client: HWClient) -> dict[str, Any]:
    """``wheelOfFortune_getSuperPrizes`` を呼び、``response`` dict を返す。

    ``entries`` が list で全要素が dict であることを検証する。
    """
    action = "wheelOfFortune_getSuperPrizes"
    res = _send(client, ApiAction.WHEEL_OF_FORTUNE_GET_SUPER_PRIZES)
    raise_if_unexpected(res, action, FatesWishReadError)
    if not res.is_success:
        raise FatesWishReadError(f"{action} failed ({response_error_name(res)})")
    response = _response_from_detail(res.detail, action)
    entries = response.get("entries")
    if not isinstance(entries, list):
        raise FatesWishReadError(
            f"{action} returned unexpected response (invalid 'entries')"
        )
    for entry in entries:
        if not isinstance(entry, dict):
            raise FatesWishReadError(
                f"{action} returned unexpected response (invalid 'entries')"
            )
    return response


def _collect_spin_rewards(result: FatesWishResult, response: dict[str, Any]) -> None:
    """spin 応答の ``spinResults``（その spin 分）を報酬集計に加える。"""
    spin_results = response.get("spinResults")
    if not isinstance(spin_results, list):
        return
    for entry in spin_results:
        if isinstance(entry, dict):
            merge_reward_entries(result.rewards, entry.get("reward"))


def _run_choose_loop(
    client: HWClient,
    result: FatesWishResult,
    prefix: str,
    expected_balance: int,
) -> dict[str, Any] | None:
    """Treasure of Fate の選択を完了まで繰り返す。

    ``superGameResult.type == "continued"`` は継続可能なので再度選択する。
    ``event.state == "idle"`` かつ ``superGameResult.type != "continued"`` に
    なったら最終結果の ``receivedReward`` dict を返す。報酬は呼び出し側が
    ゲーム完了確認後に集計する。すべての ERROR（``NotEnough`` を含む）は失敗
    計上して None、UNEXPECTED は ``FatesWishReadError`` を送出する。
    各 choose 応答で ``superGameTicketBalance`` が ``expected_balance`` から
    変化していれば失敗計上して None を返す。
    """
    action = "wheelOfFortune_chooseSuperGame"
    for _ in range(MAX_CHOOSE_CALLS):
        res = _send(
            client,
            ApiAction.WHEEL_OF_FORTUNE_CHOOSE_SUPER_GAME,
            {"choice": SUPER_GAME_CHOICE},
            max_retries=0,
        )
        raise_if_unexpected(res, action, FatesWishReadError)
        if not res.is_success:
            error_name = response_error_name(res)
            result.last_error = error_name
            result.failed += 1
            print(
                f"{Emojis.ERROR}{prefix}{action} failed ({error_name}).",
                flush=True,
            )
            return None
        response = _response_from_detail(res.detail, action)
        result_type = _validate_choose_response(response, action)
        result.choose_calls += 1
        _apply_state(result, response)
        print(
            f"{Emojis.INFO}{prefix}Treasure of Fate choice #{result.choose_calls}: "
            f"state={result.event_state or '-'} result={result_type or '-'}.",
            flush=True,
        )
        if (result.super_game_ticket_balance or 0) != expected_balance:
            _record_changed_super_game_balance_during_choosing(result, prefix)
            return None
        if result_type == "continued":
            continue
        super_result = cast(dict[str, Any], response["superGameResult"])
        return cast(dict[str, Any], super_result["receivedReward"])

    result.last_error = "chooseSuperGame did not finish"
    result.failed += 1
    print(
        f"{Emojis.ERROR}{prefix}{action} did not finish "
        f"after {MAX_CHOOSE_CALLS} call(s).",
        flush=True,
    )
    return None


def _finish_choosing(client: HWClient, result: FatesWishResult, prefix: str) -> bool:
    """進行中の ``choosing`` を完了させ、1 ゲーム分を計上する。

    選択開始時の ``superGameTicketBalance`` を記録し、選択中のすべての応答で
    残高が変わらないことを確認できた場合のみ報酬を集計してゲームを計上する。
    """
    balance_before = result.super_game_ticket_balance or 0
    reward = _run_choose_loop(client, result, prefix, balance_before)
    if reward is None:
        return False
    merge_reward_entries(result.rewards, reward)
    result.super_games += 1
    print(
        f"  Result: {prefix}{Emojis.SUCCESS}Treasure of Fate #{result.super_games} finished.",
        flush=True,
    )
    return True


def _apply_state(result: FatesWishResult, response: dict[str, Any]) -> None:
    """応答に含まれる状態・残高を result に反映する。"""
    event = response.get("event")
    if isinstance(event, dict):
        state = event.get("state")
        if isinstance(state, str):
            result.event_state = state
        if "totalSpins" in event and event.get("totalSpins") is not None:
            result.total_spins = safe_int(
                event.get("totalSpins"), result.total_spins or 0
            )
    if "wheelTicketBalance" in response:
        result.wheel_ticket_balance = safe_int(
            response.get("wheelTicketBalance"), result.wheel_ticket_balance or 0
        )
    if "superGameTicketBalance" in response:
        result.super_game_ticket_balance = safe_int(
            response.get("superGameTicketBalance"),
            result.super_game_ticket_balance or 0,
        )


def _format_reward_dict(rewards: dict[str, int]) -> str:
    if not rewards:
        return "none"
    return ", ".join(
        f"{format_reward_key(key)} x{amount}"
        for key, amount in sorted(rewards.items())
    )


def _print_state(result: FatesWishResult, prefix: str) -> None:
    print(
        f"{Emojis.INFO}{prefix}State: {result.event_state or '-'} "
        f"(total spins: {result.total_spins if result.total_spins is not None else '-'}) | "
        f"Wish Coins: {result.wheel_ticket_balance if result.wheel_ticket_balance is not None else '-'} | "
        f"Vault of Fate: {result.super_game_ticket_balance if result.super_game_ticket_balance is not None else '-'}",
        flush=True,
    )
    if result.super_game_result is not None:
        received: dict[str, int] = {}
        merge_reward_entries(received, result.super_game_result.get("receivedReward"))
        result_type = result.super_game_result.get("type") or "-"
        print(
            f"{Emojis.INFO}{prefix}superGameResult: type={result_type}, "
            f"receivedReward: {_format_reward_dict(received)} "
            "(display only; not included in reward totals)",
            flush=True,
        )
    else:
        print(f"{Emojis.INFO}{prefix}superGameResult: none", flush=True)
    super_prizes_display = (
        len(result.super_prizes) if result.super_prizes_fetched else "-"
    )
    print(
        f"{Emojis.INFO}{prefix}Super prize entries: {super_prizes_display}",
        flush=True,
    )


def _validate_choose_response(response: dict[str, Any], action: str) -> str:
    """choose 応答を検証し ``superGameResult.type`` を返す。"""
    state = _validate_event_state(response, action)
    _validate_balances(response, action)
    super_result = _validate_super_result(response, action, required=True)
    assert super_result is not None
    result_type = str(super_result["type"])
    if result_type == "continued":
        if state != "choosing":
            raise FatesWishReadError(
                f"{action} returned unexpected response "
                "(superGameResult.type is 'continued' while event.state is not 'choosing')"
            )
    else:
        if state != "idle":
            raise FatesWishReadError(
                f"{action} returned unexpected response "
                "(superGameResult.type is not 'continued' "
                "while event.state is not 'idle')"
            )
        if not isinstance(super_result.get("receivedReward"), dict):
            raise FatesWishReadError(
                f"{action} returned unexpected response "
                "(missing 'superGameResult.receivedReward')"
            )
    return result_type


def _record_invalid_start_super_game_balance(
    result: FatesWishResult, prefix: str, action: str
) -> bool:
    result.failed += 1
    result.last_error = "superGameTicketBalance did not decrease by 1"
    print(
        f"  Result: {prefix}{Emojis.ERROR}{action} did not consume exactly 1 "
        "Vault of Fate (superGameTicketBalance did not decrease by 1).",
        flush=True,
    )
    return False


def _record_changed_super_game_balance_during_choosing(
    result: FatesWishResult, prefix: str
) -> bool:
    result.failed += 1
    result.last_error = "superGameTicketBalance changed during choosing"
    print(
        f"  Result: {prefix}{Emojis.ERROR}"
        "superGameTicketBalance changed during choosing.",
        flush=True,
    )
    return False


def _start_super_game(client: HWClient, result: FatesWishResult, prefix: str) -> bool:
    """1 回の Treasure of Fate を開始し、choosing を最後まで選択する。

    開始応答の ``event.state`` は ``choosing`` を要求し、開始で
    ``superGameTicketBalance`` がちょうど 1 減ることを確認する。報酬は選択中に
    残高が変化しないことを確認できた場合のみ最終結果 1 件分を集計する。
    """
    action = "wheelOfFortune_startSuperGame"
    balance_before = result.super_game_ticket_balance or 0
    res = _send(client, ApiAction.WHEEL_OF_FORTUNE_START_SUPER_GAME, max_retries=0)
    raise_if_unexpected(res, action, FatesWishReadError)
    if not res.is_success:
        error_name = response_error_name(res)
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
    state = _validate_event_state(response, action)
    if state != "choosing":
        raise FatesWishReadError(
            f"{action} returned unexpected response "
            f"(event.state is not 'choosing': {state!r})"
        )
    _validate_balances(response, action)
    _validate_super_result(response, action, required=False)
    _apply_state(result, response)
    print(
        f"{Emojis.STEP}{prefix}Started Treasure of Fate "
        f"(state={result.event_state or '-'}).",
        flush=True,
    )
    balance_after_start = result.super_game_ticket_balance or 0
    if balance_before - balance_after_start != 1:
        return _record_invalid_start_super_game_balance(result, prefix, action)
    reward = _run_choose_loop(client, result, prefix, balance_after_start)
    if reward is None:
        return False
    merge_reward_entries(result.rewards, reward)
    return True


def _validate_spin_response(response: dict[str, Any], action: str) -> None:
    """spin 応答の必須フィールドを検証する。"""
    _validate_event_state(response, action)
    _validate_balances(response, action)
    _validate_super_result(response, action, required=False)
    spin_results = response.get("spinResults")
    if not isinstance(spin_results, list):
        raise FatesWishReadError(
            f"{action} returned unexpected response (invalid 'spinResults')"
        )
    for entry in spin_results:
        if not isinstance(entry, dict):
            raise FatesWishReadError(
                f"{action} returned unexpected response (invalid 'spinResults')"
            )
        if not isinstance(entry.get("reward"), dict):
            raise FatesWishReadError(
                f"{action} returned unexpected response (invalid 'spinResults.reward')"
            )
        _validate_reward(
            entry["reward"],
            action=action,
            field_name="spinResults.reward",
        )


def _spin_all(client: HWClient, result: FatesWishResult, prefix: str) -> bool:
    """Wish Coin が残っているだけ spin する（10 個以上なら 10 個ずつ、残りは 1 個ずつ）。

    spin 応答で ``event.state == "choosing"`` になった場合は、その場で spin を
    止めて True を返す。呼び出し側が Treasure of Fate を完了させた後に残りの
    Wish Coin を spin する。
    """
    action = "wheelOfFortune_spin"
    while True:
        balance = result.wheel_ticket_balance or 0
        if balance <= 0:
            return False
        if result.spin_requests >= MAX_SPIN_REQUESTS:
            result.failed += 1
            result.last_error = "spin request limit exceeded"
            print(
                f"  Result: {prefix}{Emojis.ERROR}{action} did not finish "
                f"after {MAX_SPIN_REQUESTS} request(s).",
                flush=True,
            )
            return False
        # API が受理する spin 数は 1 と 10（2〜9 は NotAvailable）。
        # 10 未満の残りは 1 個ずつに分けてすべて消費する。
        count = MAX_SPIN_COUNT if balance >= MAX_SPIN_COUNT else 1
        res = _send(
            client,
            ApiAction.WHEEL_OF_FORTUNE_SPIN,
            {"count": count},
            max_retries=0,
        )
        result.spin_requests += 1
        raise_if_unexpected(res, action, FatesWishReadError)
        if not res.is_success:
            error_name = response_error_name(res)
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
            return False
        response = _response_from_detail(res.detail, action)
        _validate_spin_response(response, action)
        _apply_state(result, response)
        new_balance = result.wheel_ticket_balance or 0
        if balance - new_balance != count:
            result.failed += 1
            result.last_error = f"wheelTicketBalance did not decrease by {count}"
            print(
                f"  Result: {prefix}{Emojis.ERROR}wheelOfFortune_spin returned an "
                f"unexpected Wish Coin balance (expected a decrease of {count}).",
                flush=True,
            )
            return False
        result.spins += count
        _collect_spin_rewards(result, response)
        print(
            f"  Result: {prefix}{Emojis.SUCCESS}Spun {count} coin(s) "
            f"(Wish Coins left: {result.wheel_ticket_balance}).",
            flush=True,
        )
        if result.event_state == "choosing":
            return True


def _print_summary(result: FatesWishResult, prefix: str) -> None:
    print(f"\n{Emojis.FINISH}{prefix}--- Fate's Wish Results Summary ---", flush=True)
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
            f"{format_reward_key(key)} x{amount}"
            for key, amount in sorted(result.rewards.items())
        )
        print(f"  {Emojis.INFO}{prefix}Rewards: {rewards_str}", flush=True)
    if result.failed:
        print(f"  {Emojis.ERROR}{prefix}Failed: {result.failed}", flush=True)
    if result.last_error:
        print(f"  {Emojis.INFO}{prefix}Stopped: {result.last_error}", flush=True)


def run_fates_wish(
    client: HWClient,
    dry_run: bool = False,
    account_alias: str | None = None,
) -> FatesWishResult:
    """Wish Coin をすべて spin し、Vault of Fate をすべて Treasure of Fate で使う。

    - ``dry_run``: ``wheelOfFortune_getState`` と ``wheelOfFortune_getSuperPrizes``
      （読み取りのみ）を送り、状態と実行計画を表示して何も実行しない。
    - 通常時: 進行中の ``choosing`` があれば先に完了させ、Wish Coin を
      最大 10 個ずつ spin し、得られた Vault of Fate で Treasure of Fate を
      実行する。spin 中に ``choosing`` が発生した場合は spin を止めて
      Treasure of Fate を完了させ、残りの Wish Coin があれば spin を再開する。
    - ``wheelOfFortune_getState`` の失敗（通信・API エラー・検証失敗）は
      ``result.error`` に記録し、例外を送出せずに返す。
    - ``wheelOfFortune_getSuperPrizes`` の失敗は警告のみで処理を継続する。
    - ``wheelOfFortune_spin`` と ``wheelOfFortune_startSuperGame`` の
      ``NotEnough`` は正常停止として失敗にしない。
      ``wheelOfFortune_chooseSuperGame`` は ``NotEnough`` を含むすべての
      ERROR を失敗として扱う。

    Raises:
        HWAuthError: 認証エラー（握りつぶさず再送出）。
        FatesWishReadError:
            ``wheelOfFortune_spin`` / ``wheelOfFortune_startSuperGame`` /
            ``wheelOfFortune_chooseSuperGame`` の通信・パース・検証失敗。
    """
    prefix = f"[{account_alias}] " if account_alias else ""
    result = FatesWishResult()

    print(f"\n{Emojis.STEP}{prefix}--- Fetching Fate's Wish state ---", flush=True)
    try:
        state_response = fetch_fates_wish_state(client)
    except FatesWishReadError as exc:
        print(
            f"{Emojis.ERROR}{prefix}Error: Failed to fetch Fate's Wish state. {exc}",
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
    except FatesWishReadError as exc:
        print(f"{Emojis.WARNING}{prefix}Failed to fetch super prizes: {exc}", flush=True)
    else:
        result.super_prizes = list(prizes_response["entries"])
        result.super_prizes_fetched = True
    _print_state(result, prefix)

    if dry_run:
        print(f"\n{Emojis.STEP}{prefix}--- Dry-run plan ---", flush=True)
        choosing = result.event_state == "choosing"
        if choosing:
            print(
                f"{Emojis.INFO}{prefix}Treasure of Fate is in progress: "
                "would complete 1 in-progress game by choosing until it finishes.",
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
        if choosing:
            if tickets > 0:
                print(
                    f"{Emojis.INFO}{prefix}Then would play {tickets} additional "
                    "Treasure of Fate game(s) with Vault of Fate "
                    f"(total {tickets + 1} game(s)).",
                    flush=True,
                )
            else:
                print(
                    f"{Emojis.INFO}{prefix}No Vault of Fate remaining after "
                    "the in-progress game.",
                    flush=True,
                )
        elif tickets > 0:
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

    while True:
        if result.event_state == "choosing":
            print(
                f"{Emojis.RECOVERY}{prefix}Resuming in-progress Treasure of Fate...",
                flush=True,
            )
            if not _finish_choosing(client, result, prefix):
                _print_summary(result, prefix)
                return result
        if result.failed:
            _print_summary(result, prefix)
            return result
        if (result.wheel_ticket_balance or 0) <= 0:
            break
        print(f"{Emojis.STEP}{prefix}Spinning Wish Coins...", flush=True)
        choosing_started = _spin_all(client, result, prefix)
        if result.failed:
            _print_summary(result, prefix)
            return result
        if not choosing_started:
            break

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
