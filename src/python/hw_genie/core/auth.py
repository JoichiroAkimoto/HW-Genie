import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, TypedDict, cast
import requests
from hw_genie.core.client import (
    AUTH_ERROR_NAMES,
    PlayerStatus,
    _refillable_energy,
    _safe_int,
    load_session_headers,
    session_not_found_message,
)
from hw_genie.core.repository import AccountData
from hw_genie.core.session_manager import SessionManager
from hw_genie.core.signing import (
    SIGNATURE_HEADER,
    ensure_json_content_type,
    get_header,
    is_invalid_signature_response,
    serialize_body,
    set_header,
    sign_headers,
)

logger = logging.getLogger(__name__)


class SessionData(TypedDict, total=False):
    headers: dict[str, str]
    status: str
    last_updated: str
    player: PlayerStatus
    message: str


def extract_headers_from_curl(curl_command: str) -> dict[str, str]:
    """curlコマンドから x-auth-* ヘッダーを抽出する"""
    headers = {}
    matches = re.findall(r"-H\s+['\"]([^'\"]+)['\"]", curl_command)
    for match in matches:
        if ":" in match:
            key, value = match.split(":", 1)
            key = key.strip().lower()
            if key.startswith("x-auth-"):
                headers[key] = value.strip()
        elif match.strip().lower().startswith("x-auth-"):
            key = match.strip().rstrip(";").lower()
            headers[key] = ""
    return headers


def extract_payload_from_curl(curl_command: str) -> dict[str, Any] | None:
    """curlコマンドから JSON ペイロードを抽出し、stashClient などの不要な命令のみを除去する"""
    payload_str = None
    match = re.search(r"--data(?:-raw)?\s+'({.*})'", curl_command, re.DOTALL)
    if not match:
        match = re.search(r"--data(?:-raw)?\s+\"({.*})\"", curl_command, re.DOTALL)
    if not match:
        match = re.search(r"--data(?:-raw)?\s+({.*})", curl_command, re.DOTALL)
    if match:
        payload_str = match.group(1).strip()
        if payload_str.endswith("'") or payload_str.endswith('"'):
            payload_str = payload_str[:-1].strip()
    if payload_str:
        try:
            full_payload = json.loads(payload_str)
            if "calls" in full_payload:
                noise_names = ["stashClient", "trackEvent", "billingGetLast"]
                filtered_calls = [c for c in full_payload["calls"] if c.get("name") not in noise_names]
                if filtered_calls:
                    return {"calls": filtered_calls}
            return full_payload
        except (ValueError, TypeError, AttributeError, RecursionError) as exc:
            logger.debug("extract_payload_from_curl: failed to parse JSON payload; ignoring (%s: %s)", type(exc).__name__, exc)
    return None


AUTH_EXPIRED_MESSAGE = "Session expired or invalid signature. Please update your curl or run auth-server."


def _unexpected_response_message(response: requests.Response) -> str:
    """JSON でない API レスポンスからユーザー向けエラーメッセージを組み立てる。"""
    text = (response.text or "").strip()
    if is_invalid_signature_response(text):
        return AUTH_EXPIRED_MESSAGE
    if text:
        return f"Unexpected response from API: {text[:200]}"
    return "Empty response from API"


def get_user_info(headers: dict[str, str]) -> SessionData:
    """ゲーム API からプレイヤー情報を取得する。

    失敗時は ``{"status": "error", "message": ...}`` を返す（変換対象はネットワーク・HTTP・
    JSON・応答構造の例外に限る。それ以外は呼び出し側に伝播する）。セッション失効
    （HTTP 401 / "Invalid signature" / ``InvalidSession`` エラー）は原因が
    特定できるメッセージで報告し、JSON でない応答は本文の一部を表示する。

    引数の ``headers`` は変更しない（request-id 更新・Content-Type 付与・署名は
    内部コピーに対して行う）。成功時の戻り値 ``headers`` には ``x-auth-signature``
    を含めない（署名は送信のたびに再計算するため保存する意味がない）。
    """
    # 呼び出し元（保存済みヘッダーを持つ dict）を書き換えないようコピーする。
    headers = dict(headers)
    url = "https://heroes-wb.nextersglobal.com/api/"
    payload = {"calls": [{"name": "userGetInfo", "args": {}, "ident": "body"}, {"name": "arenaGetAll", "args": {}, "ident": "arena"}]}
    try:
        # 保存済みヘッダーのキーは大小が混ざり得るため大小文字を無視して読み、
        # 数値でない値（空文字・"abc" 等）は既定値で補う。
        set_header(
            headers,
            "x-request-id",
            str(_safe_int(get_header(headers, "x-request-id"), 100) + 1),
        )
        body = serialize_body(payload)
        ensure_json_content_type(headers)
        # 署名は body と x-request-id に紐づくため、送信直前に毎回計算する。
        sign_headers(headers, body)
        response = requests.post(url, headers=headers, data=body.encode("utf-8"), timeout=15)
        if response.status_code == 401:
            return {"status": "error", "message": AUTH_EXPIRED_MESSAGE}
        try:
            response.raise_for_status()
        except requests.HTTPError as exc:
            # 403 などで本文が "Invalid signature" の場合はセッション失効として
            # 報告する（HTTPError の str() だけでは原因が伝わらない）。
            error_text = getattr(exc.response, "text", "") or ""
            if is_invalid_signature_response(error_text):
                return {"status": "error", "message": AUTH_EXPIRED_MESSAGE}
            raise
        try:
            res_data = response.json()
        except ValueError:
            return {"status": "error", "message": _unexpected_response_message(response)}
        if isinstance(res_data, dict):
            error = res_data.get("error")
            error_name = error.get("name") if isinstance(error, dict) else error
            if str(error_name) in AUTH_ERROR_NAMES:
                return {"status": "error", "message": AUTH_EXPIRED_MESSAGE}
        if "results" in res_data and isinstance(res_data["results"], list):
            user_info: dict[str, Any] = {}
            arena_info: dict[str, Any] = {}
            for item in res_data["results"]:
                if not isinstance(item, dict):
                    raise TypeError("malformed result item")
                ident = item["ident"]
                if ident not in ("body", "arena"):
                    continue
                result = item["result"]
                if not isinstance(result, dict):
                    raise TypeError("malformed result payload")
                entry_response = result.get("response")
                if not isinstance(entry_response, dict):
                    raise TypeError("malformed result response")
                if ident == "body":
                    user_info = entry_response
                else:
                    arena_info = entry_response
            player_data = {
                "id": user_info.get("id"),
                "name": user_info.get("name"),
                "level": user_info.get("level"),
                "gold": user_info.get("gold"),
                "gems": user_info.get("starMoney"),
                "energy": _refillable_energy(user_info),
                "arena_rank": arena_info.get("arenaPlace"),
                "grand_rank": arena_info.get("grandPlace"),
                "timezone": user_info.get("timeZone"),
                "next_day_ts": user_info.get("nextDayTs"),
            }
            player = PlayerStatus.from_dict(player_data)
            # 署名はリクエスト毎に再計算する使い捨ての値なので保存しない。
            # Content-Type は正しい値なので残す（除外するのは署名のみ）。
            stored_headers = {
                key: value
                for key, value in headers.items()
                if key.lower() != SIGNATURE_HEADER
            }
            return {"headers": stored_headers, "status": "success", "last_updated": datetime.now(timezone.utc).isoformat(), "player": player}
        return {"status": "error", "message": "API error"}
    except (requests.RequestException, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError) as e:
        return {"status": "error", "message": str(e)}


def save_session(data: SessionData, account: str = "default") -> None:
    payload: dict[str, Any] = cast(dict[str, Any], data)
    player = payload.get("player")
    if player is not None and hasattr(player, "to_dict"):
        payload = {**payload, "player": player.to_dict()}
    SessionManager.save(account, cast(AccountData, payload))


def load_session(account: str = "default") -> SessionData | None:
    loaded: dict[str, Any] = cast(dict[str, Any], SessionManager.load(account))
    if not loaded:
        return None

    # PlayerStatus オブジェクトへの変換
    if "player" in loaded and isinstance(loaded["player"], dict):
        loaded["player"] = PlayerStatus.from_dict(loaded["player"])
    return cast(SessionData, loaded)


def update_session_with_headers(headers: dict[str, str], account_alias: str | None = None) -> SessionData:
    info = get_user_info(headers)
    if info["status"] == "success":
        player_name = info["player"].name
        save_session(info, player_name)
        # 別名（-a）が明示されていて実名と異なる場合のみ追加保存する。
        # None / "default"（旧エイリアス）は「別名なし＝実名のみ」として扱う。
        if account_alias and account_alias != "default" and account_alias != player_name:
            save_session(info, account_alias)
    return info


def _refresh_one(account: str) -> str | None:
    """Fetch fresh status for a single account; returns an error message or None."""
    headers = load_session_headers(account)
    if not headers:
        return session_not_found_message(account)
    info = get_user_info(headers)
    if info["status"] != "success":
        return f"{account}: {info.get('message', 'API error')}"
    # 対象アカウントへ 1 書き込みのみ（--fresh の並列更新ではアカウント 1 件
    # につき 1 書き込みに抑え、WAL 競合の機会と途中終了時のアカウント名
    # 書き換えを防ぐ）。
    # 旧 "default" エイリアスは実名へリネームする: player_id は UNIQUE 制約の
    # ため、実名で保存すると同じ行の alias が実名に更新される。
    if account == "default":
        save_session(info, info["player"].name)
    else:
        save_session(info, account)
    return None


def refresh_all_accounts(
    accounts: list[str], max_parallel: int = 4
) -> list[tuple[str, str | None]]:
    """Fetch the latest player status for ``accounts`` from the game API (parallel).

    Each account is refreshed and persisted to the DB independently; a failure
    (expired session, network error, ...) is captured as an error message
    instead of aborting the other accounts.

    Args:
        max_parallel: 同時実行の上限。既定 4。``cmd_auth`` はこの既定値でなく
            ``runner.resolve_max_parallel``（``HW_MAX_PARALLEL`` を尊重）
            から導出した値を渡す。

    Returns:
        list of ``(account, error_message_or_None)``.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    if not accounts:
        return []
    workers = max(1, min(max_parallel, len(accounts)))
    results: list[tuple[str, str | None]] = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_refresh_one, acc): acc for acc in accounts}
        for fut in as_completed(futures):
            acc = futures[fut]
            try:
                err = fut.result()
            except Exception as exc:  # noqa: BLE001 - isolate per-account failures
                # 空メッセージの例外でも失敗として扱えるよう例外型名を併記する
                err = str(exc) or type(exc).__name__
            results.append((acc, err))
    return results
