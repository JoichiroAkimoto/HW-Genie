"""Survival Campaign（キャンペーンの一日一回ミッション）を実行する。

対象は ``missionGetAll`` の ``id=219``（サバイバル）で、``triesSpent`` が 0 の
ときだけ挑戦できる。実行前に必ず ``missionGetAll`` を読み、既に挑戦済みなら
何も送らない。

``missionEnd`` の ``progress`` はサーバー側でクライアント戦闘ログとして検証
される（serverVersion 304 実測）。空配列・他アカウントのログ・手組みの値は
``Invalid battle`` になり、``triesSpent`` は消費されない。そのため進捗は
ゲーム内エンジンで計算する必要があり、本コマンドは既存の ToE と同じ
auth-server ブリッジ（userscript の ``BattlePresets`` / ``BattleInstantPlay``）
に計算を依頼する。ブリッジが応答しない場合は missionEnd を送らずに終了する
（挑戦回数は減らない）。

``stashClient`` は API 実行に不要なため送らない。
"""

from __future__ import annotations

import http.client
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable

from hw_genie.battle.engine import (
    BattleEstimate,
    BridgeError,
    JsBridgeBattleEngine,
    has_any_heroes,
)
from hw_genie.core.client import Emojis, HWClient, ResponseStatus
from hw_genie.core.signing import get_header

#: サバイバル（一日一回）のキャンペーンミッション ID。
DEFAULT_SURVIVAL_MISSION_ID = 219
#: ブリッジの既定 URL（userscript / auth-server と同じ）。
DEFAULT_BRIDGE_URL = "http://127.0.0.1:8765"
#: キャンペーン戦の既定バトル設定。MissionBattleThread の通常ミッション経路。
DEFAULT_BATTLE_CONFIG = "get_pve"


@dataclass
class SurvivalTeam:
    """missionStart に渡す保存チーム。"""

    heroes: list[int]
    pet: int | None = None
    favor: dict[str, int] = field(default_factory=dict)


@dataclass
class SurvivalResult:
    """1 アカウント分の実行結果。"""

    account: str
    mission_id: int = DEFAULT_SURVIVAL_MISSION_ID
    status: ResponseStatus = ResponseStatus.ERROR
    dry_run: bool = False
    tries_spent: int | None = None
    team: SurvivalTeam | None = None
    win: bool = False
    stars: int = 0
    error: str | None = None


def _mission_entry(client: HWClient, mission_id: int) -> dict[str, Any] | None:
    """``missionGetAll`` から対象ミッションの 1 件を返す（無ければ None）。"""
    res = client.mission_get_all()
    if not res.is_success:
        raise RuntimeError(f"missionGetAll failed: {res.error_name or res.status.value}")
    response = res.detail.get("response") if isinstance(res.detail, dict) else None
    if not isinstance(response, list):
        raise RuntimeError("missionGetAll returned an unexpected response (missing list)")
    for entry in response:
        if isinstance(entry, dict) and entry.get("id") == mission_id:
            return entry
    return None


def _tries_spent(entry: dict[str, Any] | None) -> int | None:
    """``triesSpent`` を読む。欠落・非数値は ``None``（判定不能）にする。

    判定不能を 0 とみなして実行してしまうと、既に挑戦済みのミッションへ
    誤って missionStart を送る可能性があるため、呼び出し側は ``None`` を
    エラー扱いする。
    """
    if not isinstance(entry, dict):
        return None
    try:
        return int(entry.get("triesSpent"))
    except (TypeError, ValueError):
        return None


def _load_mission_team(client: HWClient) -> SurvivalTeam:
    """``teamGetAll.mission`` と ``teamGetFavor.mission`` からチームを組み立てる。"""
    team_res = client.team_get_all()
    if not team_res.is_success:
        raise RuntimeError(f"teamGetAll failed: {team_res.error_name or team_res.status.value}")
    response = team_res.detail.get("response") if isinstance(team_res.detail, dict) else None
    if not isinstance(response, dict):
        raise RuntimeError("teamGetAll returned an unexpected response (missing response dict)")
    raw = response.get("mission")
    if not isinstance(raw, list) or not raw:
        raise RuntimeError("teamGetAll has no mission team; set one in the game first")

    heroes: list[int] = []
    pets: list[int] = []
    for value in raw:
        try:
            unit_id = int(value)
        except (TypeError, ValueError):
            raise RuntimeError(f"teamGetAll.mission contains a non-numeric id: {value!r}")
        if unit_id <= 0:
            raise RuntimeError(f"teamGetAll.mission contains a non-positive id: {unit_id}")
        if unit_id >= 6000:
            pets.append(unit_id)
        else:
            heroes.append(unit_id)
    if len(pets) > 1:
        raise RuntimeError(f"teamGetAll.mission must contain at most one pet (got {len(pets)})")
    if len(heroes) != 5:
        raise RuntimeError(f"teamGetAll.mission must contain exactly 5 heroes (got {len(heroes)})")
    pet = pets[0] if pets else None

    favor: dict[str, int] = {}
    favor_res = client.team_get_favor()
    if not favor_res.is_success:
        raise RuntimeError(f"teamGetFavor failed: {favor_res.error_name or favor_res.status.value}")
    if isinstance(favor_res.detail, dict):
        favor_response = favor_res.detail.get("response")
        if isinstance(favor_response, dict):
            raw_favor = favor_response.get("mission")
            if isinstance(raw_favor, dict):
                selected = {str(hero) for hero in heroes}
                for hero, patron in raw_favor.items():
                    try:
                        hero_id = str(int(hero))
                        patron_id = int(patron)
                    except (TypeError, ValueError):
                        continue
                    if hero_id in selected:
                        favor[hero_id] = patron_id
    missing = [hero for hero in heroes if str(hero) not in favor]
    if missing:
        print(
            f"  {Emojis.WARNING}teamGetFavor.mission has no entry for heroes {missing}; "
            "the mission will start without favor for them.",
            flush=True,
        )
    return SurvivalTeam(heroes=heroes, pet=pet, favor=favor)


def _bridge_health_ok(auth_server_url: str, timeout: float = 2.0) -> bool:
    """auth-server 自体が応答するか（userscript の接続までは判定しない）。"""
    url = auth_server_url.rstrip("/") + "/health"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return 200 <= int(resp.status) < 300
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
        return False


def _simulate_battle(
    battle: dict[str, Any],
    *,
    auth_server_url: str,
    user_id: str,
    timeout: float,
    engine_factory: Callable[..., JsBridgeBattleEngine] | None = None,
) -> BattleEstimate:
    factory = engine_factory or JsBridgeBattleEngine
    engine = factory(auth_server_url=auth_server_url, user_id=user_id, timeout=timeout)
    result = engine.calc(battle)
    if not isinstance(result, BattleEstimate):
        raise RuntimeError("battle engine returned an unexpected result")
    return result


def _embedded_response_error(detail: Any) -> str | None:
    """200 応答内の ``response.error``（missionStart / missionEnd 共通）を取り出す。"""
    if not isinstance(detail, dict):
        return None
    response = detail.get("response")
    if isinstance(response, dict):
        error = response.get("error")
        if error:
            return str(error)
    return None


def run_survival(
    client: HWClient,
    account: str,
    *,
    mission_id: int = DEFAULT_SURVIVAL_MISSION_ID,
    dry_run: bool = False,
    auth_server_url: str = DEFAULT_BRIDGE_URL,
    bridge_timeout: float = 120.0,
    battle_config: str = DEFAULT_BATTLE_CONFIG,
    engine_factory: Callable[..., JsBridgeBattleEngine] | None = None,
    confirm: bool = False,
) -> SurvivalResult:
    """サバイバルミッションを 1 回実行する。

    ``dry_run=True`` は可用性とチームの表示だけを行う。実行時は
    missionStart → ブリッジで progress 計算 → missionEnd の順に進み、
    progress を取得できなかった場合は missionEnd を送らない（挑戦回数を
    温存する）。
    """
    result = SurvivalResult(account=account, mission_id=mission_id, dry_run=dry_run)

    print(f"\n{Emojis.STEP}Survival Campaign (mission {mission_id})", flush=True)
    try:
        entry = _mission_entry(client, mission_id)
    except RuntimeError as exc:
        result.error = str(exc)
        print(f"  {Emojis.ERROR}{result.error}", flush=True)
        return result
    if entry is None:
        result.error = f"mission {mission_id} not found in missionGetAll"
        print(f"  {Emojis.ERROR}{result.error}", flush=True)
        return result

    tries = _tries_spent(entry)
    result.tries_spent = tries
    if tries is None:
        result.error = "could not read triesSpent from missionGetAll; refusing to start"
        print(f"  {Emojis.ERROR}{result.error}", flush=True)
        return result
    if tries > 0:
        result.status = ResponseStatus.SKIPPED
        print(f"  {Emojis.INFO}Already completed today (triesSpent={tries}). Skipping.", flush=True)
        return result
    print(f"  {Emojis.SUCCESS}Available (triesSpent=0)", flush=True)

    try:
        team = _load_mission_team(client)
    except RuntimeError as exc:
        result.error = str(exc)
        print(f"  {Emojis.ERROR}{result.error}", flush=True)
        return result
    result.team = team
    print(
        f"  {Emojis.INFO}Team: heroes={team.heroes} pet={team.pet} favor={team.favor}",
        flush=True,
    )

    if dry_run:
        result.status = ResponseStatus.SUCCESS
        print(f"  {Emojis.INFO}Dry-run: missionStart / missionEnd are not sent.", flush=True)
        return result

    if not confirm:
        try:
            answer = input(f"   {Emojis.WARNING}Run the survival mission now? [y/N] ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            result.status = ResponseStatus.SKIPPED
            result.error = "cancelled by user"
            print(f"  {Emojis.INFO}Cancelled; no request was sent.", flush=True)
            return result

    if not _bridge_health_ok(auth_server_url):
        result.error = (
            f"battle bridge is not reachable at {auth_server_url}; "
            "start auth-server and keep the game tab with the userscript open"
        )
        print(f"  {Emojis.ERROR}{result.error}", flush=True)
        return result

    user_id = get_header(client.headers, "x-auth-user-id")
    if not user_id:
        result.error = "x-auth-user-id is missing from the stored session"
        print(f"  {Emojis.ERROR}{result.error}", flush=True)
        return result

    client.sleep()
    start_res = client.mission_start(
        mission_id,
        team.heroes,
        pet=team.pet,
        favor=team.favor,
    )
    if not start_res.is_success:
        result.error = f"missionStart failed: {start_res.error_name or start_res.status.value}"
        print(f"  {Emojis.ERROR}{result.error}", flush=True)
        return result

    start_error = _embedded_response_error(start_res.detail)
    if start_error:
        result.error = f"missionStart returned an error: {start_error}"
        print(f"  {Emojis.ERROR}{result.error}", flush=True)
        return result

    response = start_res.detail.get("response") if isinstance(start_res.detail, dict) else None
    battle = dict(response) if isinstance(response, dict) else None
    if battle is None:
        result.error = "missionStart returned an unexpected response (missing battle)"
        print(f"  {Emojis.ERROR}{result.error}", flush=True)
        return result
    defenders = battle.get("defenders")
    attackers = battle.get("attackers")
    if (
        battle.get("seed") is None
        or not isinstance(defenders, list)
        or not isinstance(attackers, dict)
        or not attackers
    ):
        result.error = (
            "missionStart returned an unusable battle "
            "(missing seed, attackers, or defenders)"
        )
        print(f"  {Emojis.ERROR}{result.error}", flush=True)
        return result
    # CampaignMissionBattleThread falls back to the PvE config. The bridge
    # defaults non-ToE battles to the titan manual config, so pin it here.
    battle["battleConfig"] = battle_config
    print(
        f"  {Emojis.SUCCESS}Started (seed={battle.get('seed')}, "
        f"waves={len(defenders)})",
        flush=True,
    )

    print(f"  {Emojis.STEP}Calculating battle progress via {auth_server_url}...", flush=True)
    try:
        estimate = _simulate_battle(
            battle,
            auth_server_url=auth_server_url,
            user_id=user_id,
            timeout=bridge_timeout,
            engine_factory=engine_factory,
        )
    except BridgeError as exc:
        result.error = f"battle bridge failed: {exc}"
        print(f"  {Emojis.ERROR}{result.error}", flush=True)
        print(f"  {Emojis.INFO}missionEnd was not sent; the daily try is untouched.", flush=True)
        return result
    except Exception as exc:  # noqa: BLE001 - surface the bridge's real error
        result.error = f"battle simulation failed: {exc}"
        print(f"  {Emojis.ERROR}{result.error}", flush=True)
        print(f"  {Emojis.INFO}missionEnd was not sent; the daily try is untouched.", flush=True)
        return result

    if estimate.diag is not None or not has_any_heroes(estimate.progress):
        result.error = "battle bridge returned empty or dummy progress"
        if estimate.diag:
            result.error += f" ({estimate.diag})"
        print(f"  {Emojis.ERROR}{result.error}", flush=True)
        print(f"  {Emojis.INFO}missionEnd was not sent; the daily try is untouched.", flush=True)
        return result

    print(
        f"  {Emojis.INFO}Simulation: win={estimate.win} stars={estimate.stars} "
        f"rounds={len(estimate.progress)}",
        flush=True,
    )
    client.sleep()
    end_res = client.mission_end(
        mission_id,
        {"win": estimate.win, "stars": estimate.stars},
        estimate.progress,
    )
    if not end_res.is_success:
        result.error = f"missionEnd failed: {end_res.error_name or end_res.status.value}"
        print(f"  {Emojis.ERROR}{result.error}", flush=True)
        return result

    embedded_error = _embedded_response_error(end_res.detail)
    if embedded_error:
        result.error = f"missionEnd rejected the battle: {embedded_error}"
        print(f"  {Emojis.ERROR}{result.error}", flush=True)
        if embedded_error == "Invalid battle":
            print(
                f"  {Emojis.INFO}If the game updated, retry with a different "
                "--battle-config (e.g. get_missionBoss).",
                flush=True,
            )
        return result

    result.status = ResponseStatus.SUCCESS
    result.win = estimate.win
    result.stars = estimate.stars

    client.sleep()
    try:
        after = _mission_entry(client, mission_id)
    except RuntimeError as exc:
        result.status = ResponseStatus.ERROR
        result.error = f"missionEnd succeeded but the post-check failed: {exc}"
        print(f"  {Emojis.ERROR}{result.error}", flush=True)
        return result
    after_tries = _tries_spent(after)
    result.tries_spent = after_tries
    if after_tries is None:
        result.status = ResponseStatus.ERROR
        result.error = (
            "missionEnd succeeded but triesSpent could not be read; "
            "verify the mission in the game"
        )
        print(f"  {Emojis.ERROR}{result.error}", flush=True)
    elif after_tries == 0:
        result.status = ResponseStatus.ERROR
        result.error = (
            "missionEnd returned success but triesSpent is still 0; "
            "verify the mission in the game"
        )
        print(f"  {Emojis.ERROR}{result.error}", flush=True)
    else:
        print(f"  {Emojis.SUCCESS}Completed (triesSpent={after_tries})", flush=True)
    return result


def print_survival_result(result: SurvivalResult) -> None:
    """1 アカウント分の結果を 1 行で表示する。"""
    label = "DRY-RUN" if result.dry_run else result.status.value
    detail = ""
    if result.error:
        detail = f" - {result.error}"
    elif result.status == ResponseStatus.SUCCESS and not result.dry_run:
        detail = f" - win={result.win} stars={result.stars} triesSpent={result.tries_spent}"
    elif result.status == ResponseStatus.SKIPPED:
        detail = f" - triesSpent={result.tries_spent}"
    print(f"{Emojis.INFO}{result.account}: {label}{detail}", flush=True)
