from collections.abc import Sequence
from typing import Any

from hw_genie.core.client import Emojis, ExchangeInfo, HWClient, ResponseStatus, resolve_account
from hw_genie.commands.hero_raid import (
    MissionResult,
    exchange_soul_stones,
    run_hero_raid,
)
from hw_genie.commands.hero_shopping import ShopId, ShopResult, run_hero_shopping
from hw_genie.commands.item_raid import run_item_raid
from hw_genie.core.utils import print_player_status
from hw_genie.core.session_manager import SessionManager

# デフォルトのミッションリスト
HERO_MISSION_IDS = [76, 116, 193, 198, 203, 204, 214]


def _is_cancelled() -> bool:
    from hw_genie.runner import is_cancelled

    return bool(is_cancelled())


def run_daily_raid(
    client_or_headers: HWClient | dict[str, str],
    item_payload: dict[str, Any] | None = None,
    account_alias: str | None = None,
    item_max_iterations: int = 9999,
    *,
    hero_mission_ids: Sequence[int] | None = None,
    hero_allow_recovery: bool = False,
    hero_shop_ids: list[ShopId] | None = None,
    exchange: bool = True,
    status_check: bool = True,
    verbose: bool = True,
) -> tuple[tuple[list[MissionResult], int, ExchangeInfo | None], tuple[list[ShopResult] | None, None]]:
    """Run hero raid, item raid, merged shop, then exchange and status check.

    Defaults match the single-account ``daily`` command: the fixed daily hero
    missions with no stamina recovery, daily-only shops, one exchange at the
    end and one final status fetch/print. ``full`` passes the default hero
    mission list, recovery enabled and ``TARGET_SHOP_IDS`` for the merged shop.
    With ``exchange=False``/``status_check=False``, multi callers fetch the
    status once after the shop and reuse it for the quest guild boundary guard
    and the summary; soul stones are exchanged once after quests.

    A stamina-deficient hero raid skips only the item raid; the merged shop,
    exchange and final status still run. Cooperative cancellation stops the
    routine before the next step.
    """
    if isinstance(client_or_headers, dict):
        from hw_genie.core.client import HWClient

        client = HWClient(client_or_headers)
    else:
        client = client_or_headers
    # --account 未指定時は自動解決（単一なら自動選択、複数ならエラー）
    account = resolve_account(account_alias)
    if _is_cancelled():
        return ([], 0, None), (None, None)

    if verbose:
        print(f"\n{Emojis.START}Starting Daily Routine...", flush=True)
    else:
        print(f"{Emojis.START}Starting Daily Routine...", flush=True)

    # 1. Hero Raids (デイリーでは自動回復を無効にする)
    mission_ids = list(HERO_MISSION_IDS) if hero_mission_ids is None else list(hero_mission_ids)
    hero_res, recovery_count, _ = run_hero_raid(
        client,
        mission_ids,
        times=3,
        allow_recovery=hero_allow_recovery,
        status_check=False,
        exchange=False,
        verbose=verbose,
    )

    if _is_cancelled():
        return (hero_res, recovery_count, None), (None, None)

    # ステータスチェック (認証エラーは例外で止まるのでスタミナのみチェック)
    stamina_empty = any(r.status == ResponseStatus.STAMINA_ERROR for r in hero_res)
    if stamina_empty:
        print(f"{Emojis.WARNING}Stamina empty in Phase 1. Skipping Item Raid.", flush=True)

    # 2. Item Raid
    if not stamina_empty:
        mission_id = None
        if item_payload is not None:
            # Mission ID の抽出 (top-level or calls)
            mission_id = item_payload.get("mission_id")
            if not mission_id:
                for call in item_payload.get("calls", []):
                    if call.get("name") == "missionRaid":
                        mission_id = call["args"].get("id")
                        break

            # DBから補完
            if not mission_id:
                mission_id = SessionManager.get_last_mission_id(account=account)

        if not mission_id:
            if verbose:
                print(f"\n{Emojis.INFO}No item raid mission ID configured. Skipping Item Raid.", flush=True)
            else:
                print(f"{Emojis.ITEM_RAID}Item Raid: skipped (no mission ID)", flush=True)
        else:
            assert item_payload is not None
            # 明示的に mission_id をセット
            item_payload["mission_id"] = mission_id
            if verbose:
                print(f"\n{Emojis.STEP}Executing Item Raids (Stamina Limit)...", flush=True)
            client.sleep()
            run_item_raid(
                client,
                item_payload,
                account=account,
                max_iterations=item_max_iterations,
                status_check=False,
                verbose=verbose,
            )

    if _is_cancelled():
        return (hero_res, recovery_count, None), (None, None)

    # 3. Soul Shop Items (Non-Hero) + Town Shop (slots 2,4,5,6) + Pet Potion
    client.sleep()
    shop_res, shop_ex_info = run_hero_shopping(
        client,
        buy_soul_shop_items=True,
        hero_shop_ids=hero_shop_ids,
        buy_pet_potions=True,
        buy_town_shop_items=True,
        verbose=verbose,
    )

    if _is_cancelled():
        return (hero_res, recovery_count, None), (shop_res, shop_ex_info)

    ex_info = exchange_soul_stones(client, verbose=verbose) if exchange else None

    if status_check and not _is_cancelled():
        status = client.fetch_player_status()
        print_player_status(status)

    if verbose:
        print(f"\n{Emojis.FINISH}Daily Routine Completed.", flush=True)
    return (hero_res, recovery_count, ex_info), (shop_res, shop_ex_info)
