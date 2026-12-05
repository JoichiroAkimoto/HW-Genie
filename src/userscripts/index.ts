// ==UserScript==
// @name         HW-Genie Auth Capture
// @namespace    https://github.com/JoichiroAkimoto/HW-Genie
// @version      1.0.38
// @description  Automatically capture auth headers and send to HW-Genie auth server
// @author       JoichiroAkimoto
// @license      MIT
// @supportURL   https://github.com/JoichiroAkimoto/HW-Genie/issues
// @icon         https://joichiroakimoto.github.io/HW-Genie/assets/hw-genie-icon.png
// @match        https://www.hero-wars.com/*
// @match        https://heroes-wb.nextersglobal.com/*
// @grant        none
// @run-at       document-start
// @downloadURL  __DOWNLOAD_URL__
// @updateURL    __UPDATE_URL__
// ==/UserScript==

/**
 * Build: Run `bash build.sh` in this directory. It extracts the metadata
 * block above, bundles this file with `bun build`, and writes
 * `dist/hw-genie-auth-capture.user.js`. Pass --inject-download-url /
 * --inject-update-url to set @downloadURL / @updateURL individually.
 *
 * @downloadURL / @updateURL はどちらも releases/latest/download/... を指す。
 * （更新適用時に @downloadURL から再取得するスクリプトマネージャーでも確実に更新するため）
 *
 * 既知の制限: このスクリプトは XHR (setRequestHeader) 経由のリクエストのみ
 * ヘッダーを捕捉する。v1.0.3 で実装された window.fetch / Request ヘッダー捕捉
 * (interceptFetch / collectHeaders) は、同じページで動く他ユーザースクリプト
 * （例: HW Goodwin）の fetch ラッパーと競合して UI を壊すため削除した。
 * したがってゲームが fetch のみで API を呼ぶ環境では認証ヘッダーを捕捉できず、
 * 認証サーバーへの送信は行われない（v1.0.2 と同じ挙動）。
 *
 * セッション失効時 (HTTP 401 / auth・InvalidSession エラー / "Invalid signature"
 * テキスト) は XHR レスポンス監視で検知して location.reload() で自動回復する
 * （RELOAD_COOLDOWN_MS クールダウン・RELOAD_WINDOW_MS 間に
 * MAX_RELOADS_PER_WINDOW 回上限）。localStorage の
 * hw-genie-auto-reload-disabled が "1" なら kill-switch として検知しても
 * リロードせずログのみにする。localStorage が読めない場合も "1" 相当として
 * リロードしない（fail-closed: 読めない＝止める）。sessionStorage が使えない
 * 環境では自動リロードは動作しない（suppress。メモリ代替でリロードしない）。
 */

// XHR インターセプタは共有モジュールに分離し、テストから本番コードを
// 直接検証できるようにする（詳細は xhr-interceptor.ts を参照）。
import { isApiUrl, installXhrInterceptor } from "./xhr-interceptor";
// セッション送信の状態機械も純関数モジュールに分離（詳細は session.ts）。
import {
  SIGNATURE_HEADER_KEY,
  markSendFailure,
  markSendSuccess,
  pollAndMaybeSend,
} from "./session";

// 認証サーバーへの送信クライアント（fetch 注入可能。テストから検証）。
import { sendHeadersToServer } from "./auth-client";
import type { SendResult } from "./auth-client";
import type { SessionState } from "./session";
// セッション失効時の自動リロード判定（純関数モジュール。詳細は auth-recovery.ts）。
import {
  DISABLE_KEY,
  STORAGE_KEY,
  createApiResponseHandler,
  isAutoReloadDisabled,
} from "./auth-recovery";
// 時刻リロードの判定（純関数モジュール。詳細は reload-schedule.ts）。
import {
  evaluateScheduledReload,
  parseReloadSchedule,
} from "./reload-schedule";
import type { ReloadSchedule } from "./reload-schedule";
// ToE ブリッジ: Titan Arena のバトル計算を本物のゲームエンジンに委譲する
// ポーラー。DEV 版でのみ有効（通常版は TOE_ENABLED=false で不実行。
// Goodwin 干渉の分離 #134）。auth server の /toe/* キューを介して
// Python CLI から依頼される。
// document-start ですぐトラップだけ仕掛け、XHR フック等は従来通り idle 相当
// まで遅延させる（HW Goodwin 共存のため）。
import { AUTH_USER_ID_STORAGE_KEY, ensureEngineBridge, installToeBridge } from "./toe-bridge";

(() => {
  "use strict";

  const AUTH_SERVER_URL = "http://localhost:8765";
  // The game attaches exactly these six x-auth-* headers to its API requests.
  // A session is only sent once all of them have been captured, so partial
  // sessions (e.g. during a re-login) are never pushed to the auth server.
  const REQUIRED_HEADER_KEYS = [
    "x-auth-application-id",
    "x-auth-network-ident",
    "x-auth-session-id",
    SIGNATURE_HEADER_KEY,
    "x-auth-token",
    "x-auth-user-id",
  ];
  const POLL_INTERVAL_MS = 500;
  // After a failed send, retry with exponential backoff (x2 per failure) so a
  // temporarily unreachable auth server does not cause a hot retry loop.
  const MAX_BACKOFF_MS = 30000;
  // 成功後のバックオフ基準間隔。dedupe は x-auth-signature を除外した
  // シリアライズで判定するため、署名のローテーションでは再送されず、実セッション
  // 値が不変な安静状態ではページロード時に 1 回の送信で止まる。token 等の実
  // セッション値の変化時は dedupe 不一致で再送される。サーバー障害からの復旧
  // リトライ自体は指数バックオフ（MAX_BACKOFF_MS まで増加）で制御され、この値は
  // 成功直後にヘッダー値が変化した場合の次回送信を 2 秒まで抑える最小送信間隔
  // として機能する（再ログイン直後の即送信は未確定バックオフで 500ms に戻る）。
  const MIN_SEND_INTERVAL_MS = 2000;
  // x-auth-* keys not seen for this long are pruned. A re-login changes the
  // header key set (and values); without pruning, keys from an old session
  // would be merged into the new one forever and every send would fail.
  const STALE_KEY_TTL_MS = 5000;
  // Every required header must have been observed within this window before a
  // send, so a mid-transition mix of old and new keys cannot be pushed.
  const FRESH_WINDOW_MS = 2 * POLL_INTERVAL_MS;
  // Bounded timeout for the (local) auth server calls so a stalled fetch can
  // never wedge `sending` and block re-captures after a re-login.
  const FETCH_TIMEOUT_MS = 5000;
  // 時刻リロードの判定間隔。背景タブではタイマーが間引かれることがあるため、
  // 境界を過ぎた後の catch-up も同じ判定で拾う。
  const SCHEDULE_CHECK_INTERVAL_MS = 60_000;
  const SCHEDULE_STORAGE_PREFIX = "hw-genie-reload-schedule:";
  const LAST_HANDLED_STORAGE_PREFIX = "hw-genie-reload-last-handled:";
  const ACTIVE_SCHEDULE_USER_KEY = "hw-genie-reload-user-id";
  // このページのロード時刻。前ページのキャッシュで過去の境界を catch-up
  // しないための基準（ページロード自体が最新化を兼ねる）。
  const PAGE_LOADED_AT_MS =
    typeof performance !== "undefined" && Number.isFinite(performance.timeOrigin)
      ? performance.timeOrigin
      : Date.now();

  // セッション状態は単一の SessionState オブジェクトで管理する。
  // pollAndMaybeSend / markSendSuccess / markSendFailure はこのオブジェクトを
  // 破壊的に更新するため、クロージャ変数への手動コピー（反映漏れのバグ源）が
  // 不要になる。
  const state: SessionState = {
    headersCaptured: null,
    lastSeenAt: {},
    lastCaptureAt: 0,
    lastSentJson: null,
    pendingIdentityJson: null,
    lastAttemptedIdentityJson: null,
    backoffMs: POLL_INTERVAL_MS,
    lastAttemptAt: 0,
  };
  let sending = false;
  // 時刻リロードの状態。アカウントごとのスケジュールは localStorage に、
  // 処理済み境界はタブ単位の sessionStorage に保存する。
  let currentSchedule: ReloadSchedule | null = null;
  let currentUserId: string | null = null;
  let serverOffsetMs = 0;
  let reloading = false;

  function log(msg: string, ...args: unknown[]) {
    console.log(`[HW-Genie] ${msg}`, ...args);
  }

  function applySchedule(
    userId: string,
    schedule: ReloadSchedule,
    persist: boolean,
  ): void {
    currentUserId = userId;
    currentSchedule = schedule;
    // キャッシュ済みスケジュールの server_now は受信時刻ではないため、
    // 時計ずれ補正には使わない（使うと現在時刻が過去に固定される）。
    serverOffsetMs =
      persist && schedule.server_now !== undefined
        ? schedule.server_now * 1000 - Date.now()
        : 0;
    if (persist) {
      try {
        localStorage.setItem(
          SCHEDULE_STORAGE_PREFIX + userId,
          JSON.stringify(schedule),
        );
      } catch {}
      try {
        sessionStorage.setItem(ACTIVE_SCHEDULE_USER_KEY, userId);
      } catch {}
    }
    const reset = schedule.game_day_reset_at
      ? new Date(schedule.game_day_reset_at * 1000).toISOString()
      : "none";
    const event = new Date(schedule.event_update_at * 1000).toISOString();
    log(
      `Reload schedule: game_day=${reset}, event=${event}, margin=${schedule.margin_seconds}s`,
    );
  }

  function restoreCachedSchedule(): void {
    let userId: string | null = null;
    try {
      userId = sessionStorage.getItem(ACTIVE_SCHEDULE_USER_KEY);
    } catch {
      return;
    }
    if (!userId) {
      return;
    }
    let raw: string | null = null;
    try {
      raw = localStorage.getItem(SCHEDULE_STORAGE_PREFIX + userId);
    } catch {
      return;
    }
    if (!raw) {
      return;
    }
    try {
      const schedule = parseReloadSchedule(JSON.parse(raw));
      if (schedule) {
        applySchedule(userId, schedule, false);
        log("Restored cached reload schedule.");
      }
    } catch {}
  }

  function readLastHandled(userId: string): number | null {
    try {
      const raw = sessionStorage.getItem(LAST_HANDLED_STORAGE_PREFIX + userId);
      if (raw === null) {
        return 0;
      }
      const value = Number(raw);
      return Number.isFinite(value) && value >= 0 ? Math.floor(value) : 0;
    } catch {
      return null;
    }
  }

  function writeLastHandled(userId: string, boundary: number): boolean {
    try {
      sessionStorage.setItem(
        LAST_HANDLED_STORAGE_PREFIX + userId,
        String(boundary),
      );
      return true;
    } catch {
      return false;
    }
  }

  function isScheduledReloadDisabled(): boolean {
    try {
      return isAutoReloadDisabled(localStorage.getItem(DISABLE_KEY));
    } catch {
      // 読めない＝止める（既存のセッション失効リロードと同じ fail-closed）。
      return true;
    }
  }

  function checkScheduledReload(): void {
    if (reloading || currentSchedule === null || currentUserId === null) {
      return;
    }
    if (isScheduledReloadDisabled()) {
      return;
    }
    const lastHandled = readLastHandled(currentUserId);
    if (lastHandled === null) {
      log("Scheduled reload suppressed: sessionStorage unavailable.");
      return;
    }
    const decision = evaluateScheduledReload(
      currentSchedule,
      Date.now() + serverOffsetMs,
      lastHandled,
      false,
      PAGE_LOADED_AT_MS + serverOffsetMs,
    );
    if (decision.action !== "reload" || decision.boundary === null) {
      return;
    }
    if (!writeLastHandled(currentUserId, decision.boundary)) {
      log("Scheduled reload suppressed: cannot persist handled boundary.");
      return;
    }
    reloading = true;
    const reason = decision.next?.reason ?? "unknown";
    const boundary = new Date(decision.boundary * 1000).toISOString();
    log(`Scheduled reload (${reason}) for boundary ${boundary}. Reloading...`);
    location.reload();
  }

  function startScheduledReloads(): void {
    restoreCachedSchedule();
    setInterval(checkScheduledReload, SCHEDULE_CHECK_INTERVAL_MS);
    document.addEventListener("visibilitychange", checkScheduledReload);
    window.addEventListener("focus", checkScheduledReload);
    checkScheduledReload();
  }

  function captureHeaders(name: string, value: string): void {
    const lowerName = name.toLowerCase();
    if (!lowerName.startsWith("x-auth-")) {
      return;
    }
    if (!state.headersCaptured) {
      state.headersCaptured = {};
    }
    state.headersCaptured[lowerName] = value;
    state.lastSeenAt[lowerName] = Date.now();
    state.lastCaptureAt = Date.now();
    if (lowerName === "x-auth-user-id") {
      try {
        // Shared with the ToE bridge's live own-tab guard (toe-bridge.ts).
        localStorage.setItem(AUTH_USER_ID_STORAGE_KEY, value);
      } catch {}
    }
  }

  async function sendHeaders(
    headers: Record<string, string>,
  ): Promise<SendResult> {
    const result = await sendHeadersToServer(
      AUTH_SERVER_URL,
      headers,
      FETCH_TIMEOUT_MS,
    );
    if (!result.ok) {
      const reason = result.reason ?? "unknown";
      // サーバー側の失敗理由（セッション失効など）まで出さないと原因が分からない。
      log(
        result.detail
          ? `Failed to send auth headers to server (${reason}): ${result.detail}`
          : `Failed to send auth headers to server (${reason}).`,
      );
    } else {
      log(`Auth headers sent (Player: ${result.playerName ?? "unknown"})`);
    }
    return result;
  }

  function trySend(): void {
    if (sending) {
      return;
    }
    const now = Date.now();
    // セッション状態の判定と送信準備は pollAndMaybeSend に委譲（session.ts）。
    // state オブジェクトは破壊的に更新されるため、クロージャへの手動反映は
    // 不要（反映漏れバグのクラスが存在しない）。
    const decision = pollAndMaybeSend(
      state,
      now,
      REQUIRED_HEADER_KEYS,
      STALE_KEY_TTL_MS,
      FRESH_WINDOW_MS,
      POLL_INTERVAL_MS,
    );
    if (!decision.shouldSend || !decision.snapshot || !decision.serialized) {
      return;
    }
    const snapshot = decision.snapshot;
    const serialized = decision.serialized;
    sending = true;

    sendHeaders(snapshot).then(
      (result) => {
        sending = false;
        if (result.ok) {
          const userId = snapshot["x-auth-user-id"];
          if (userId && result.reloadSchedule) {
            applySchedule(userId, result.reloadSchedule, true);
            checkScheduledReload();
          }
          // ローテーション時の連続送信を抑えるため、成功後のバックオフは
          // MIN_SEND_INTERVAL_MS にする（再ログイン検知は pendingIdentityJson
          // 確定パスで 500ms に戻るため、即送信は維持される）。
          markSendSuccess(state, serialized, MIN_SEND_INTERVAL_MS);
          // 成功ログは sendHeaders 内で出力済み（Player 名入り）
        } else {
          // The send failed (stale session, server down, ...). Keep the
          // backoff growing so we do not spam the server, but still retry; a
          // re-login will change the headers and reset the backoff above.
          markSendFailure(state, MAX_BACKOFF_MS);
        }
      },
      (err) => {
        // sendHeaders normally never rejects (all awaits are guarded), but if
        // it ever does, keep the poll alive instead of wedging `sending`.
        sending = false;
        markSendFailure(state, MAX_BACKOFF_MS);
        log(`sendHeaders rejected: ${err}`);
      },
    );
  }

  function startPolling() {
    log("Starting auth capture...");
    setInterval(trySend, POLL_INTERVAL_MS);
  }

  // セッション失効時の自動リロード配線。判定ロジックは
  // createApiResponseHandler（auth-recovery.ts）に寄せ、ここは実
  // storage・location.reload・Date.now の注入だけ行う。
  // カウンタはタブスコープ (sessionStorage) のため、複数タブ合算ではない。
  // sessionStorage が使えない環境では自動リロードは動作しない（suppress）。
  // localStorage 読み取り失敗時は "1" 相当に読み替えて suppress する
  //（fail-closed: 読めない＝止める。詳細は auth-recovery.ts）。
  const handleApiResponse = createApiResponseHandler({
    readDisabledValue: () => localStorage.getItem(DISABLE_KEY),
    readStorage: () => sessionStorage.getItem(STORAGE_KEY),
    writeStorage: (raw: string) => sessionStorage.setItem(STORAGE_KEY, raw),
    reload: () => location.reload(),
    now: () => Date.now(),
    log: (msg: string) => log(msg),
  });

  function startToeBridge() {
    // ゲーム本編のタブでのみ engine 検出→poll 開始。landing 等では
    // 1回/分の診断ログのみ出る。
    installToeBridge({ authServerUrl: AUTH_SERVER_URL });
  }

  // Install the XHR interceptor on DOMContentLoaded (not at script
  // evaluation). Installing at document-start would replace
  // XMLHttpRequest.prototype.open before other userscripts (e.g. HW
  // Goodwin) install their own XHR wrappers, breaking their
  // request/response hooks and hiding their UI. Deferred install keeps
  // their wrappers in the chain (setRequestHeader is resolved per-call).
  //
  // 既知の制限: DOMContentLoaded より前のゲーム初期 API 呼び出しは捕捉
  // されないが、以降の API 呼び出しで同一の x-auth-* ヘッダーが再設定
  // されるため、ポーリングが拾って実用上回復する。
  function installInterceptor() {
    installXhrInterceptor(
      (urlString: string) => isApiUrl(urlString, window.location.href),
      captureHeaders,
      (status: number, responseText: string) =>
        handleApiResponse(status, responseText),
    );
  }

  // document-start で即時に ToE トラップだけ仕掛ける（バンドル実行前に
  // 間に合わせるため）。通常版は TOE_ENABLED=false で不実行（#134）。
  // XHR フック・送信ポーリング・ToE poll は従来通り
  // DOMContentLoaded 以降に遅延させ、HW Goodwin 等のラッパーと共存する。
  ensureEngineBridge();

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => {
      installInterceptor();
      startPolling();
      startToeBridge();
      startScheduledReloads();
    });
  } else {
    installInterceptor();
    startPolling();
    startToeBridge();
    startScheduledReloads();
  }
})();
