// XHR インターセプタ本体。index.ts（userscript 本体）から import され、
// tests/ からも直接 import される（本番コードをそのまま検証するため）。
//
// 設計メモ:
// - setRequestHeader の参照は open() 時点で解決する。未ラップのインスタンス
//   では、他ユーザースクリプト（例: HW Goodwin）が後から
//   prototype.setRequestHeader をラップしても、そのラッパーが連鎖に残る。
//   ただし、既にラップ済みのインスタンスでは own プロパティが優先される
//   ため、その後に追加された prototype ラッパーは影に隠れる（この方式の
//   既知の制約。document-idle では他のスクリプトが先にラップ済みのため
//   実質発生しない）。
// - インスタンスごとに Symbol マーカーでラップ済みを追跡し、open 毎に
//   「未ラップならラップ」する。再オープンでラッパーが積み重ならず、
//   初回 open が非 API だった XHR を再オープンで API にした場合も捕捉できる。
// - 非 API への再オープンでは自分自身のラッパーを外す（非 API は捕捉しない
//   契約を維持）。
// - この方式は「他スクリプトが open 毎に再ラップしない」前提に依存する。
//   両者が open 毎に再ラップする方式を取るとチェーンが成長しうるが、
//   無限再帰にはならない。
// - 捕捉タイミングの前提: ゲームは新規 XHR ごとに open() → 6 ヘッダーを
//   setRequestHeader で一括設定 → send() する。setRequestHeader の参照は
//   open() 時点で解決し、以降の setRequestHeader 呼び出しを捕捉するため、
//   「open 直後に全ヘッダーを設定する」ゲーム挙動では stale にならない。
//   同一 XHR の再オープンでヘッダーを更新する場合は、再オープン後に設定
//   された値が捕捉される（ラッパーは残るが ACTIVE=true で捕捉継続）。
// - API open 時に load リスナーを 1 回だけ付与し、レスポンス受信を
//   onApiResponse に通知する（セッション失効検知用。DOM 監視はしない）。
//   401 は完了レスポンスとして load で届く前提。error/abort 時は通知しない
//   仕様（load のみ監視）。

// モジュールスコープで一度だけ定義される。テストからは export せず、
// ラッパー同一性を関数参照の比較で検証する。
const HW_GENIE_WRAPPED = Symbol("hw-genie-wrapped-setRequestHeader");
// インスタンスが現在 API リクエスト用に open されているかを示すフラグ。
// 非 API への再オープン時にラッパーを外せないケース（他スクリプトが own
// プロパティで上書きした場合など）でも、残存ラッパーが捕捉を発火しない
// ようにする。
const HW_GENIE_ACTIVE = Symbol("hw-genie-active-setRequestHeader");
// API レスポンス監視の load リスナーを付与済みかを示すフラグ。再オープンで
// リスナーが積み重ならないようにする（非 API への再オープン時もリスナーは
// 残すが、ACTIVE=false のため発火しない）。
const HW_GENIE_RESPONSE_LISTENER = Symbol("hw-genie-response-listener");
const HW_GENIE_SEND_WRAPPED = Symbol("hw-genie-wrapped-send");
const HW_GENIE_REQUEST_INFO = Symbol("hw-genie-request-info");

/** Maximum captured request-body size in UTF-8 bytes; larger bodies become null. */
export const MAX_CAPTURED_REQUEST_BODY_BYTES = 64 * 1024;

function utf8ByteLengthExceeds(text: string, limit: number): boolean {
  if (text.length > limit) return true;
  let bytes = 0;
  for (let i = 0; i < text.length; i += 1) {
    const code = text.charCodeAt(i);
    if (code < 0x80) {
      bytes += 1;
    } else if (code < 0x800) {
      bytes += 2;
    } else if (code >= 0xd800 && code <= 0xdbff) {
      const next = i + 1 < text.length ? text.charCodeAt(i + 1) : 0;
      if (next >= 0xdc00 && next <= 0xdfff) {
        bytes += 4;
        i += 1;
      } else {
        bytes += 3;
      }
    } else {
      bytes += 3;
    }
    if (bytes > limit) return true;
  }
  return false;
}

function isUrlEncodedSafeAsciiByte(code: number): boolean {
  return (
    (code >= 0x30 && code <= 0x39) ||
    (code >= 0x41 && code <= 0x5a) ||
    (code >= 0x61 && code <= 0x7a) ||
    code === 0x2a ||
    code === 0x2d ||
    code === 0x2e ||
    code === 0x5f
  );
}

/**
 * Consume the URLSearchParams-serialized length of ``text`` from ``remaining``.
 * Returns the remaining budget, or -1 once the encoded length exceeds it.
 */
function consumeUrlEncodedLength(text: string, remaining: number): number {
  let left = remaining;
  for (let i = 0; i < text.length; i += 1) {
    const code = text.charCodeAt(i);
    let encodedLength: number;
    if (code < 0x80) {
      encodedLength =
        code === 0x20 || isUrlEncodedSafeAsciiByte(code) ? 1 : 3;
    } else {
      // URLSearchParams exposes USVString values (lone surrogates are already
      // U+FFFD), but keep the defensive fallback for other iterables/callers.
      let codePoint = code;
      if (code >= 0xd800 && code <= 0xdbff) {
        const next = i + 1 < text.length ? text.charCodeAt(i + 1) : 0;
        if (next >= 0xdc00 && next <= 0xdfff) {
          codePoint =
            0x10000 + ((code - 0xd800) << 10) + (next - 0xdc00);
          i += 1;
        } else {
          codePoint = 0xfffd;
        }
      } else if (code >= 0xdc00 && code <= 0xdfff) {
        codePoint = 0xfffd;
      }
      const utf8Bytes =
        codePoint <= 0x7ff ? 2 : codePoint <= 0xffff ? 3 : 4;
      encodedLength = utf8Bytes * 3;
    }
    left -= encodedLength;
    if (left < 0) return -1;
  }
  return left;
}

function urlSearchParamsSerializedExceeds(
  params: URLSearchParams,
  limit: number,
): boolean {
  let remaining = limit;
  let first = true;
  for (const [name, value] of params) {
    if (!first) {
      remaining -= 1;
      if (remaining < 0) return true;
    }
    remaining = consumeUrlEncodedLength(name, remaining);
    if (remaining < 0) return true;
    remaining -= 1;
    if (remaining < 0) return true;
    remaining = consumeUrlEncodedLength(value, remaining);
    if (remaining < 0) return true;
    first = false;
  }
  return false;
}

function decodeBinaryBody(body: ArrayBuffer | ArrayBufferView): string | null {
  if (body.byteLength > MAX_CAPTURED_REQUEST_BODY_BYTES) return null;
  if (typeof TextDecoder === "undefined") return null;
  return new TextDecoder("utf-8").decode(body);
}

function captureRequestBody(body: unknown): string | null {
  try {
    if (typeof body === "string") {
      if (utf8ByteLengthExceeds(body, MAX_CAPTURED_REQUEST_BODY_BYTES)) {
        return null;
      }
      return body;
    }
    if (
      typeof URLSearchParams !== "undefined" &&
      body instanceof URLSearchParams
    ) {
      if (
        urlSearchParamsSerializedExceeds(body, MAX_CAPTURED_REQUEST_BODY_BYTES)
      ) {
        return null;
      }
      const text = body.toString();
      if (utf8ByteLengthExceeds(text, MAX_CAPTURED_REQUEST_BODY_BYTES)) {
        return null;
      }
      return text;
    }
    const isBinary =
      typeof ArrayBuffer !== "undefined" &&
      (body instanceof ArrayBuffer ||
        Object.prototype.toString.call(body) === "[object ArrayBuffer]" ||
        ArrayBuffer.isView(body));
    if (isBinary) {
      return decodeBinaryBody(body as ArrayBuffer | ArrayBufferView);
    }
    return null;
  } catch {
    return null;
  }
}

/** API リクエストの最小情報（gift-bridge の registration/mailGetAll 観測用）。 */
export interface ApiRequestInfo {
  method: string;
  url: string;
  body: string | null;
}

/** API レスポンス受信時に呼ばれるコールバック (status / responseText / request)。 */
export type ApiResponseCallback = (
  status: number,
  responseText: string,
  request?: ApiRequestInfo,
) => void;

/** API URL かどうかをホスト+パスで判定する（部分文字列一致にしない）。 */
export function isApiUrl(urlString: string, baseHref: string): boolean {
  try {
    const url = new URL(urlString, baseHref);
    return (
      url.hostname === "heroes-wb.nextersglobal.com" &&
      (url.pathname === "/api" || url.pathname.startsWith("/api/"))
    );
  } catch {
    return false;
  }
}

/**
 * XMLHttpRequest.prototype.open をラップして x-auth-* ヘッダーを捕捉する。
 *
 * @param isApi          URL 文字列が捕捉対象か判定する関数
 * @param capture        x-auth-* ヘッダーを捕捉するコールバック
 * @param onApiResponse  API レスポンス受信時に呼ばれるコールバック
 *                      （省略可。省略時はレスポンス監視しない）
 */
export function installXhrInterceptor(
  isApi: (urlString: string) => boolean,
  capture: (name: string, value: string) => void,
  onApiResponse?: ApiResponseCallback,
): void {
  const originalOpen: (
    method: string,
    url: string | URL,
    async?: boolean,
    username?: string | null,
    password?: string | null,
  ) => void = XMLHttpRequest.prototype.open;

  XMLHttpRequest.prototype.open = function (
    method: string,
    url: string | URL,
    async?: boolean,
    username?: string | null,
    password?: string | null,
  ) {
    let urlString: string;
    try {
      urlString = url.toString();
    } catch {
      // Never let capture interfere with the game's own requests.
      return originalOpen.call(this, method, url, async, username, password);
    }

    let isApiUrlResult: boolean;
    try {
      isApiUrlResult = isApi(urlString);
    } catch {
      // isApi コールバックの例外はゲームのリクエストを壊さないよう false 扱い
      isApiUrlResult = false;
    }

    if (isApiUrlResult) {
      // Wrap setRequestHeader on every open unless this instance is already
      // wrapped. Resolving `this.setRequestHeader` now (not at install time)
      // keeps wrappers installed later by other userscripts (e.g. HW Goodwin)
      // in the chain; the per-instance marker prevents stacking.
      const self = this as XMLHttpRequest & {
        [HW_GENIE_WRAPPED]?: (name: string, value: string) => void;
        [HW_GENIE_ACTIVE]?: boolean;
        [HW_GENIE_RESPONSE_LISTENER]?: boolean;
        [HW_GENIE_SEND_WRAPPED]?: (body?: unknown) => void;
        [HW_GENIE_REQUEST_INFO]?: ApiRequestInfo;
      };
      self[HW_GENIE_ACTIVE] = true;
      self[HW_GENIE_REQUEST_INFO] = {
        method: String(method),
        url: urlString,
        body: null,
      };
      const currentSetRequestHeader = self.setRequestHeader;
      if (currentSetRequestHeader !== self[HW_GENIE_WRAPPED]) {
        const setRequestHeaderRef = currentSetRequestHeader.bind(self);
        const wrapper = function (name: string, value: string): void {
          if (self[HW_GENIE_ACTIVE]) {
            try {
              capture(name, value);
            } catch (e) {
              // capture の例外はゲームのリクエストを壊さないよう握りつぶす。
              // デバッグ用にログは残す。
              console.debug("[HW-Genie] capture error (ignored):", e);
            }
          }
          // ヘッダー設定は常に元の setRequestHeader へ委譲する。
          setRequestHeaderRef(name, value);
        };
        self[HW_GENIE_WRAPPED] = wrapper;
        self.setRequestHeader = wrapper;
      }
      // Request body capture: wrap send() once per instance (same chaining
      // rule as setRequestHeader) so request bodies can be observed without
      // interfering with other userscripts' send wrappers.
      const selfForSend = self as XMLHttpRequest & {
        [HW_GENIE_SEND_WRAPPED]?: (body?: unknown) => void;
        [HW_GENIE_REQUEST_INFO]?: ApiRequestInfo;
        [HW_GENIE_ACTIVE]?: boolean;
      };
      const currentSend = selfForSend.send;
      if (currentSend !== selfForSend[HW_GENIE_SEND_WRAPPED]) {
        const sendRef = currentSend.bind(selfForSend);
        const sendWrapper = function (body?: unknown): void {
          if (selfForSend[HW_GENIE_ACTIVE]) {
            const info = selfForSend[HW_GENIE_REQUEST_INFO];
            if (info) {
              info.body = captureRequestBody(body);
            }
          }
          return sendRef(body as XMLHttpRequestBodyInit | null | undefined);
        };
        selfForSend[HW_GENIE_SEND_WRAPPED] = sendWrapper;
        selfForSend.send = sendWrapper;
      }

      // API レスポンス監視: load 時に onApiResponse を呼ぶリスナーを
      // インスタンスに 1 回だけ付与する。非 API への再オープン時もリスナーは
      // 残すが、ACTIVE=false のため発火しない。
      // 前提: HTTP 401 を含む完了レスポンスは load イベントで届く。
      // error / abort 時は通知しない仕様（ネットワーク失敗とセッション失効を
      // 混同しないため。load のみ監視し、error/abort リスナーは付けない）。
      if (onApiResponse && !self[HW_GENIE_RESPONSE_LISTENER]) {
        try {
          self.addEventListener("load", () => {
            try {
              if (!self[HW_GENIE_ACTIVE]) {
                return;
              }
              const status = self.status;
              const responseText = self.responseText;
              if (
                typeof status !== "number" ||
                typeof responseText !== "string"
              ) {
                return;
              }
              try {
                const info = (
                  self as XMLHttpRequest & {
                    [HW_GENIE_REQUEST_INFO]?: ApiRequestInfo;
                  }
                )[HW_GENIE_REQUEST_INFO];
                onApiResponse(
                  status,
                  responseText,
                  info
                    ? {
                        method: info.method,
                        url: info.url,
                        body: info.body,
                      }
                    : undefined,
                );
              } catch (e) {
                // コールバックの例外はゲームのリクエストを壊さないよう握りつぶす。
                console.debug("[HW-Genie] onApiResponse error (ignored):", e);
              }
            } catch {
              // status/response の読み取り失敗は握りつぶす。
            }
          });
          self[HW_GENIE_RESPONSE_LISTENER] = true;
        } catch {
          // addEventListener 不在等の失敗は握りつぶす（次回 open で再試行）。
        }
      }
    } else {
      // 非 API への再オープン: 捕捉を無効化し、可能なら自前のラッパーも
      // 外してプロトタイプ解決に戻す。他スクリプトが own プロパティで
      // 上書きした場合はラッパーは残るが、ACTIVE=false により捕捉は
      // 発火しない。次の API open で ACTIVE=true になり捕捉が復帰する。
      const self = this as XMLHttpRequest & {
        [HW_GENIE_WRAPPED]?: (name: string, value: string) => void;
        [HW_GENIE_SEND_WRAPPED]?: (body?: unknown) => void;
        [HW_GENIE_ACTIVE]?: boolean;
        [HW_GENIE_REQUEST_INFO]?: ApiRequestInfo;
      };
      self[HW_GENIE_ACTIVE] = false;
      self[HW_GENIE_REQUEST_INFO] = undefined;
      if (self[HW_GENIE_WRAPPED] && self.setRequestHeader === self[HW_GENIE_WRAPPED]) {
        delete self[HW_GENIE_WRAPPED];
        // 自前の own プロパティとして張ったラッパーを外し、プロトタイプ解決に戻す。
        delete (self as unknown as { setRequestHeader?: unknown }).setRequestHeader;
      }
      if (self[HW_GENIE_SEND_WRAPPED] && self.send === self[HW_GENIE_SEND_WRAPPED]) {
        delete self[HW_GENIE_SEND_WRAPPED];
        delete (self as unknown as { send?: unknown }).send;
      }
    }

    // The native open() applies its own default (async = true) when the
    // argument is undefined; pass it through unchanged so an explicit null
    // (which WebIDL converts to a synchronous request) is not altered.
    return originalOpen.call(this, method, url, async, username, password);
  };
}
