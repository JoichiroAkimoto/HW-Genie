from dataclasses import dataclass
from typing import Any

from hw_genie.core.library import id_label
from hw_genie.core.client import (
    Emojis,
    ErrorName,
    ExchangeInfo,
    HWClient,
    ResponseStatus,
)
from hw_genie.core.utils import print_player_status


# デフォルトのミッションリスト
DEFAULT_HERO_MISSION_IDS = [
    1,
    5,
    10,
    11,
    16,
    20,
    25,
    26,
    31,
    35,
    40,
    41,
    46,
    50,
    55,
    57,
    61,
    65,
    70,
    72,
    76,
    80,
    85,
    86,
    91,
    95,
    100,
    101,
    106,
    110,
    115,
    116,
    121,
    125,
    130,
    131,
    136,
    140,
    146,
    151,
    155,
    161,
    166,
    170,
    177,
    181,
    185,
    193,
    198,
    203,
    204,
    205,
    209,
    214,
]


@dataclass
class MissionResult:
    id: int
    status: ResponseStatus
    name: str | None = None


def is_stamina_error(error_name: str | None, detail: Any) -> bool:
    if error_name == ErrorName.NOT_ENOUGH_STAMINA:
        return True
    if error_name == ErrorName.NOT_ENOUGH:
        desc = detail.get("description", "") if isinstance(detail, dict) else str(detail)
        if "Has" in desc and "need" in desc:
            return True
        if "Refillable" in desc:
            return True
    return False


def is_limit_reached_error(error_name: str | None, detail: Any) -> bool:
    if error_name == ErrorName.LIMIT_REACHED:
        return True
    if error_name == ErrorName.NOT_ENOUGH:
        desc = detail.get("description", "") if isinstance(detail, dict) else str(detail)
        if "Tries" in desc:
            return True
    return False


def _is_cancelled() -> bool:
    from hw_genie.runner import is_cancelled

    return bool(is_cancelled())


def exchange_soul_stones(
    client: HWClient, *, verbose: bool = True
) -> ExchangeInfo | None:
    """Exchange leftover soul stones and report the result.

    In compact mode the line is only shown when stones were actually
    exchanged; verbose mode keeps the heading and the zero-stone line.
    """
    if verbose:
        print(f"\n{Emojis.STEP}Exchanging Soul Stones", flush=True)
    ex_res = client.exchange_stones()
    info = ex_res.exchange_info
    if info is not None and (verbose or info.stones > 0):
        indent = "  " if verbose else ""
        print(
            f"{indent}{Emojis.SOUL_STONE}Soul Stones Exchanged: {info.stones} stones",
            flush=True,
        )
    return info


def run_hero_raid(
    client_or_headers: HWClient | dict[str, str],
    mission_ids: list[int] | int | None = None,
    times: int = 3,
    allow_recovery: bool = True,
    *,
    status_check: bool = True,
    exchange: bool = True,
    verbose: bool = True,
) -> tuple[list[MissionResult], int, ExchangeInfo | None]:
    """Run hero raids and return ``(results, recovery_count, exchange_info)``.

    ``status_check=False`` skips the final player-status fetch/print,
    ``exchange=False`` skips soul-stone exchange (callers exchange once at the
    end of the routine), and ``verbose=False`` prints only a compact summary
    plus failure details.
    """
    if isinstance(client_or_headers, dict):
        from hw_genie.core.client import HWClient

        client = HWClient(client_or_headers)
    else:
        client = client_or_headers

    # mission_ids が None または空リストの場合、デフォルトリストを使用
    if mission_ids is None or (isinstance(mission_ids, list) and len(mission_ids) == 0):
        mission_ids = DEFAULT_HERO_MISSION_IDS

    if isinstance(mission_ids, int):
        mission_ids = [mission_ids]

    if _is_cancelled():
        return [], 0, None

    results: list[MissionResult] = []
    total_recovery_count = 0

    if verbose:
        print(f"\n{Emojis.STEP}Executing Hero Raids", flush=True)

    # 実行前に各ミッションのクリア状況を取得してスキップ判定
    mission_status = {}
    if verbose:
        print(f"{Emojis.STEP}Checking mission status...", flush=True)
    status_res = client.mission_get_all()
    if status_res.is_success and isinstance(status_res.detail, dict):
        missions = status_res.detail.get("response", [])
        if isinstance(missions, list):
            for m in missions:
                if not isinstance(m, dict):
                    continue
                mid = m.get("id")
                tries = m.get("triesSpent")
                if (
                    isinstance(mid, int)
                    and not isinstance(mid, bool)
                    and isinstance(tries, int)
                    and not isinstance(tries, bool)
                ):
                    mission_status[mid] = tries

    for m_id in mission_ids:
        if _is_cancelled():
            break
        tries_spent = mission_status.get(m_id, 0)
        if tries_spent > 0:
            if verbose:
                print(f"  {Emojis.INFO}Skipping Mission ID: {id_label('mission', m_id)} (Already completed today)", flush=True)
            results.append(MissionResult(id=m_id, status=ResponseStatus.SKIPPED))
            continue

        payload = client.build_mission_payload(m_id, times)
        stamina_recovered_for_this_mission = False

        while True:
            if _is_cancelled():
                break
            if verbose:
                print(f"{Emojis.STEP}Executing Raid for Mission ID: {id_label('mission', m_id)}...", flush=True)
            res = client.call(payload)

            if not res.is_success:
                error_name = res.error_name
                detail = res.detail

                if is_stamina_error(error_name, detail):
                    if not allow_recovery:
                        if verbose:
                            print(f"  {Emojis.ERROR}Stamina deficiency detected.", flush=True)
                        results.append(MissionResult(id=m_id, status=ResponseStatus.STAMINA_ERROR))
                        break
                    if stamina_recovered_for_this_mission:
                        if verbose:
                            print(f"  {Emojis.ERROR}Continuous stamina deficiency. Stopping for safety.", flush=True)
                        results.append(MissionResult(id=m_id, status=ResponseStatus.STAMINA_ERROR))
                        break
                    if verbose:
                        print(f"  {Emojis.RECOVERY}Not enough stamina. Recovering...", flush=True)
                    recovery_res = client.recover_stamina(lib_id=17, amount=1)
                    if recovery_res.is_success:
                        if verbose:
                            print(f"  {Emojis.RECOVERY}Stamina recovered! Retrying...", flush=True)
                        stamina_recovered_for_this_mission = True
                        total_recovery_count += 1
                        client.sleep()
                        continue
                    else:
                        if verbose:
                            print(f"  {Emojis.ERROR}Recovery failed.", flush=True)
                        results.append(MissionResult(id=m_id, status=ResponseStatus.STAMINA_ERROR))
                        break

                if is_limit_reached_error(error_name, detail):
                    if verbose:
                        print(f"  Result: {Emojis.WARNING}Daily limit reached", flush=True)
                    results.append(MissionResult(id=m_id, status=ResponseStatus.LIMIT_REACHED))
                    break
                else:
                    if verbose:
                        print(f"  Result: {Emojis.ERROR}Error - {error_name}", flush=True)
                    results.append(MissionResult(id=m_id, status=ResponseStatus.ERROR, name=error_name))
                    break
            else:
                if verbose:
                    print(f"  Result: {Emojis.SUCCESS}Success", flush=True)
                results.append(MissionResult(id=m_id, status=ResponseStatus.SUCCESS))
                break
        if _is_cancelled():
            break
        client.sleep()

    cancelled = _is_cancelled()
    ex_info = (
        exchange_soul_stones(client, verbose=verbose)
        if exchange and not cancelled
        else None
    )

    # Summary
    success_ids = [r.id for r in results if r.status == ResponseStatus.SUCCESS]
    limit_ids = [r.id for r in results if r.status == ResponseStatus.LIMIT_REACHED]
    skipped_ids = [r.id for r in results if r.status == ResponseStatus.SKIPPED]
    failed_results = [r for r in results if r.status not in [
        ResponseStatus.SUCCESS, ResponseStatus.LIMIT_REACHED, ResponseStatus.SKIPPED
    ]]
    error_ids = [r.id for r in failed_results]

    if verbose:
        print(f"\n{Emojis.FINISH}--- Hero Raid Results Summary ---", flush=True)
        print(f"  {Emojis.SUCCESS}Successfully Completed: {len(success_ids)} missions", flush=True)
        print(f"  {Emojis.WARNING}Daily Limit Reached: {len(limit_ids)} missions", flush=True)
        if skipped_ids:
            print(f"  {Emojis.INFO}Skipped (Already Completed): {len(skipped_ids)} missions", flush=True)
        if error_ids:
            print(f"  {Emojis.ERROR}Failed/Stopped: {len(error_ids)} missions", flush=True)
        print(f"  {Emojis.RECOVERY}Total Stamina Recoveries: {total_recovery_count} times", flush=True)
    else:
        not_enough_results = [
            r
            for r in failed_results
            if (r.name or getattr(r.status, "value", r.status))
            == ErrorName.NOT_ENOUGH
        ]
        detail_results = [
            r
            for r in failed_results
            if (r.name or getattr(r.status, "value", r.status))
            != ErrorName.NOT_ENOUGH
        ]
        not_enough_note = (
            f" (NotEnough: {len(not_enough_results)})" if not_enough_results else ""
        )
        recovery_note = f" (recoveries: {total_recovery_count})" if total_recovery_count else ""
        print(
            f"{Emojis.HERO_RAID}Hero Raid: {len(success_ids)} success, "
            f"{len(limit_ids)} limit, {len(skipped_ids)} skipped, "
            f"{len(detail_results)} failed{recovery_note}{not_enough_note}",
            flush=True,
        )
        if detail_results:
            details = ", ".join(
                f"{id_label('mission', r.id)} ({r.name or getattr(r.status, 'value', r.status)})"
                for r in detail_results
            )
            print(f"{Emojis.ERROR}Hero Raid failures: {details}", flush=True)

    # Status
    if status_check and not cancelled:
        status = client.fetch_player_status()
        print_player_status(status)

    return results, total_recovery_count, ex_info
