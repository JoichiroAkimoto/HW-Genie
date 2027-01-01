from typing import Any

from hw_genie.core.client import Emojis, ErrorName, HWClient, resolve_account
from hw_genie.core.library import id_label
from hw_genie.core.utils import print_player_status
from hw_genie.core.session_manager import SessionManager


def _is_cancelled() -> bool:
    from hw_genie.runner import is_cancelled

    return bool(is_cancelled())


def run_item_raid(
    client_or_headers: HWClient | dict[str, str],
    payload_template: dict[str, Any],
    max_iterations: int = 9999,
    account: str | None = None,
    *,
    status_check: bool = True,
    verbose: bool = True,
) -> None:
    """Run item raids up to ``max_iterations`` or stamina/limit stop.

    ``status_check=False`` skips the final player-status fetch/print and
    ``verbose=False`` suppresses per-iteration lines (one summary line plus
    failure details remain).
    """
    if _is_cancelled():
        return
    if isinstance(client_or_headers, dict):
        client = HWClient(client_or_headers)
        # プレイヤー名を取得してアカウント名として使用
        try:
            status = client.fetch_player_status()
            actual_account = status.name
        except Exception:
            actual_account = None

        account = account or actual_account or resolve_account(None)
    else:
        client = client_or_headers
        account = account or resolve_account(None)

    # ミッションIDの決定: payload_template > SessionManager
    mission_id = payload_template.get("mission_id")

    # payload_template の calls からも取得を試みる (curl データ対応)
    if not mission_id:
        for call in payload_template.get("calls", []):
            if call.get("name") == "missionRaid":
                mission_id = call["args"].get("id")
                break

    if mission_id:
        SessionManager.set_last_mission_id(mission_id, account=account)
    else:
        mission_id = SessionManager.get_last_mission_id(account=account)
        # payload_template にも反映しておく
        payload_template["mission_id"] = mission_id

    # ペイロードに calls がない場合、デフォルトの missionRaid ペイロードを生成する
    if not payload_template.get("calls") and mission_id:
        payload_template["calls"] = [
            {
                "name": "missionRaid",
                "args": {"id": mission_id, "times": 10},
                "context": {"actionTs": 0},
                "ident": "body",
            }
        ]

    if verbose:
        print(
            f"\n{Emojis.START}Starting Item Raid (Max: {max_iterations}, "
            f"Mission ID: {id_label('mission', mission_id) if mission_id else mission_id})...",
            flush=True,
        )

    success_count = 0
    stop_reason: str | None = None
    failure: tuple[str | None, str] | None = None
    for i in range(max_iterations):
        if _is_cancelled():
            stop_reason = "cancelled"
            break
        if verbose:
            print(f"{Emojis.STEP}Iteration {i + 1}: Executing Request...", end=" ", flush=True)

        payload = client.prepare_item_payload(payload_template)

        # mission_id がある場合は、ペイロードの適切な場所に埋め込む必要がある
        if mission_id:
            for call in payload.get("calls", []):
                if call.get("name") == "missionRaid":
                    call["args"]["id"] = mission_id

        res = client.call(payload)

        if res.is_success:
            if verbose:
                print(f"{Emojis.SUCCESS}Success", flush=True)
            success_count += 1
        elif res.error_name in ["notEnoughStamina", "limitReached"]:
            stop_reason = res.error_name
            if verbose:
                print(f"{Emojis.WARNING}Stopping: {res.error_name}", flush=True)
            break
        else:
            detail_msg = f": {res.detail}" if res.detail else ""
            failure = (res.error_name, detail_msg)
            if verbose:
                print(f"{Emojis.ERROR}Failed ({res.error_name}){detail_msg}", flush=True)
            break

        client.sleep()

    if verbose:
        print(f"\n{Emojis.FINISH}Item Raid Completed. {success_count} successful raids.", flush=True)
    else:
        summary = f"{Emojis.ITEM_RAID}Item Raid: {success_count} successful raid(s)"
        stopped = stop_reason
        if stopped is None and failure is not None and failure[0] == ErrorName.NOT_ENOUGH:
            stopped = failure[0]
        if stopped:
            summary += f" (stopped: {stopped})"
        print(summary, flush=True)
        if failure is not None and failure[0] != ErrorName.NOT_ENOUGH:
            print(f"{Emojis.ERROR}Item Raid failed ({failure[0]}){failure[1]}", flush=True)

    # Status
    if status_check and not _is_cancelled():
        status = client.fetch_player_status()
        print_player_status(status)
