// Regression tests for the XHR interceptor's coexistence with other
// userscripts (e.g. HW Goodwin) that also wrap XMLHttpRequest.
//
// These tests drive the PRODUCTION code (xhr-interceptor.ts) directly —
// not a copy — by installing it on a fake XMLHttpRequest class.

import { test } from "node:test";
import assert from "node:assert";
import {
  MAX_CAPTURED_REQUEST_BODY_BYTES,
  isApiUrl,
  installXhrInterceptor,
} from "../xhr-interceptor.ts";

const API_URL = "https://heroes-wb.nextersglobal.com/api/";
const PAGE_URL = "https://www.hero-wars.com/";

// [文字, URLSearchParams での percent-encoding 後の長さ]
const URL_ENCODED_LENGTH_CASES = [
  [" ", 1],
  ["*", 1],
  ["-", 1],
  [".", 1],
  ["_", 1],
  ["~", 3],
  ["!", 3],
  ["'", 3],
  ["(", 3],
  [")", 3],
  ["+", 3],
  ["&", 3],
  ["=", 3],
  ["%", 3],
  ["\u007f", 3],
  ["é", 6],
  ["あ", 9],
  ["😀", 12],
  ["\uD800", 9],
];

class NativeXHR {
  constructor() {
    this._headers = {};
  }
  open(method, url) {
    this._url = url;
  }
  setRequestHeader(name, value) {
    this._headers[name] = value;
  }
  send() {}
}

// テスト間でプロトタイプのパッチが残らないよう、新しい XHR クラスを生成する。
function freshXHRClass() {
  return class extends NativeXHR {};
}

function installGenieInterceptor(XHRClass, captured) {
  const originalXHR = globalThis.XMLHttpRequest;
  globalThis.XMLHttpRequest = XHRClass;
  try {
    installXhrInterceptor(
      (u) => isApiUrl(u, PAGE_URL),
      (name, value) => captured.push([name, value]),
    );
  } finally {
    globalThis.XMLHttpRequest = originalXHR;
  }
}

/** 他ユーザースクリプト（HW Goodwin 相当）の setRequestHeader ラッパーを適用する。 */
function installOtherScriptWrapper(XHRClass, seen) {
  const protoSRH = XHRClass.prototype.setRequestHeader;
  XHRClass.prototype.setRequestHeader = function (name, value) {
    seen.push([name, value]);
    return protoSRH.call(this, name, value);
  };
}

function setAuthHeaders(xhr, token) {
  xhr.setRequestHeader("x-auth-token", token);
  xhr.setRequestHeader("x-auth-session-id", token + "_sid");
  xhr.setRequestHeader("x-auth-network-ident", "web");
}

test("isApiUrl はホスト+パスで判定し、部分文字列一致にしない", () => {
  assert.strictEqual(isApiUrl("https://heroes-wb.nextersglobal.com/api/", PAGE_URL), true);
  assert.strictEqual(isApiUrl("https://heroes-wb.nextersglobal.com/api", PAGE_URL), true);
  assert.strictEqual(isApiUrl("https://heroes-wb.nextersglobal.com/api/../api/", PAGE_URL), true);
  assert.strictEqual(isApiUrl("https://attacker.example.com/heroes-wb.nextersglobal.com/api/", PAGE_URL), false);
  assert.strictEqual(isApiUrl("not a url", PAGE_URL), false);
});

test("HW-Genie が先にインストール: 捕捉と他スクリプトのラッパーが共存する", () => {
  const XHRClass = freshXHRClass();
  const captured = [];
  const seen = [];
  installGenieInterceptor(XHRClass, captured);
  installOtherScriptWrapper(XHRClass, seen);

  const xhr = new XHRClass();
  xhr.open("POST", API_URL);
  setAuthHeaders(xhr, "tok1");

  assert.strictEqual(captured.length, 3);
  assert.strictEqual(seen.length, 3);
  assert.deepStrictEqual(Object.keys(xhr._headers), [
    "x-auth-token",
    "x-auth-session-id",
    "x-auth-network-ident",
  ]);
});

test("他スクリプトが先にインストール: 捕捉とラッパーが共存する", () => {
  const XHRClass = freshXHRClass();
  const captured = [];
  const seen = [];
  installOtherScriptWrapper(XHRClass, seen);
  installGenieInterceptor(XHRClass, captured);

  const xhr = new XHRClass();
  xhr.open("POST", API_URL);
  setAuthHeaders(xhr, "tok1");

  assert.strictEqual(captured.length, 3);
  assert.strictEqual(seen.length, 3);
  assert.deepStrictEqual(Object.keys(xhr._headers), [
    "x-auth-token",
    "x-auth-session-id",
    "x-auth-network-ident",
  ]);
});

test("他スクリプトが後から open をラップしてもチェーンが維持される", () => {
  const XHRClass = freshXHRClass();
  const captured = [];
  const seen = [];
  const openCalls = [];
  installGenieInterceptor(XHRClass, captured);
  // HW Goodwin が後から open をラップ
  const origOpen = XHRClass.prototype.open;
  XHRClass.prototype.open = function (...args) {
    openCalls.push(args[1]);
    return origOpen.apply(this, args);
  };
  installOtherScriptWrapper(XHRClass, seen);

  const xhr = new XHRClass();
  xhr.open("POST", API_URL);
  setAuthHeaders(xhr, "tok1");

  assert.strictEqual(captured.length, 3);
  assert.strictEqual(seen.length, 3);
  assert.strictEqual(openCalls.length, 1);
});

test("他スクリプトが先に open をラップしていてもチェーンが維持される", () => {
  const XHRClass = freshXHRClass();
  const captured = [];
  const seen = [];
  const openCalls = [];
  // HW Goodwin が先に open をラップ
  const origOpen0 = XHRClass.prototype.open;
  XHRClass.prototype.open = function (...args) {
    openCalls.push(args[1]);
    return origOpen0.apply(this, args);
  };
  installOtherScriptWrapper(XHRClass, seen);
  installGenieInterceptor(XHRClass, captured);

  const xhr = new XHRClass();
  xhr.open("POST", API_URL);
  setAuthHeaders(xhr, "tok1");

  assert.strictEqual(captured.length, 3);
  assert.strictEqual(seen.length, 3);
  assert.strictEqual(openCalls.length, 1);
});

test("同一 XHR の再オープンでも捕捉が継続し、ラッパーが積み重ならない", () => {
  const XHRClass = freshXHRClass();
  const captured = [];
  const seen = [];
  installGenieInterceptor(XHRClass, captured);
  installOtherScriptWrapper(XHRClass, seen);

  const xhr = new XHRClass();
  xhr.open("POST", API_URL);
  setAuthHeaders(xhr, "tok1");
  // 再オープン（ゲームは同一 XHR を再利用することがある）
  xhr.open("POST", API_URL);
  xhr.setRequestHeader("x-auth-token", "tok2");
  xhr.setRequestHeader("x-auth-network-ident", "web");

  // 5 件すべて捕捉され、ラッパーにも渡る（再ラップによる喪失・再帰がない）
  assert.strictEqual(captured.length, 5);
  assert.strictEqual(seen.length, 5);
  assert.strictEqual(xhr._headers["x-auth-token"], "tok2");
  assert.strictEqual(xhr._headers["x-auth-network-ident"], "web");

  // ラッパー参照が同一のまま（スタックしていない）
  const wrapper1 = xhr.setRequestHeader;
  xhr.open("POST", API_URL);
  assert.strictEqual(xhr.setRequestHeader, wrapper1);
});

test("非 API の open 後に再オープンで API になっても捕捉される", () => {
  const XHRClass = freshXHRClass();
  const captured = [];
  installGenieInterceptor(XHRClass, captured);

  const xhr = new XHRClass();
  // 初回は非 API URL → ラッパー未設置
  xhr.open("POST", "https://other.example.com/");
  xhr.setRequestHeader("x-auth-token", "should-not-capture");
  // 再オープンで API URL → この時点でラップされ捕捉される
  xhr.open("POST", API_URL);
  xhr.setRequestHeader("x-auth-token", "tok1");

  assert.strictEqual(captured.length, 1);
  assert.strictEqual(captured[0][1], "tok1");
  assert.strictEqual(xhr._headers["x-auth-token"], "tok1");
});

test("他スクリプトがインスタンスの setRequestHeader を差し替えても再ラップで捕捉継続", () => {
  const XHRClass = freshXHRClass();
  const captured = [];
  installGenieInterceptor(XHRClass, captured);

  const xhr = new XHRClass();
  xhr.open("POST", API_URL);
  const orig = xhr.setRequestHeader;
  xhr.setRequestHeader = function (n, v) {
    return orig.call(this, n, v);
  }; // 他スクリプトが差し替え（元のラッパーを呼ぶ）
  xhr.open("POST", API_URL); // marker 不一致 → 再ラップ
  xhr.setRequestHeader("x-auth-token", "tok2");

  // 再ラップにより捕捉は継続する（差し替え関数が元ラッパーを呼ぶため
  // 二重に捕捉されることもあるが、捕捉が失われてはならない）
  assert.ok(captured.length >= 1);
  assert.strictEqual(xhr._headers["x-auth-token"], "tok2");
});

test("両者が open 毎に再ラップしても無限再帰せず（チェーンは非有界だが有限）", () => {
  const XHRClass = freshXHRClass();
  const captured = [];
  const seen = [];
  installGenieInterceptor(XHRClass, captured);
  installOtherScriptWrapper(XHRClass, seen);

  const xhr = new XHRClass();
  xhr.open("POST", API_URL);
  for (let i = 0; i < 100; i++) {
    const cur = xhr.setRequestHeader;
    xhr.setRequestHeader = function (n, v) {
      return cur.call(this, n, v);
    };
    xhr.open("POST", API_URL); // 毎 open で双方が再ラップ
  }
  xhr.setRequestHeader("x-auth-token", "tok");

  // 捕捉が最後の値に到達し、XHR にも設定される（無限再帰しない）
  assert.strictEqual(captured[captured.length - 1][1], "tok");
  assert.strictEqual(xhr._headers["x-auth-token"], "tok");
});

test("installXhrInterceptor が二重実行されても捕捉が壊れない", () => {
  const XHRClass = freshXHRClass();
  const captured = [];
  installGenieInterceptor(XHRClass, captured);
  installGenieInterceptor(XHRClass, captured); // 2 回目

  const xhr = new XHRClass();
  xhr.open("POST", API_URL);
  setAuthHeaders(xhr, "tok1");

  // 二重捕捉されず、3 件のみ
  assert.strictEqual(captured.length, 3);
  assert.deepStrictEqual(Object.keys(xhr._headers), [
    "x-auth-token",
    "x-auth-session-id",
    "x-auth-network-ident",
  ]);
});

test("capture が例外を投げてもゲームの setRequestHeader は壊れない", () => {
  const XHRClass = freshXHRClass();
  const capturing = () => {
    throw new Error("capture boom");
  };
  const originalXHR = globalThis.XMLHttpRequest;
  globalThis.XMLHttpRequest = XHRClass;
  const origDebug = console.debug;
  console.debug = () => {}; // 本番のデバッグログをテスト出力に流さない
  try {
    installXhrInterceptor((u) => isApiUrl(u, PAGE_URL), capturing);
  } finally {
    globalThis.XMLHttpRequest = originalXHR;
    console.debug = origDebug;
  }

  const xhr = new XHRClass();
  xhr.open("POST", API_URL);
  // 例外が投げられても setRequestHeader は成功する（finally で委譲）
  xhr.setRequestHeader("x-auth-token", "tok");
  assert.strictEqual(xhr._headers["x-auth-token"], "tok");
});

test("open の async/username/password 引数が素通しされる", () => {
  class RecordingXHR extends NativeXHR {
    open(method, url, async, username, password) {
      this._openArgs = { method, url, async, username, password };
      super.open(method, url);
    }
  }
  const captured = [];
  const originalXHR = globalThis.XMLHttpRequest;
  globalThis.XMLHttpRequest = RecordingXHR;
  try {
    installXhrInterceptor(
      (u) => isApiUrl(u, PAGE_URL),
      (n, v) => captured.push([n, v]),
    );
  } finally {
    globalThis.XMLHttpRequest = originalXHR;
  }

  const xhr = new RecordingXHR();
  // 明示指定: null は WebIDL で同期リクエストになるため、変換されず届くこと
  xhr.open("POST", API_URL, false, "user", "pass");
  assert.deepStrictEqual(xhr._openArgs, {
    method: "POST", url: API_URL, async: false, username: "user", password: "pass",
  });

  // 省略時: undefined がそのまま届き、native の既定値 (async=true) に任せること
  xhr.open("GET", API_URL);
  assert.strictEqual(xhr._openArgs.async, undefined);

  // 明示的な null: WebIDL で ToBoolean(null)=false（同期）になるため、変換されず届くこと
  xhr.open("POST", API_URL, null);
  assert.strictEqual(xhr._openArgs.async, null);
});

test("API open 後に非 API へ再オープンするとラッパーが外れ、以後捕捉しない", () => {
  const XHRClass = freshXHRClass();
  const captured = [];
  installGenieInterceptor(XHRClass, captured);

  const xhr = new XHRClass();
  xhr.open("POST", API_URL);
  xhr.setRequestHeader("x-auth-token", "tok1"); // 捕捉される
  xhr.open("POST", "https://other.example.com/");
  xhr.setRequestHeader("x-auth-token", "tok2"); // 捕捉されない
  assert.strictEqual(captured.length, 1);

  // 再び API open すれば再ラップされ捕捉が復帰する
  xhr.open("POST", API_URL);
  xhr.setRequestHeader("x-auth-token", "tok3");
  assert.strictEqual(captured.length, 2);
});

test("他スクリプト先行インストール時も API→非API→API で解除・再ラップが機能する", () => {
  const XHRClass = freshXHRClass();
  const captured = [];
  const seen = [];
  installOtherScriptWrapper(XHRClass, seen);
  installGenieInterceptor(XHRClass, captured);

  const xhr = new XHRClass();
  xhr.open("POST", API_URL);
  xhr.setRequestHeader("x-auth-token", "tok1"); // 捕捉される
  xhr.open("POST", "https://other.example.com/");
  xhr.setRequestHeader("x-auth-token", "tok2"); // 捕捉されない（解除）
  xhr.open("POST", API_URL);
  xhr.setRequestHeader("x-auth-token", "tok3"); // 再ラップで捕捉復帰

  assert.deepStrictEqual(captured, [
    ["x-auth-token", "tok1"],
    ["x-auth-token", "tok3"],
  ]);
  assert.strictEqual(seen.length, 3); // 他スクリプト側は常に通る
});

test("他スクリプトが own sRH を上書きしたまま非 API へ再オープンしても捕捉は残らない", () => {
  const XHRClass = freshXHRClass();
  const captured = [];
  installGenieInterceptor(XHRClass, captured);

  const xhr = new XHRClass();
  xhr.open("POST", API_URL); // W1 設置
  xhr.setRequestHeader("x-auth-token", "tok1");
  const orig = xhr.setRequestHeader; // W1
  xhr.setRequestHeader = function (n, v) {
    return orig.call(this, n, v);
  }; // 他スクリプトが own 上書き
  xhr.open("POST", "https://other.example.com/"); // 非 API
  xhr.setRequestHeader("x-auth-token", "tok2"); // 契約上 capture されてはならない

  // tok2 が混入しない（ACTIVE=false で捕捉が発火しない）
  assert.deepStrictEqual(captured.map(([n]) => n), ["x-auth-token"]);
});

test("他スクリプトが open 内でインスタンス own sRH を毎回張る（genie が内側）", () => {
  const XHRClass = freshXHRClass();
  const captured = [];
  const seen = [];
  installGenieInterceptor(XHRClass, captured); // 先にインストール → open チェーンの内側
  const origOpen = XHRClass.prototype.open;
  XHRClass.prototype.open = function (m, u) {
    const protoSRH = XHRClass.prototype.setRequestHeader;
    this.setRequestHeader = function (n, v) {
      seen.push([n, v]);
      return protoSRH.call(this, n, v);
    };
    return origOpen.call(this, m, u);
  };
  const xhr = new XHRClass();
  xhr.open("POST", API_URL);
  xhr.setRequestHeader("x-auth-token", "tok");

  assert.ok(captured.length >= 1); // 内側なら捕捉継続
  assert.ok(seen.length >= 1); // 他スクリプト側も生きる
});

test("同パターンで genie が外側のとき（他スクリプト先行）", () => {
  const XHRClass = freshXHRClass();
  const captured = [];
  const seen = [];
  // 他スクリプトを先にインストール → genie の open が外側
  const origOpen0 = XHRClass.prototype.open;
  XHRClass.prototype.open = function (m, u) {
    const protoSRH = XHRClass.prototype.setRequestHeader;
    this.setRequestHeader = function (n, v) {
      seen.push([n, v]);
      return protoSRH.call(this, n, v);
    };
    return origOpen0.call(this, m, u);
  };
  installGenieInterceptor(XHRClass, captured);

  const xhr = new XHRClass();
  xhr.open("POST", API_URL);
  xhr.setRequestHeader("x-auth-token", "tok");

  // 他スクリプト側は常に動く。genie 側は open 内で own sRH が毎回上書きされる
  // ため捕捉が失われる可能性がある（将来の改善の足がかりとして固定）。
  assert.ok(seen.length >= 1);
});

test("open 後に setRequestHeader を複数回呼んでも最後の値が捕捉される（stale しない）", () => {
  const XHRClass = freshXHRClass();
  const captured = [];
  installGenieInterceptor(XHRClass, captured);

  const xhr = new XHRClass();
  xhr.open("POST", API_URL);
  xhr.setRequestHeader("x-auth-token", "A");
  xhr.setRequestHeader("x-auth-token", "B"); // 上書き
  xhr.setRequestHeader("x-auth-token", "C"); // 最終値

  assert.strictEqual(captured.length, 3);
  assert.strictEqual(captured[2][1], "C"); // 最後の値が捕捉される
  assert.strictEqual(xhr._headers["x-auth-token"], "C");
});

test("API 以外の XHR は捕捉されない", () => {
  const XHRClass = freshXHRClass();
  const captured = [];
  installGenieInterceptor(XHRClass, captured);

  const xhr = new XHRClass();
  xhr.open("POST", "https://other.example.com/api/");
  setAuthHeaders(xhr, "tok1");

  assert.strictEqual(captured.length, 0);
  assert.deepStrictEqual(Object.keys(xhr._headers), [
    "x-auth-token",
    "x-auth-session-id",
    "x-auth-network-ident",
  ]);
});

test("実ゲーム相当: 同一 XHR を open→setHeader→send→再 open で再利用しても捕捉が継続する", () => {
  const XHRClass = freshXHRClass();
  const captured = [];
  const seen = [];
  installGenieInterceptor(XHRClass, captured);
  installOtherScriptWrapper(XHRClass, seen);

  const xhr = new XHRClass();
  // 1 回目のリクエスト
  xhr.open("POST", API_URL);
  xhr.setRequestHeader("x-auth-token", "tok1");
  xhr.setRequestHeader("x-auth-session-id", "tok1_sid");
  xhr.setRequestHeader("x-auth-network-ident", "web");
  xhr.send();
  // 2 回目（同一 XHR 再利用）
  xhr.open("POST", API_URL);
  xhr.setRequestHeader("x-auth-token", "tok2");
  xhr.setRequestHeader("x-auth-session-id", "tok2_sid");
  xhr.setRequestHeader("x-auth-network-ident", "web");
  xhr.send();
  // 3 回目（再ログイン相当でヘッダー更新）
  xhr.open("POST", API_URL);
  xhr.setRequestHeader("x-auth-token", "tok3");
  xhr.setRequestHeader("x-auth-network-ident", "web");
  xhr.send();

  // すべて捕捉され、ラッパーにも渡る
  assert.strictEqual(captured.length, 8);
  assert.strictEqual(seen.length, 8);
  assert.strictEqual(xhr._headers["x-auth-token"], "tok3");
});

test("実ゲーム相当: API→非 API→API の 3 連続 open でラッパー解除と再ラップが機能する", () => {
  const XHRClass = freshXHRClass();
  const captured = [];
  installGenieInterceptor(XHRClass, captured);

  const xhr = new XHRClass();
  // API open → ラッパー設置
  xhr.open("POST", API_URL);
  xhr.setRequestHeader("x-auth-token", "tok1");
  assert.strictEqual(captured.length, 1);
  // 非 API へ再オープン → ラッパー解除され捕捉しない
  xhr.open("POST", "https://other.example.com/");
  xhr.setRequestHeader("x-auth-token", "tok2");
  assert.strictEqual(captured.length, 1);
  // 再び API open → 再ラップされ捕捉が復帰
  xhr.open("POST", API_URL);
  xhr.setRequestHeader("x-auth-token", "tok3");
  assert.strictEqual(captured.length, 2);
  assert.strictEqual(xhr._headers["x-auth-token"], "tok3");
});

// --- セッション失効検知 (onApiResponse) ---
// addEventListener / load 発火の最小実装を持つ FakeXHR。
class EventedXHR extends NativeXHR {
  constructor() {
    super();
    this._listeners = {};
    this.status = 0;
    this.responseText = "";
  }
  addEventListener(type, fn) {
    (this._listeners[type] ??= []).push(fn);
  }
  fire(type) {
    for (const fn of this._listeners[type] ?? []) {
      fn.call(this);
    }
  }
}

// テスト間でプロトタイプのパッチが残らないよう、新しい XHR クラスを生成する。
function freshEventedXHRClass() {
  return class extends EventedXHR {};
}

function installGenieWithResponse(XHRClass, captured, onApiResponse) {
  const originalXHR = globalThis.XMLHttpRequest;
  globalThis.XMLHttpRequest = XHRClass;
  try {
    installXhrInterceptor(
      (u) => isApiUrl(u, PAGE_URL),
      (name, value) => captured.push([name, value]),
      onApiResponse,
    );
  } finally {
    globalThis.XMLHttpRequest = originalXHR;
  }
}

test("API XHR の load で onApiResponse が呼ばれる", () => {
  const XHRClass = freshEventedXHRClass();
  const captured = [];
  const responses = [];
  installGenieWithResponse(XHRClass, captured, (s, t) =>
    responses.push([s, t]),
  );

  const xhr = new XHRClass();
  xhr.open("POST", API_URL);
  xhr.status = 200;
  xhr.responseText = '{"results":[]}';
  xhr.fire("load");

  assert.deepStrictEqual(responses, [[200, '{"results":[]}']]);
});

test("非 API XHR の load では onApiResponse が呼ばれない", () => {
  const XHRClass = freshEventedXHRClass();
  const captured = [];
  const responses = [];
  installGenieWithResponse(XHRClass, captured, (s, t) =>
    responses.push([s, t]),
  );

  const xhr = new XHRClass();
  xhr.open("POST", "https://other.example.com/");
  xhr.status = 200;
  xhr.responseText = '{"results":[]}';
  xhr.fire("load");

  assert.strictEqual(responses.length, 0);
});

test("API→非 API 再オープン後は load でも onApiResponse が呼ばれない", () => {
  const XHRClass = freshEventedXHRClass();
  const captured = [];
  const responses = [];
  installGenieWithResponse(XHRClass, captured, (s, t) =>
    responses.push([s, t]),
  );

  const xhr = new XHRClass();
  xhr.open("POST", API_URL);
  xhr.open("POST", "https://other.example.com/");
  xhr.status = 200;
  xhr.responseText = '{"results":[]}';
  xhr.fire("load");

  assert.strictEqual(responses.length, 0);
});

test("再オープンしても load リスナーは重複しない（load 1 回で 1 回だけ呼ばれる）", () => {
  const XHRClass = freshEventedXHRClass();
  const captured = [];
  const responses = [];
  installGenieWithResponse(XHRClass, captured, (s, t) =>
    responses.push([s, t]),
  );

  const xhr = new XHRClass();
  xhr.open("POST", API_URL);
  xhr.open("POST", API_URL);
  xhr.open("POST", API_URL);
  xhr.status = 200;
  xhr.responseText = '{"results":[]}';
  xhr.fire("load");

  assert.strictEqual(responses.length, 1);
});

test("error/abort 時は onApiResponse を呼ばない（load のみ監視する仕様）", () => {
  const XHRClass = freshEventedXHRClass();
  const captured = [];
  const responses = [];
  installGenieWithResponse(XHRClass, captured, (s, t) =>
    responses.push([s, t]),
  );

  const xhr = new XHRClass();
  xhr.open("POST", API_URL);
  xhr.status = 401;
  xhr.responseText = '{"error":{"name":"auth"}}';
  xhr.fire("error");
  xhr.fire("abort");
  assert.strictEqual(responses.length, 0);
  // load では届く（401 は完了レスポンスとして load で届く前提）。
  xhr.fire("load");
  assert.strictEqual(responses.length, 1);
});

test("API→非API→API 復帰で onApiResponse が再発火する", () => {
  const XHRClass = freshEventedXHRClass();
  const captured = [];
  const responses = [];
  installGenieWithResponse(XHRClass, captured, (s, t) =>
    responses.push([s, t]),
  );

  const xhr = new XHRClass();
  xhr.open("POST", API_URL);
  xhr.status = 200;
  xhr.responseText = '{"results":[]}';
  xhr.fire("load");
  assert.strictEqual(responses.length, 1);

  xhr.open("POST", "https://other.example.com/");
  xhr.fire("load");
  assert.strictEqual(responses.length, 1);

  xhr.open("POST", API_URL);
  xhr.fire("load");
  assert.strictEqual(responses.length, 2);
});

test("既存 load リスナー＋onload プロパティと共存する（Goodwin 対応の根拠）", () => {
  // onload プロパティも呼ぶ Fake（ネイティブ XHR の挙動を模す）。
  class OnloadXHR extends EventedXHR {
    constructor() {
      super();
      this.onload = null;
    }
    fire(type) {
      super.fire(type);
      if (type === "load" && typeof this.onload === "function") {
        this.onload.call(this);
      }
    }
  }
  const XHRClass = class extends OnloadXHR {};
  const captured = [];
  const responses = [];
  const otherLoadCalls = [];
  let onloadCalls = 0;
  installGenieWithResponse(XHRClass, captured, (s, t) =>
    responses.push([s, t]),
  );

  const xhr = new XHRClass();
  xhr.open("POST", API_URL);
  // 他スクリプト相当: 既存 load リスナー＋onload プロパティを後付けする。
  xhr.addEventListener("load", () => otherLoadCalls.push(1));
  xhr.onload = () => {
    onloadCalls += 1;
  };
  xhr.status = 200;
  xhr.responseText = '{"results":[]}';
  xhr.fire("load");

  assert.strictEqual(responses.length, 1);
  assert.strictEqual(otherLoadCalls.length, 1);
  assert.strictEqual(onloadCalls, 1);
});

// --- request body capture / ApiRequestInfo / send wrapper coexistence ---

function installOtherSendWrapper(XHRClass, seen) {
  const protoSend = XHRClass.prototype.send;
  XHRClass.prototype.send = function (body) {
    seen.push(body);
    return protoSend.call(this, body);
  };
}

test("request body capture supports string and URLSearchParams, and onApiResponse receives ApiRequestInfo", () => {
  class BodyXHR extends EventedXHR {
    send(body) {
      this._sentBody = body;
    }
  }
  const XHRClass = class extends BodyXHR {};
  const captured = [];
  const infos = [];
  installGenieWithResponse(XHRClass, captured, (s, t, req) =>
    infos.push({ s, t, req }),
  );

  const xhr = new XHRClass();
  xhr.open("POST", API_URL);
  xhr.send('{"calls":[{"name":"mailGetAll"}]}');
  xhr.status = 200;
  xhr.responseText = '{"results":[]}';
  xhr.fire("load");
  assert.deepStrictEqual(infos[0], {
    s: 200,
    t: '{"results":[]}',
    req: {
      method: "POST",
      url: API_URL,
      body: '{"calls":[{"name":"mailGetAll"}]}',
    },
  });

  xhr.open("POST", API_URL);
  const params = new URLSearchParams("a=1&b=two");
  xhr.send(params);
  xhr.status = 200;
  xhr.responseText = '{"results":[]}';
  xhr.fire("load");
  assert.strictEqual(infos[1].req.body, "a=1&b=two");
  assert.strictEqual(xhr._sentBody, params);
});

test("request body capture decodes ArrayBuffer and typed array views as UTF-8", () => {
  class BodyXHR extends EventedXHR {
    send(body) {
      this._sentBody = body;
    }
  }
  const XHRClass = class extends BodyXHR {};
  const captured = [];
  const infos = [];
  installGenieWithResponse(XHRClass, captured, (s, t, req) => infos.push(req));

  const json = '{"calls":[{"name":"registration","args":{"giftId":"J1jX40Ybf3"}}]}';
  const bytes = new TextEncoder().encode(json);
  const xhr = new XHRClass();

  xhr.open("POST", API_URL);
  const arrayBuffer = bytes.buffer.slice(0);
  xhr.send(arrayBuffer);
  xhr.status = 200;
  xhr.responseText = "{}";
  xhr.fire("load");
  assert.strictEqual(infos[0].body, json);
  assert.strictEqual(xhr._sentBody, arrayBuffer);

  xhr.open("POST", API_URL);
  const padded = new Uint8Array(bytes.length + 6);
  padded.set([0xff, 0xfe, 0xfd], 0);
  padded.set(bytes, 3);
  const view = new Uint8Array(padded.buffer, 3, bytes.length);
  xhr.send(view);
  xhr.status = 200;
  xhr.responseText = "{}";
  xhr.fire("load");
  assert.strictEqual(infos[1].body, json);
  assert.strictEqual(xhr._sentBody, view);

  xhr.open("POST", API_URL);
  const dataView = new DataView(bytes.buffer.slice(0));
  xhr.send(dataView);
  xhr.status = 200;
  xhr.responseText = "{}";
  xhr.fire("load");
  assert.strictEqual(infos[2].body, json);
  assert.strictEqual(xhr._sentBody, dataView);

  xhr.open("POST", API_URL);
  const atLimitBytes = new Uint8Array(MAX_CAPTURED_REQUEST_BODY_BYTES);
  atLimitBytes.fill(0x61);
  xhr.send(atLimitBytes.buffer);
  xhr.status = 200;
  xhr.responseText = "{}";
  xhr.fire("load");
  assert.strictEqual(infos[3].body, "a".repeat(MAX_CAPTURED_REQUEST_BODY_BYTES));

  xhr.open("POST", API_URL);
  const overLimitBytes = new Uint8Array(MAX_CAPTURED_REQUEST_BODY_BYTES + 1);
  xhr.send(overLimitBytes.buffer);
  xhr.status = 200;
  xhr.responseText = "{}";
  xhr.fire("load");
  assert.strictEqual(infos[4].body, null);
  assert.strictEqual(xhr._sentBody, overLimitBytes.buffer);
});

test("request body capture decodes in-limit binary bodies with invalid UTF-8 as U+FFFD", () => {
  class BodyXHR extends EventedXHR {
    send(body) {
      this._sentBody = body;
    }
  }
  const XHRClass = class extends BodyXHR {};
  const captured = [];
  const infos = [];
  installGenieWithResponse(XHRClass, captured, (s, t, req) => infos.push(req));

  const invalidBytes = new Uint8Array([0x61, 0xff, 0x62, 0x80]);
  const xhr = new XHRClass();
  xhr.open("POST", API_URL);
  xhr.send(invalidBytes.buffer);
  xhr.status = 200;
  xhr.responseText = "{}";
  xhr.fire("load");
  assert.strictEqual(infos[0].body, "a\uFFFDb\uFFFD");
  assert.strictEqual(xhr._sentBody, invalidBytes.buffer);
});

test("request body capture returns null for binary bodies when TextDecoder is unavailable", () => {
  class BodyXHR extends EventedXHR {
    send(body) {
      this._sentBody = body;
    }
  }
  const XHRClass = class extends BodyXHR {};
  const captured = [];
  const infos = [];
  installGenieWithResponse(XHRClass, captured, (s, t, req) => infos.push(req));

  const originalTextDecoder = globalThis.TextDecoder;
  delete globalThis.TextDecoder;
  try {
    const bytes = new Uint8Array([0x61, 0x62]);
    const xhr = new XHRClass();
    xhr.open("POST", API_URL);
    xhr.send(bytes.buffer);
    xhr.status = 200;
    xhr.responseText = "{}";
    xhr.fire("load");
    assert.strictEqual(infos[0].body, null);
    assert.strictEqual(xhr._sentBody, bytes.buffer);
  } finally {
    globalThis.TextDecoder = originalTextDecoder;
  }
});

test("request body capture never throws when body introspection throws and still sends", () => {
  class BodyXHR extends EventedXHR {
    send(body) {
      this._sentBody = body;
    }
  }
  const XHRClass = class extends BodyXHR {};
  const captured = [];
  const infos = [];
  installGenieWithResponse(XHRClass, captured, (s, t, req) => infos.push(req));
  const xhr = new XHRClass();

  const throwingTag = {
    get [Symbol.toStringTag]() {
      throw new Error("boom");
    },
  };
  xhr.open("POST", API_URL);
  xhr.send(throwingTag);
  xhr.status = 200;
  xhr.responseText = "{}";
  xhr.fire("load");
  assert.strictEqual(infos[0].body, null);
  assert.strictEqual(xhr._sentBody, throwingTag);

  const throwingProxy = new Proxy(
    {},
    {
      getPrototypeOf() {
        throw new Error("boom");
      },
    },
  );
  xhr.open("POST", API_URL);
  xhr.send(throwingProxy);
  xhr.status = 200;
  xhr.responseText = "{}";
  xhr.fire("load");
  assert.strictEqual(infos[1].body, null);
  assert.strictEqual(xhr._sentBody, throwingProxy);
});

test("request body capture returns null when byteLength getter throws and still sends", () => {
  class BodyXHR extends EventedXHR {
    send(body) {
      this._sentBody = body;
    }
  }
  const XHRClass = class extends BodyXHR {};
  const captured = [];
  const infos = [];
  installGenieWithResponse(XHRClass, captured, (s, t, req) => infos.push(req));
  const throwingByteLength = {
    get [Symbol.toStringTag]() {
      return "ArrayBuffer";
    },
    get byteLength() {
      throw new Error("byteLength boom");
    },
  };
  const xhr = new XHRClass();
  xhr.open("POST", API_URL);
  xhr.send(throwingByteLength);
  xhr.status = 200;
  xhr.responseText = "{}";
  xhr.fire("load");
  assert.strictEqual(infos[0].body, null);
  assert.strictEqual(xhr._sentBody, throwingByteLength);
});

test("request body capture returns null when TextDecoder decode throws", () => {
  class BodyXHR extends EventedXHR {
    send(body) {
      this._sentBody = body;
    }
  }
  const XHRClass = class extends BodyXHR {};
  const captured = [];
  const infos = [];
  installGenieWithResponse(XHRClass, captured, (s, t, req) => infos.push(req));

  const originalTextDecoder = globalThis.TextDecoder;
  globalThis.TextDecoder = class {
    decode() {
      throw new Error("decode boom");
    }
  };
  try {
    const bytes = new Uint8Array([0x61, 0x62]);
    const xhr = new XHRClass();
    xhr.open("POST", API_URL);
    xhr.send(bytes.buffer);
    xhr.status = 200;
    xhr.responseText = "{}";
    xhr.fire("load");
    assert.strictEqual(infos[0].body, null);
    assert.strictEqual(xhr._sentBody, bytes.buffer);
  } finally {
    globalThis.TextDecoder = originalTextDecoder;
  }
});

test("request body capture decodes cross-realm ArrayBuffer via toString fallback", async () => {
  const { runInNewContext } = await import("node:vm");
  class BodyXHR extends EventedXHR {
    send(body) {
      this._sentBody = body;
    }
  }
  const XHRClass = class extends BodyXHR {};
  const captured = [];
  const infos = [];
  installGenieWithResponse(XHRClass, captured, (s, t, req) => infos.push(req));

  const json = '{"calls":[{"name":"mailGetAll"}]}';
  const bytes = new TextEncoder().encode(json);
  const crossRealm = runInNewContext(
    "(bytes) => { const out = new ArrayBuffer(bytes.length); new Uint8Array(out).set(bytes); return out; }",
  )(bytes);
  assert.strictEqual(crossRealm instanceof ArrayBuffer, false);
  assert.strictEqual(Object.prototype.toString.call(crossRealm), "[object ArrayBuffer]");
  const xhr = new XHRClass();
  xhr.open("POST", API_URL);
  xhr.send(crossRealm);
  xhr.status = 200;
  xhr.responseText = "{}";
  xhr.fire("load");
  assert.strictEqual(infos[0].body, json);
  assert.strictEqual(xhr._sentBody, crossRealm);
});

test("request body capture decodes an in-limit view of an oversized backing buffer", () => {
  class BodyXHR extends EventedXHR {
    send(body) {
      this._sentBody = body;
    }
  }
  const XHRClass = class extends BodyXHR {};
  const captured = [];
  const infos = [];
  installGenieWithResponse(XHRClass, captured, (s, t, req) => infos.push(req));

  const json = '{"calls":[{"name":"registration","args":{"giftId":"J1jX40Ybf3"}}]}';
  const bytes = new TextEncoder().encode(json);
  const backing = new Uint8Array(MAX_CAPTURED_REQUEST_BODY_BYTES + 16);
  backing.set([0xff, 0xfe], 0);
  backing.set(bytes, 4);
  const view = new Uint8Array(backing.buffer, 4, bytes.length);
  assert.strictEqual(view.byteLength <= MAX_CAPTURED_REQUEST_BODY_BYTES, true);
  assert.strictEqual(backing.buffer.byteLength > MAX_CAPTURED_REQUEST_BODY_BYTES, true);

  const xhr = new XHRClass();
  xhr.open("POST", API_URL);
  xhr.send(view);
  xhr.status = 200;
  xhr.responseText = "{}";
  xhr.fire("load");
  assert.strictEqual(infos[0].body, json);
  assert.strictEqual(xhr._sentBody, view);
});

test("request body capture decodes cross-realm typed array views", async () => {
  const { runInNewContext } = await import("node:vm");
  class BodyXHR extends EventedXHR {
    send(body) {
      this._sentBody = body;
    }
  }
  const XHRClass = class extends BodyXHR {};
  const captured = [];
  const infos = [];
  installGenieWithResponse(XHRClass, captured, (s, t, req) => infos.push(req));

  const json = '{"calls":[{"name":"mailGetAll"}]}';
  const bytes = new TextEncoder().encode(json);
  const crossRealmView = runInNewContext(
    "(bytes) => { const out = new Uint8Array(bytes.length); out.set(bytes); return out; }",
  )(bytes);
  assert.strictEqual(crossRealmView instanceof Uint8Array, false);
  assert.strictEqual(ArrayBuffer.isView(crossRealmView), true);

  const xhr = new XHRClass();
  xhr.open("POST", API_URL);
  xhr.send(crossRealmView);
  xhr.status = 200;
  xhr.responseText = "{}";
  xhr.fire("load");
  assert.strictEqual(infos[0].body, json);
  assert.strictEqual(xhr._sentBody, crossRealmView);

  const spoofed = new Uint8Array(bytes);
  Object.defineProperty(spoofed, Symbol.toStringTag, { value: "ArrayBuffer" });
  xhr.open("POST", API_URL);
  xhr.send(spoofed);
  xhr.status = 200;
  xhr.responseText = "{}";
  xhr.fire("load");
  assert.strictEqual(infos[1].body, json);
  assert.strictEqual(xhr._sentBody, spoofed);
});

test("request body capture rejects bodies larger than the byte limit but still sends them", () => {
  class BodyXHR extends EventedXHR {
    send(body) {
      this._sentBody = body;
    }
  }
  const XHRClass = class extends BodyXHR {};
  const captured = [];
  const infos = [];
  installGenieWithResponse(XHRClass, captured, (s, t, req) => infos.push(req));

  const xhr = new XHRClass();
  xhr.open("POST", API_URL);
  const atLimit = "a".repeat(MAX_CAPTURED_REQUEST_BODY_BYTES);
  xhr.send(atLimit);
  xhr.status = 200;
  xhr.responseText = "{}";
  xhr.fire("load");
  assert.strictEqual(infos[0].body, atLimit);
  assert.strictEqual(xhr._sentBody, atLimit);

  xhr.open("POST", API_URL);
  const overLimit = "a".repeat(MAX_CAPTURED_REQUEST_BODY_BYTES + 1);
  xhr.send(overLimit);
  xhr.status = 200;
  xhr.responseText = "{}";
  xhr.fire("load");
  assert.strictEqual(infos[1].body, null);
  assert.strictEqual(xhr._sentBody, overLimit);

  xhr.open("POST", API_URL);
  const multibyte = "あ".repeat(Math.ceil(MAX_CAPTURED_REQUEST_BODY_BYTES / 3));
  xhr.send(multibyte);
  xhr.status = 200;
  xhr.responseText = "{}";
  xhr.fire("load");
  assert.strictEqual(infos[2].body, null);
  assert.strictEqual(xhr._sentBody, multibyte);

  xhr.open("POST", API_URL);
  const params = new URLSearchParams(
    "x=" + "b".repeat(MAX_CAPTURED_REQUEST_BODY_BYTES),
  );
  xhr.send(params);
  xhr.status = 200;
  xhr.responseText = "{}";
  xhr.fire("load");
  assert.strictEqual(infos[3].body, null);
  assert.strictEqual(xhr._sentBody, params);
});

test("request body capture rejects huge URLSearchParams without serializing them", () => {
  class BodyXHR extends EventedXHR {
    send(body) {
      this._sentBody = body;
    }
  }
  const XHRClass = class extends BodyXHR {};
  const captured = [];
  const infos = [];
  installGenieWithResponse(XHRClass, captured, (s, t, req) => infos.push(req));
  const xhr = new XHRClass();

  const hugeValue = new URLSearchParams();
  hugeValue.append("x", "b".repeat(MAX_CAPTURED_REQUEST_BODY_BYTES));
  let hugeValueToStringCalls = 0;
  hugeValue.toString = () => {
    hugeValueToStringCalls += 1;
    throw new Error("must not serialize huge URLSearchParams");
  };
  xhr.open("POST", API_URL);
  xhr.send(hugeValue);
  xhr.status = 200;
  xhr.responseText = "{}";
  xhr.fire("load");
  assert.strictEqual(infos[0].body, null);
  assert.strictEqual(hugeValueToStringCalls, 0);
  assert.strictEqual(xhr._sentBody, hugeValue);

  const manyEntries = new URLSearchParams();
  for (let i = 0; i < 1000; i += 1) {
    manyEntries.append(`key${i}`, "v".repeat(100));
  }
  let manyEntriesToStringCalls = 0;
  manyEntries.toString = () => {
    manyEntriesToStringCalls += 1;
    throw new Error("must not serialize huge URLSearchParams");
  };
  xhr.open("POST", API_URL);
  xhr.send(manyEntries);
  xhr.status = 200;
  xhr.responseText = "{}";
  xhr.fire("load");
  assert.strictEqual(infos[1].body, null);
  assert.strictEqual(manyEntriesToStringCalls, 0);
  assert.strictEqual(xhr._sentBody, manyEntries);

  const withinLimit = new URLSearchParams();
  withinLimit.append("x", "b".repeat(MAX_CAPTURED_REQUEST_BODY_BYTES - 2));
  xhr.open("POST", API_URL);
  xhr.send(withinLimit);
  xhr.status = 200;
  xhr.responseText = "{}";
  xhr.fire("load");
  assert.strictEqual(
    infos[2].body,
    "x=" + "b".repeat(MAX_CAPTURED_REQUEST_BODY_BYTES - 2),
  );
  assert.strictEqual(xhr._sentBody, withinLimit);
});

test("URLSearchParams capture streams multibyte percent-encoded length without serializing oversized bodies", () => {
  class BodyXHR extends EventedXHR {
    send(body) {
      this._sentBody = body;
    }
  }
  const XHRClass = class extends BodyXHR {};
  const captured = [];
  const infos = [];
  installGenieWithResponse(XHRClass, captured, (s, t, req) => infos.push(req));
  const xhr = new XHRClass();

  const hugeMultibyte = new URLSearchParams();
  hugeMultibyte.append("x", "あ".repeat(25000));
  let hugeToStringCalls = 0;
  hugeMultibyte.toString = () => {
    hugeToStringCalls += 1;
    throw new Error("must not serialize oversized multibyte URLSearchParams");
  };
  xhr.open("POST", API_URL);
  xhr.send(hugeMultibyte);
  xhr.status = 200;
  xhr.responseText = "{}";
  xhr.fire("load");
  assert.strictEqual(infos[0].body, null);
  assert.strictEqual(hugeToStringCalls, 0);
  assert.strictEqual(xhr._sentBody, hugeMultibyte);

  const encodedCharsPerChar = 9;
  const fitsCount = Math.floor(
    (MAX_CAPTURED_REQUEST_BODY_BYTES - 2) / encodedCharsPerChar,
  );
  const within = new URLSearchParams();
  within.append("x", "あ".repeat(fitsCount));
  xhr.open("POST", API_URL);
  xhr.send(within);
  xhr.status = 200;
  xhr.responseText = "{}";
  xhr.fire("load");
  assert.strictEqual(infos[1].body, within.toString());
  assert.strictEqual(xhr._sentBody, within);

  const overByOne = new URLSearchParams();
  overByOne.append("x", "あ".repeat(fitsCount + 1));
  let overToStringCalls = 0;
  overByOne.toString = () => {
    overToStringCalls += 1;
    throw new Error("must not serialize URLSearchParams over byte limit");
  };
  xhr.open("POST", API_URL);
  xhr.send(overByOne);
  xhr.status = 200;
  xhr.responseText = "{}";
  xhr.fire("load");
  assert.strictEqual(infos[2].body, null);
  assert.strictEqual(overToStringCalls, 0);
  assert.strictEqual(xhr._sentBody, overByOne);
});

test("URLSearchParams capture enforces the exact byte limit at every encoded character length", () => {
  class BodyXHR extends EventedXHR {
    send(body) {
      this._sentBody = body;
    }
  }
  const XHRClass = class extends BodyXHR {};
  const captured = [];
  const infos = [];
  installGenieWithResponse(XHRClass, captured, (s, t, req) => infos.push(req));
  const xhr = new XHRClass();

  for (const [char, encodedLength] of URL_ENCODED_LENGTH_CASES) {
    // "x=" is 2 bytes; pad with safe ASCII to land exactly on the limit.
    const paddingForLimit = MAX_CAPTURED_REQUEST_BODY_BYTES - 2 - encodedLength;
    const atLimit = new URLSearchParams();
    atLimit.append("x", char + "a".repeat(paddingForLimit));
    const expectedAtLimit = atLimit.toString();
    assert.strictEqual(
      expectedAtLimit.length,
      MAX_CAPTURED_REQUEST_BODY_BYTES,
      `unexpected URLSearchParams encoding length for ${JSON.stringify(char)}`,
    );

    xhr.open("POST", API_URL);
    xhr.send(atLimit);
    xhr.status = 200;
    xhr.responseText = "{}";
    xhr.fire("load");
    assert.strictEqual(
      infos[infos.length - 1].body,
      expectedAtLimit,
      `body at limit should be captured for ${JSON.stringify(char)}`,
    );
    assert.strictEqual(xhr._sentBody, atLimit);

    const overLimit = new URLSearchParams();
    overLimit.append("x", char + "a".repeat(paddingForLimit + 1));
    assert.strictEqual(
      overLimit.toString().length,
      MAX_CAPTURED_REQUEST_BODY_BYTES + 1,
    );
    let overLimitToStringCalls = 0;
    overLimit.toString = () => {
      overLimitToStringCalls += 1;
      throw new Error("must not serialize URLSearchParams over byte limit");
    };

    xhr.open("POST", API_URL);
    xhr.send(overLimit);
    xhr.status = 200;
    xhr.responseText = "{}";
    xhr.fire("load");
    assert.strictEqual(
      infos[infos.length - 1].body,
      null,
      `body over limit should be rejected for ${JSON.stringify(char)}`,
    );
    assert.strictEqual(overLimitToStringCalls, 0);
    assert.strictEqual(xhr._sentBody, overLimit);
  }
});

test("URLSearchParams capture enforces exact byte limits for multiple entries and long names", () => {
  class BodyXHR extends EventedXHR {
    send(body) {
      this._sentBody = body;
    }
  }
  const XHRClass = class extends BodyXHR {};
  const captured = [];
  const infos = [];
  installGenieWithResponse(XHRClass, captured, (s, t, req) => infos.push(req));
  const xhr = new XHRClass();

  const sendAndCapture = (params) => {
    const index = infos.length;
    xhr.open("POST", API_URL);
    xhr.send(params);
    xhr.status = 200;
    xhr.responseText = "{}";
    xhr.fire("load");
    assert.strictEqual(infos.length, index + 1);
    assert.strictEqual(xhr._sentBody, params);
    return infos[index].body;
  };

  const assertRejectedWithoutSerializing = (params) => {
    assert.strictEqual(
      params.toString().length,
      MAX_CAPTURED_REQUEST_BODY_BYTES + 1,
    );
    let toStringCalls = 0;
    params.toString = () => {
      toStringCalls += 1;
      throw new Error("must not serialize URLSearchParams over byte limit");
    };
    assert.strictEqual(sendAndCapture(params), null);
    assert.strictEqual(toStringCalls, 0);
  };

  // 空でない name/value 2 組: "alpha=" + "&beta=" = 12 バイトの固定長。
  const twoEntriesFixedLength = 12;
  const remaining = MAX_CAPTURED_REQUEST_BODY_BYTES - twoEntriesFixedLength;
  const firstValueLength = Math.floor(remaining / 2);
  const secondValueLength = remaining - firstValueLength;
  const twoEntries = new URLSearchParams();
  twoEntries.append("alpha", "b".repeat(firstValueLength));
  twoEntries.append("beta", "c".repeat(secondValueLength));
  const twoEntriesSerialized = twoEntries.toString();
  assert.strictEqual(
    twoEntriesSerialized.length,
    MAX_CAPTURED_REQUEST_BODY_BYTES,
  );
  assert.strictEqual(sendAndCapture(twoEntries), twoEntriesSerialized);

  const overTwoEntries = new URLSearchParams();
  overTwoEntries.append("alpha", "b".repeat(firstValueLength + 1));
  overTwoEntries.append("beta", "c".repeat(secondValueLength));
  assertRejectedWithoutSerializing(overTwoEntries);

  // 空 name / 空 value を含む組: "=" + "&k=v" + "&=" = 7 バイトの固定長。
  const emptyPartsFixedLength = 7;
  const padLength =
    MAX_CAPTURED_REQUEST_BODY_BYTES - emptyPartsFixedLength;
  const emptyParts = new URLSearchParams();
  emptyParts.append("", "");
  emptyParts.append("k", "v");
  emptyParts.append("", "a".repeat(padLength));
  const emptyPartsSerialized = emptyParts.toString();
  assert.strictEqual(
    emptyPartsSerialized.length,
    MAX_CAPTURED_REQUEST_BODY_BYTES,
  );
  assert.strictEqual(sendAndCapture(emptyParts), emptyPartsSerialized);

  const overEmptyParts = new URLSearchParams();
  overEmptyParts.append("", "");
  overEmptyParts.append("k", "v");
  overEmptyParts.append("", "a".repeat(padLength + 1));
  assertRejectedWithoutSerializing(overEmptyParts);

  // 長い name + 空 value: name 長 = 上限で "=" を足すと MAX+1 になる境界。
  const longNameOver = new URLSearchParams();
  longNameOver.append("n".repeat(MAX_CAPTURED_REQUEST_BODY_BYTES), "");
  assertRejectedWithoutSerializing(longNameOver);

  const longNameAtLimit = new URLSearchParams();
  longNameAtLimit.append("n".repeat(MAX_CAPTURED_REQUEST_BODY_BYTES - 1), "");
  const longNameAtLimitSerialized = longNameAtLimit.toString();
  assert.strictEqual(
    longNameAtLimitSerialized.length,
    MAX_CAPTURED_REQUEST_BODY_BYTES,
  );
  assert.strictEqual(
    sendAndCapture(longNameAtLimit),
    longNameAtLimitSerialized,
  );
});

test("request body byte limit counts UTF-8 bytes without TextEncoder", () => {
  const original = Object.getOwnPropertyDescriptor(globalThis, "TextEncoder");
  Object.defineProperty(globalThis, "TextEncoder", {
    value: undefined,
    configurable: true,
    writable: true,
  });
  try {
    class BodyXHR extends EventedXHR {
      send(body) {
        this._sentBody = body;
      }
    }
    const XHRClass = class extends BodyXHR {};
    const captured = [];
    const infos = [];
    installGenieWithResponse(XHRClass, captured, (s, t, req) => infos.push(req));
    const xhr = new XHRClass();

    const multibyte = "あ".repeat(Math.ceil(MAX_CAPTURED_REQUEST_BODY_BYTES / 3));
    xhr.open("POST", API_URL);
    xhr.send(multibyte);
    xhr.status = 200;
    xhr.responseText = "{}";
    xhr.fire("load");
    assert.strictEqual(infos[0].body, null);
    assert.strictEqual(xhr._sentBody, multibyte);

    const surrogatePair = "😀".repeat(
      Math.floor(MAX_CAPTURED_REQUEST_BODY_BYTES / 4) + 1,
    );
    xhr.open("POST", API_URL);
    xhr.send(surrogatePair);
    xhr.status = 200;
    xhr.responseText = "{}";
    xhr.fire("load");
    assert.strictEqual(infos[1].body, null);

    const small = "あ".repeat(10);
    xhr.open("POST", API_URL);
    xhr.send(small);
    xhr.status = 200;
    xhr.responseText = "{}";
    xhr.fire("load");
    assert.strictEqual(infos[2].body, small);
  } finally {
    if (original) {
      Object.defineProperty(globalThis, "TextEncoder", original);
    } else {
      delete globalThis.TextEncoder;
    }
  }
});

test("send wrapper chains in both install orders", () => {
  for (const genieFirst of [true, false]) {
    class BodyXHR extends EventedXHR {
      send(body) {
        this._sentBody = body;
      }
    }
    const XHRClass = class extends BodyXHR {};
    const captured = [];
    const seen = [];
    const infos = [];
    const onApiResponse = (s, t, req) => infos.push(req);
    if (genieFirst) {
      installGenieWithResponse(XHRClass, captured, onApiResponse);
      installOtherSendWrapper(XHRClass, seen);
    } else {
      installOtherSendWrapper(XHRClass, seen);
      installGenieWithResponse(XHRClass, captured, onApiResponse);
    }

    const xhr = new XHRClass();
    xhr.open("POST", API_URL);
    xhr.send("payload-" + String(genieFirst));
    xhr.status = 200;
    xhr.responseText = '{"results":[]}';
    xhr.fire("load");

    assert.deepStrictEqual(seen, ["payload-" + String(genieFirst)]);
    assert.strictEqual(xhr._sentBody, "payload-" + String(genieFirst));
    assert.strictEqual(infos[0].body, "payload-" + String(genieFirst));
  }
});

test("non-API reopen removes own send/setRequestHeader wrappers and clears markers", () => {
  const XHRClass = freshEventedXHRClass();
  const captured = [];
  const seen = [];
  const infos = [];
  installOtherSendWrapper(XHRClass, seen);
  installGenieWithResponse(XHRClass, captured, (s, t, req) => infos.push(req));

  const xhr = new XHRClass();
  xhr.open("POST", API_URL);
  assert.strictEqual(Object.prototype.hasOwnProperty.call(xhr, "send"), true);
  assert.strictEqual(
    Object.prototype.hasOwnProperty.call(xhr, "setRequestHeader"),
    true,
  );

  xhr.open("POST", "https://other.example.com/");
  assert.strictEqual(Object.prototype.hasOwnProperty.call(xhr, "send"), false);
  assert.strictEqual(
    Object.prototype.hasOwnProperty.call(xhr, "setRequestHeader"),
    false,
  );
  assert.strictEqual(xhr.send, XHRClass.prototype.send);
  assert.strictEqual(xhr.setRequestHeader, XHRClass.prototype.setRequestHeader);

  // 非 API 送信は捕捉せず、他スクリプトの send ラッパーだけが通る。
  xhr.send("non-api");
  assert.deepStrictEqual(seen, ["non-api"]);
  assert.strictEqual(infos.length, 0);

  // 再び API にすると自前ラッパーが再設置され、他スクリプトと連鎖する。
  xhr.open("POST", API_URL);
  assert.strictEqual(Object.prototype.hasOwnProperty.call(xhr, "send"), true);
  xhr.send("api-again");
  xhr.status = 200;
  xhr.responseText = '{"results":[]}';
  xhr.fire("load");
  assert.deepStrictEqual(seen, ["non-api", "api-again"]);
  assert.strictEqual(infos.length, 1);
  assert.strictEqual(infos[0].body, "api-again");
});
