// Tests for the Web Gift bridge (gift-bridge.ts): account resolution, pull
// schedule, result reporting, route A/B selection, shared reload budget, and
// registration/mailGetAll observation.
import { test } from "node:test";
import assert from "node:assert";
import { readFileSync } from "node:fs";
import {
  GIFT_AUTO_CLAIM_ENABLED,
  GIFT_AUTO_CLAIM_KEY,
  GIFT_PANEL_DISMISSED_KEY,
  GIFT_PAUSE_KEY,
  GIFT_PENDING_RESULTS_KEY,
  GIFT_PULL_MINUTES_KEY,
  PLAYER_NAME_STORAGE_KEY,
  __setGiftAutoClaimEnabledForTests,
  beginGiftClaim,
  clearActiveClaim,
  consumeSharedReloadBudget,
  createGiftObserver,
  decideGiftAction,
  enqueuePendingGiftResult,
  extractGiftObservation,
  mailKey,
  filterPanelGifts,
  filterPresentableGifts,
  formatExpiry,
  formatRemaining,
  formatReward,
  giftIdFromLocation,
  giftIdFromUrlString,
  installGiftBridge,
  isAllowedGiftUrl,
  isValidGiftId,
  safeLocalStorage,
  safeSessionStorage,
  activeClaimMatchesCurrentUser,
  normalizePullMinutes,
  observeGiftOutcome,
  observeUrlForGift,
  pullIntervalMs,
  readActiveClaim,
  readMailBaseline,
  reportGiftResultOutcome,
  resolveGiftAccount,
  shouldPullNow,
  invalidateGiftPlayerNameForUser,
  sourceForOrigin,
  storeGiftPlayerName,
  storeGiftPlayerNameForCurrentUser,
  invalidateGiftPlayerNameIfCurrentUser,
  writeActiveClaim,
  writeMailBaseline,
  writePendingGiftResults,
} from "../gift-bridge.ts";
import { AUTH_USER_ID_STORAGE_KEY } from "../toe-bridge.ts";
import { DISABLE_KEY, STORAGE_KEY } from "../auth-recovery.ts";

function memoryStorage(initial = {}) {
  const data = { ...initial };
  return {
    data,
    getItem(k) {
      return Object.prototype.hasOwnProperty.call(data, k) ? data[k] : null;
    },
    setItem(k, v) {
      data[k] = String(v);
    },
    removeItem(k) {
      delete data[k];
    },
  };
}

function boundPlayer(name, userId = "12345") {
  return {
    [AUTH_USER_ID_STORAGE_KEY]: userId,
    [PLAYER_NAME_STORAGE_KEY]: JSON.stringify({ userId, name }),
  };
}

const NOW_MS = Date.parse("2026-12-31T09:00:00Z");

function validGift(overrides = {}) {
  return {
    gift_id: "G1",
    platform: "web",
    url: "https://www.hero-wars.com/?nx_source=group_posting&gift_id=G1",
    expires_at: "2027-01-05T02:00:00Z",
    is_valid: true,
    remaining_seconds: 400000,
    reward: [{ code: "starmoney", name: "Emeralds", amount: 2027 }],
    ...overrides,
  };
}

test("shipped source defaults to NORMAL sentinel and auto-claim disabled", () => {
  const src = readFileSync(new URL("../gift-bridge.ts", import.meta.url), "utf8");
  assert.ok(src.includes('const GIFT_VARIANT: string = "__GIFT_VARIANT_NORMAL__"'));
  __setGiftAutoClaimEnabledForTests(false);
  assert.strictEqual(GIFT_AUTO_CLAIM_ENABLED, false);
});

test("account resolution uses player name only when bound to the live user id", () => {
  const both = memoryStorage(boundPlayer("Alice", "12345"));
  assert.strictEqual(resolveGiftAccount(both), "Alice");
  const idOnly = memoryStorage({ [AUTH_USER_ID_STORAGE_KEY]: "12345" });
  assert.strictEqual(resolveGiftAccount(idOnly), "12345");
  assert.strictEqual(resolveGiftAccount(memoryStorage()), "");
  const legacy = memoryStorage({
    [PLAYER_NAME_STORAGE_KEY]: "Alice",
    [AUTH_USER_ID_STORAGE_KEY]: "12345",
  });
  assert.strictEqual(resolveGiftAccount(legacy), "12345");
  const noUserId = memoryStorage({
    [PLAYER_NAME_STORAGE_KEY]: JSON.stringify({ userId: "12345", name: "Alice" }),
  });
  assert.strictEqual(resolveGiftAccount(noUserId), "");
});

test("account switch invalidates the old player name and falls back to the new user id", () => {
  const storage = memoryStorage(boundPlayer("Alice", "111"));
  assert.strictEqual(resolveGiftAccount(storage), "Alice");

  invalidateGiftPlayerNameForUser(storage, "222");
  assert.strictEqual(storage.data[AUTH_USER_ID_STORAGE_KEY], "111");
  assert.strictEqual(resolveGiftAccount(storage), "111");

  storage.setItem(AUTH_USER_ID_STORAGE_KEY, "222");
  assert.strictEqual(resolveGiftAccount(storage), "222");
  assert.strictEqual(storage.data[PLAYER_NAME_STORAGE_KEY], undefined);

  assert.strictEqual(storeGiftPlayerName(storage, "222", "Bob"), true);
  assert.strictEqual(resolveGiftAccount(storage), "Bob");
});

test("failed auth does not activate a stale name for another user id", () => {
  const storage = memoryStorage(boundPlayer("Alice", "111"));
  storage.setItem(AUTH_USER_ID_STORAGE_KEY, "222");
  invalidateGiftPlayerNameForUser(storage, "222");
  assert.strictEqual(resolveGiftAccount(storage), "222");
  assert.strictEqual(storage.data[PLAYER_NAME_STORAGE_KEY], undefined);

  // Same user id: keeping the already-bound name is still valid.
  const sameUser = memoryStorage(boundPlayer("Alice", "111"));
  invalidateGiftPlayerNameForUser(sameUser, "111");
  assert.strictEqual(resolveGiftAccount(sameUser), "Alice");
});

test("delayed auth response for old user does not overwrite current player name", () => {
  const storage = memoryStorage(boundPlayer("Bob", "222"));
  assert.strictEqual(
    storeGiftPlayerNameForCurrentUser(storage, "111", "Alice"),
    false,
  );
  assert.strictEqual(resolveGiftAccount(storage), "Bob");
  invalidateGiftPlayerNameIfCurrentUser(storage, "111");
  assert.strictEqual(resolveGiftAccount(storage), "Bob");

  assert.strictEqual(
    storeGiftPlayerNameForCurrentUser(storage, "222", "Bob2"),
    true,
  );
  assert.strictEqual(resolveGiftAccount(storage), "Bob2");
});

test("empty playerName is not stored and resolves to the live user id", () => {
  const storage = memoryStorage({ [AUTH_USER_ID_STORAGE_KEY]: "12345" });
  assert.strictEqual(storeGiftPlayerName(storage, "12345", ""), false);
  assert.strictEqual(storage.data[PLAYER_NAME_STORAGE_KEY], undefined);
  assert.strictEqual(resolveGiftAccount(storage), "12345");
  assert.strictEqual(storeGiftPlayerName(storage, "12345", "   "), false);
  assert.strictEqual(resolveGiftAccount(storage), "12345");
});

test("pull interval accepts only 30/60 minutes and defaults to 60", () => {
  assert.strictEqual(normalizePullMinutes(null), 60);
  assert.strictEqual(normalizePullMinutes("30"), 30);
  assert.strictEqual(normalizePullMinutes("60"), 60);
  assert.strictEqual(normalizePullMinutes("15"), 60);
  assert.strictEqual(normalizePullMinutes("oops"), 60);
  assert.strictEqual(pullIntervalMs(30), 30 * 60_000);
});

test("pull schedule runs only while visible and respects the interval", () => {
  const intervalMs = 60 * 60_000;
  assert.strictEqual(
    shouldPullNow({ now: NOW_MS, lastPullAt: 0, intervalMs, visibilityState: "hidden" }),
    false,
  );
  assert.strictEqual(
    shouldPullNow({ now: NOW_MS, lastPullAt: 0, intervalMs, visibilityState: "visible" }),
    true,
  );
  assert.strictEqual(
    shouldPullNow({
      now: NOW_MS + intervalMs - 1,
      lastPullAt: NOW_MS,
      intervalMs,
      visibilityState: "visible",
    }),
    false,
  );
  assert.strictEqual(
    shouldPullNow({
      now: NOW_MS + intervalMs,
      lastPullAt: NOW_MS,
      intervalMs,
      visibilityState: "visible",
    }),
    true,
  );
});

test("presentation filters expired links and formats reward/remaining", () => {
  const gifts = [
    validGift(),
    validGift({ gift_id: "OLD", expires_at: "2026-12-31T08:00:00Z" }),
    validGift({ gift_id: "INVALID", is_valid: false }),
    validGift({ gift_id: "ZERO", remaining_seconds: 0 }),
  ];
  const presentable = filterPresentableGifts(gifts, NOW_MS);
  assert.deepStrictEqual(presentable.map((g) => g.gift_id), ["G1"]);
  assert.strictEqual(formatReward([{ name: "Emeralds", amount: 10 }]), "Emeralds x10");
  assert.strictEqual(formatReward([]), "内容未確認");
  assert.strictEqual(formatRemaining(3660), "1h 1m");
});

test("route A is DEV + opt-in + visible + unpaused only; otherwise route B presents", () => {
  const gift = validGift();
  const base = {
    autoClaimEnabled: false,
    optIn: true,
    visibilityState: "visible",
    paused: false,
    hasActiveClaim: false,
    gifts: [gift],
    nowMs: NOW_MS,
  };
  assert.strictEqual(decideGiftAction(base).kind, "present");
  assert.strictEqual(decideGiftAction({ ...base, autoClaimEnabled: true }).kind, "auto-claim");
  assert.strictEqual(
    decideGiftAction({ ...base, autoClaimEnabled: true, optIn: false }).kind,
    "present",
  );
  assert.strictEqual(
    decideGiftAction({ ...base, autoClaimEnabled: true, visibilityState: "hidden" }).kind,
    "present",
  );
  assert.strictEqual(
    decideGiftAction({ ...base, autoClaimEnabled: true, paused: true }).kind,
    "present",
  );
  assert.strictEqual(
    decideGiftAction({ ...base, autoClaimEnabled: true, hasActiveClaim: true }).kind,
    "present",
  );
  assert.strictEqual(
    decideGiftAction({ ...base, autoClaimEnabled: true, gifts: [] }).kind,
    "none",
  );
});

test("reportGiftResultOutcome POSTs once and classifies 400 as drop", async () => {
  const calls = [];
  const fetchImpl = async (url, init) => {
    calls.push({ url, init });
    return { ok: false, status: 400 };
  };
  const outcome = await reportGiftResultOutcome({
    baseUrl: "http://127.0.0.1:8765",
    account: "Alice",
    giftId: "G1",
    status: "claimed",
    fetchImpl,
  });
  assert.strictEqual(outcome, "drop");
  assert.strictEqual(calls.length, 1);
  assert.strictEqual(calls[0].url, "http://127.0.0.1:8765/gifts/result");
  const body = JSON.parse(calls[0].init.body);
  assert.deepStrictEqual(body, {
    account: "Alice",
    platform: "web",
    gift_id: "G1",
    status: "claimed",
  });
});

test("shared reload budget suppresses navigation within cooldown or kill-switch", () => {
  const now = NOW_MS;
  const session = memoryStorage({
    [STORAGE_KEY]: JSON.stringify({
      lastReloadAt: now - 1000,
      windowStart: now - 1000,
      reloadCount: 1,
    }),
  });
  const local = memoryStorage({
    ...boundPlayer("Alice"),
    [GIFT_AUTO_CLAIM_KEY]: "1",
  });
  assert.strictEqual(
    consumeSharedReloadBudget({ local, session, now: () => now }),
    false,
  );
  let navigated = null;
  assert.strictEqual(
    beginGiftClaim(
      validGift(),
      { local, session, now: () => now, navigate: (u) => (navigated = u) },
      "Alice",
      "auto",
    ),
    false,
  );
  assert.strictEqual(navigated, null);
  assert.strictEqual(readActiveClaim(session), null);

  const freshSession = memoryStorage();
  const disabledLocal = memoryStorage({ [DISABLE_KEY]: "1" });
  assert.strictEqual(
    consumeSharedReloadBudget({ local: disabledLocal, session: freshSession, now: () => now }),
    false,
  );

  const okSession = memoryStorage();
  const baselineLocal = memoryStorage();
  writeMailBaseline(baselineLocal, "Alice", ["id:old"]);
  assert.strictEqual(
    beginGiftClaim(
      validGift(),
      { local: baselineLocal, session: okSession, now: () => now, navigate: (u) => (navigated = u) },
      "Alice",
      "auto",
    ),
    true,
  );
  assert.strictEqual(navigated, validGift().url);
  const active = readActiveClaim(okSession);
  assert.strictEqual(active.gift_id, "G1");
  assert.deepStrictEqual(active.baseline, ["id:old"]);
  assert.strictEqual(
    consumeSharedReloadBudget({ local: baselineLocal, session: okSession, now: () => now }),
    false,
    "second navigation shares the same cooldown",
  );
});

test("observer resolves claimed when a new freebie mail appears", () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  writeMailBaseline(local, "Alice", ["id:old"]);
  writeActiveClaim(session, {
    account: "Alice",
    platform: "web",
    gift_id: "G1",
    url: validGift().url,
    started_at: NOW_MS - 5000,
    baseline: ["id:old"],
  });
  const reports = [];
  const observer = createGiftObserver({
    local,
    session,
    getAccount: () => "Alice",
    now: () => NOW_MS,
    report: (p) => reports.push(p),
  });
  const requestBody = JSON.stringify({
    calls: [
      { name: "registration", args: { giftId: "G1" }, ident: "reg" },
      { name: "mailGetAll", args: {}, ident: "mail" },
    ],
  });
  const responseText = JSON.stringify({
    results: [
      { ident: "reg", result: { response: { isNewUser: false, userId: "1" } } },
      {
        ident: "mail",
        result: {
          response: {
            mail: [
              { id: "old", type: "freebie", senderId: -306, ctime: 100, reward: {} },
              { id: "new", type: "freebie", senderId: -306, ctime: NOW_MS / 1000, reward: { starmoney: 2027 } },
            ],
          },
        },
      },
    ],
  });
  observer.handleApiResponse(200, responseText, { method: "POST", body: requestBody });
  assert.deepStrictEqual(reports, [
    {
      giftId: "G1",
      status: "claimed",
      platform: "web",
      account: "Alice",
      url: validGift().url,
      source: "result",
    },
  ]);
  assert.strictEqual(readActiveClaim(session), null);
  assert.deepStrictEqual(readMailBaseline(local, "Alice"), ["id:old", "id:new"]);
});

test("observer resolves already when no new freebie mail appears", () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  writeActiveClaim(session, {
    account: "Alice",
    platform: "web",
    gift_id: "G1",
    url: validGift().url,
    started_at: NOW_MS - 5000,
    baseline: ["id:old"],
  });
  const reports = [];
  const observer = createGiftObserver({
    local,
    session,
    getAccount: () => "Alice",
    now: () => NOW_MS,
    report: (p) => reports.push(p),
  });
  const requestBody = JSON.stringify({
    calls: [
      { name: "registration", args: { giftId: "G1" }, ident: "reg" },
      { name: "mailGetAll", args: {}, ident: "mail" },
    ],
  });
  const responseText = JSON.stringify({
    results: [
      { ident: "reg", result: { response: { isNewUser: false, userId: "1" } } },
      {
        ident: "mail",
        result: {
          response: {
            mail: [
              { id: "old", type: "freebie", senderId: -306, ctime: 100, reward: {} },
            ],
          },
        },
      },
    ],
  });
  observer.handleApiResponse(200, responseText, { method: "POST", body: requestBody });
  assert.deepStrictEqual(reports, [
    {
      giftId: "G1",
      status: "already",
      platform: "web",
      account: "Alice",
      url: validGift().url,
      source: "result",
    },
  ]);
});

test("observer times out with error after 30s and clears active claim", () => {
  const session = memoryStorage();
  writeActiveClaim(session, {
    account: "Alice",
    platform: "web",
    gift_id: "G1",
    url: validGift().url,
    started_at: NOW_MS - 31000,
    baseline: [],
  });
  const reports = [];
  const observer = createGiftObserver({
    local: memoryStorage(),
    session,
    getAccount: () => "Alice",
    now: () => NOW_MS,
    report: (p) => reports.push(p),
  });
  observer.checkTimeout(NOW_MS);
  assert.strictEqual(reports.length, 1);
  assert.strictEqual(reports[0].status, "error");
  assert.strictEqual(reports[0].giftId, "G1");
  assert.strictEqual(reports[0].platform, "web");
  assert.strictEqual(reports[0].account, "Alice");
  assert.strictEqual(readActiveClaim(session), null);
});

test("installGiftBridge redraws panel when registration observation creates an active claim", async () => {
  const local = memoryStorage({
    ...boundPlayer("Alice"),
    [GIFT_PULL_MINUTES_KEY]: "60",
  });
  const session = memoryStorage();
  const rendered = [];
  const g2 = validGift({
    gift_id: "G2",
    url: "https://www.hero-wars.com/?nx_source=group_posting&gift_id=G2",
  });
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl: async (url) => {
      if (url.includes("/gifts/latest")) {
        return {
          ok: true,
          status: 200,
          json: async () => ({ gifts: [validGift(), g2] }),
        };
      }
      return { ok: true, status: 200 };
    },
    local,
    session,
    document: { visibilityState: "visible" },
    location: null,
    navigate: () => {},
    renderPanel: (gifts) => rendered.push(gifts.map((g) => g.gift_id)),
    log: () => {},
  });
  const requestBody = JSON.stringify({
    calls: [{ name: "registration", args: { giftId: "G1" }, ident: "reg" }],
  });
  const responseText = JSON.stringify({
    results: [{ ident: "reg", result: { response: { isNewUser: false } } }],
  });
  try {
    await new Promise((r) => setTimeout(r, 0));
    assert.deepStrictEqual(rendered[rendered.length - 1], ["G1", "G2"]);
    controller.handleApiResponse(200, responseText, {
      method: "POST",
      body: requestBody,
    });
    assert.strictEqual(readActiveClaim(session).gift_id, "G1");
    assert.deepStrictEqual(rendered[rendered.length - 1], ["G2"]);
  } finally {
    controller.stop();
  }
});

test("installGiftBridge removes claimed gift from panel after mail observation resolves active claim", async () => {
  const local = memoryStorage({
    ...boundPlayer("Alice"),
    [GIFT_PULL_MINUTES_KEY]: "60",
  });
  const session = memoryStorage();
  const rendered = [];
  const g2 = validGift({
    gift_id: "G2",
    url: "https://www.hero-wars.com/?nx_source=group_posting&gift_id=G2",
  });
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl: async (url) => {
      if (url.includes("/gifts/latest")) {
        return {
          ok: true,
          status: 200,
          json: async () => ({ gifts: [validGift(), g2] }),
        };
      }
      return { ok: true, status: 200 };
    },
    local,
    session,
    document: { visibilityState: "visible" },
    location: null,
    navigate: () => {},
    renderPanel: (gifts) => rendered.push(gifts.map((g) => g.gift_id)),
    log: () => {},
  });
  const requestBody = JSON.stringify({
    calls: [
      { name: "registration", args: { giftId: "G1" }, ident: "reg" },
      { name: "mailGetAll", args: {}, ident: "mail" },
    ],
  });
  const responseText = JSON.stringify({
    results: [
      { ident: "reg", result: { response: { isNewUser: false } } },
      {
        ident: "mail",
        result: {
          response: {
            mail: [
              { id: "old", type: "freebie", senderId: -306, ctime: 1, reward: {} },
            ],
          },
        },
      },
    ],
  });
  try {
    await new Promise((r) => setTimeout(r, 0));
    assert.deepStrictEqual(rendered, [["G1", "G2"]]);
    controller.handleApiResponse(200, responseText, {
      method: "POST",
      body: requestBody,
    });
    assert.strictEqual(readActiveClaim(session), null);
    assert.deepStrictEqual(rendered, [["G1", "G2"], ["G2"]]);
  } finally {
    controller.stop();
  }
});

test("installGiftBridge claimed resolution never redisplays the claimed gift", async () => {
  const local = memoryStorage({
    ...boundPlayer("Alice"),
    [GIFT_PULL_MINUTES_KEY]: "60",
  });
  const session = memoryStorage();
  const rendered = [];
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl: async (url) => {
      if (url.includes("/gifts/latest")) {
        return {
          ok: true,
          status: 200,
          json: async () => ({ gifts: [validGift()] }),
        };
      }
      return { ok: true, status: 200 };
    },
    local,
    session,
    document: { visibilityState: "visible" },
    location: null,
    navigate: () => {},
    renderPanel: (gifts) => rendered.push(gifts.map((g) => g.gift_id)),
    log: () => {},
  });
  const requestBody = JSON.stringify({
    calls: [
      { name: "registration", args: { giftId: "G1" }, ident: "reg" },
      { name: "mailGetAll", args: {}, ident: "mail" },
    ],
  });
  const responseText = JSON.stringify({
    results: [
      { ident: "reg", result: { response: { isNewUser: false } } },
      {
        ident: "mail",
        result: {
          response: {
            mail: [
              { id: "old", type: "freebie", senderId: -306, ctime: 1, reward: {} },
              {
                id: "new",
                type: "freebie",
                senderId: -306,
                ctime: NOW_MS / 1000,
                reward: {},
              },
            ],
          },
        },
      },
    ],
  });
  try {
    await new Promise((r) => setTimeout(r, 0));
    assert.deepStrictEqual(rendered, [["G1"]]);
    controller.handleApiResponse(200, responseText, {
      method: "POST",
      body: requestBody,
    });
    assert.strictEqual(readActiveClaim(session), null);
    assert.deepStrictEqual(rendered, [["G1"], []]);
  } finally {
    controller.stop();
  }
});

test("installGiftBridge removes resolved gifts even when the account is unavailable", async () => {
  const local = memoryStorage({
    ...boundPlayer("Alice"),
    [GIFT_PULL_MINUTES_KEY]: "60",
  });
  const session = memoryStorage();
  const rendered = [];
  const fetchCalls = [];
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl: async (url) => {
      fetchCalls.push(url);
      if (url.includes("/gifts/latest")) {
        return {
          ok: true,
          status: 200,
          json: async () => ({ gifts: [validGift()] }),
        };
      }
      return { ok: true, status: 200 };
    },
    local,
    session,
    document: { visibilityState: "visible" },
    location: null,
    navigate: () => {},
    renderPanel: (gifts) => rendered.push(gifts.map((g) => g.gift_id)),
    log: () => {},
  });
  const requestBody = JSON.stringify({
    calls: [{ name: "mailGetAll", args: {}, ident: "mail" }],
  });
  const responseText = JSON.stringify({
    results: [
      { ident: "mail", result: { response: { mail: [] } } },
    ],
  });
  try {
    await new Promise((r) => setTimeout(r, 0));
    assert.deepStrictEqual(rendered, [["G1"]]);
    delete local.data[AUTH_USER_ID_STORAGE_KEY];
    delete local.data[PLAYER_NAME_STORAGE_KEY];
    writeActiveClaim(session, {
      account: "",
      platform: "web",
      gift_id: "G1",
      url: validGift().url,
      started_at: NOW_MS - 5000,
      baseline: [],
    });
    controller.handleApiResponse(200, responseText, {
      method: "POST",
      body: requestBody,
    });
    assert.strictEqual(readActiveClaim(session), null);
    assert.deepStrictEqual(rendered, [["G1"], []]);
    assert.ok(!fetchCalls.some((url) => url.endsWith("/gifts/result")));
  } finally {
    controller.stop();
  }
});

test("installGiftBridge redraws panel when active claim times out", async () => {
  const local = memoryStorage({
    ...boundPlayer("Alice"),
    [GIFT_PULL_MINUTES_KEY]: "60",
  });
  const session = memoryStorage();
  const rendered = [];
  let now = NOW_MS;
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => now,
    fetchImpl: async (url) => {
      if (url.includes("/gifts/latest")) {
        return {
          ok: true,
          status: 200,
          json: async () => ({ gifts: [validGift()] }),
        };
      }
      return { ok: true, status: 200 };
    },
    local,
    session,
    document: { visibilityState: "visible" },
    location: null,
    navigate: () => {},
    renderPanel: (gifts) => rendered.push(gifts.map((g) => g.gift_id)),
    log: () => {},
  });
  const requestBody = JSON.stringify({
    calls: [{ name: "registration", args: { giftId: "G1" }, ident: "reg" }],
  });
  const responseText = JSON.stringify({
    results: [{ ident: "reg", result: { response: { isNewUser: false } } }],
  });
  try {
    await new Promise((r) => setTimeout(r, 0));
    assert.deepStrictEqual(rendered[rendered.length - 1], ["G1"]);
    controller.handleApiResponse(200, responseText, {
      method: "POST",
      body: requestBody,
    });
    assert.strictEqual(readActiveClaim(session).gift_id, "G1");
    assert.deepStrictEqual(rendered[rendered.length - 1], []);
    now += 31_000;
    controller.checkTimeout();
    assert.strictEqual(readActiveClaim(session), null);
    assert.deepStrictEqual(rendered, [["G1"], [], ["G1"]]);
  } finally {
    controller.stop();
  }
});

test("installGiftBridge redraws panel once when registration error clears active claim", async () => {
  const local = memoryStorage({
    ...boundPlayer("Alice"),
    [GIFT_PULL_MINUTES_KEY]: "60",
  });
  const session = memoryStorage();
  const rendered = [];
  writeActiveClaim(session, {
    account: "Alice",
    userId: "12345",
    platform: "web",
    gift_id: "G1",
    url: validGift().url,
    started_at: NOW_MS - 5000,
    baseline: [],
  });
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl: async (url) => {
      if (url.includes("/gifts/latest")) {
        return {
          ok: true,
          status: 200,
          json: async () => ({ gifts: [validGift()] }),
        };
      }
      return { ok: true, status: 200 };
    },
    local,
    session,
    document: { visibilityState: "visible" },
    location: null,
    navigate: () => {},
    renderPanel: (gifts) => rendered.push(gifts.map((g) => g.gift_id)),
    log: () => {},
  });
  const requestBody = JSON.stringify({
    calls: [{ name: "registration", args: { giftId: "G1" }, ident: "reg" }],
  });
  const responseText = JSON.stringify({
    results: [{ ident: "reg", error: { name: "GiftNotFound" } }],
  });
  try {
    await new Promise((r) => setTimeout(r, 0));
    assert.deepStrictEqual(rendered, [[]]);
    controller.handleApiResponse(200, responseText, {
      method: "POST",
      body: requestBody,
    });
    assert.strictEqual(readActiveClaim(session), null);
    assert.deepStrictEqual(rendered, [[], ["G1"]]);
  } finally {
    controller.stop();
  }
});

test("observer reports registration error with active claim platform and account", () => {
  const local = memoryStorage({ ...boundPlayer("Bob") });
  const session = memoryStorage();
  writeActiveClaim(session, {
    account: "Alice",
    platform: "facebook",
    gift_id: "FB1",
    url: "https://www.facebook.com/?gift_id=FB1",
    started_at: NOW_MS - 5000,
    baseline: [],
  });
  const reports = [];
  const observer = createGiftObserver({
    local,
    session,
    getAccount: () => "Bob",
    now: () => NOW_MS,
    report: (p) => reports.push(p),
  });
  const requestBody = JSON.stringify({
    calls: [{ name: "registration", args: { giftId: "FB1" }, ident: "reg" }],
  });
  const responseText = JSON.stringify({
    results: [{ ident: "reg", error: { name: "GiftNotFound" } }],
  });
  observer.handleApiResponse(200, responseText, { method: "POST", body: requestBody });
  assert.deepStrictEqual(reports, [
    {
      giftId: "FB1",
      status: "error",
      error: "GiftNotFound",
      platform: "facebook",
      account: "Alice",
      url: "https://www.facebook.com/?gift_id=FB1",
      source: "result",
    },
  ]);
  assert.strictEqual(readActiveClaim(session), null);
});

test("observer stores baseline mail ids on normal page loads", () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  const observer = createGiftObserver({
    local,
    session,
    getAccount: () => "Alice",
    now: () => NOW_MS,
    report: () => {
      throw new Error("must not report without active claim");
    },
  });
  const requestBody = JSON.stringify({
    calls: [{ name: "mailGetAll", args: {}, ident: "mail" }],
  });
  const responseText = JSON.stringify({
    results: [
      {
        ident: "mail",
        result: {
          response: {
            mail: [{ id: "m1", type: "freebie", senderId: -306, ctime: 1, reward: {} }],
          },
        },
      },
    ],
  });
  observer.handleApiResponse(200, responseText, { method: "POST", body: requestBody });
  assert.deepStrictEqual(readMailBaseline(local, "Alice"), ["id:m1"]);
});

test("extractGiftObservation reads registration giftId and mail list", () => {
  const requestBody = JSON.stringify({
    calls: [
      {
        name: "registration",
        args: { giftId: "G1", user: { referrer: { type: "group_posting_boxweb" } } },
      },
      { name: "mailGetAll", args: {} },
    ],
  });
  const responseText = JSON.stringify({
    results: [
      { result: { response: { isNewUser: false } } },
      {
        result: {
          response: {
            mail: [{ id: "1", type: "freebie", senderId: -306, ctime: 1, reward: {} }],
          },
        },
      },
    ],
  });
  const obs = extractGiftObservation(responseText, requestBody);
  assert.strictEqual(obs.registration.giftId, "G1");
  assert.strictEqual("referrerType" in obs.registration, false);
  assert.strictEqual(obs.registration.ok, true);
  assert.strictEqual(obs.mails.length, 1);
});

test("installGiftBridge pulls, presents in normal build, and auto-claims only in DEV opt-in", async () => {
  async function runMode(enabled) {
    __setGiftAutoClaimEnabledForTests(enabled);
    const local = memoryStorage({
      ...boundPlayer("Alice"),
      [GIFT_AUTO_CLAIM_KEY]: "1",
      [GIFT_PULL_MINUTES_KEY]: "30",
    });
    const session = memoryStorage();
    const navigated = [];
    const rendered = [];
    const fetchCalls = [];
    const fetchImpl = async (url) => {
      fetchCalls.push(url);
      return {
        ok: true,
        status: 200,
        json: async () => ({ account: "Alice", gifts: [validGift()] }),
      };
    };
    const controller = installGiftBridge({
      authServerUrl: "http://127.0.0.1:8765",
      now: () => NOW_MS,
      fetchImpl,
      local,
      session,
      document: { visibilityState: "visible" },
      navigate: (url) => navigated.push(url),
      renderPanel: (gifts) => rendered.push(gifts.map((g) => g.gift_id)),
      log: () => {},
    });
    try {
      await controller.pull();
      await new Promise((r) => setTimeout(r, 0));
    } finally {
      controller.stop();
    }
    __setGiftAutoClaimEnabledForTests(false);
    return { navigated, rendered, fetchCalls, session };
  }

  const normal = await runMode(false);
  assert.strictEqual(normal.fetchCalls.length, 1);
  assert.ok(normal.fetchCalls[0].includes("/gifts/latest?account=Alice"));
  assert.deepStrictEqual(normal.rendered, [["G1"]]);
  assert.deepStrictEqual(normal.navigated, []);

  const dev = await runMode(true);
  assert.deepStrictEqual(dev.navigated, [validGift().url]);
  assert.strictEqual(readActiveClaim(dev.session).gift_id, "G1");
  assert.deepStrictEqual(dev.rendered[dev.rendered.length - 1], []);
});

test("installGiftBridge pause flag prevents auto-claim navigation", async () => {
  __setGiftAutoClaimEnabledForTests(true);
  const local = memoryStorage({
    ...boundPlayer("Alice"),
    [GIFT_AUTO_CLAIM_KEY]: "1",
    [GIFT_PAUSE_KEY]: "1",
  });
  const session = memoryStorage();
  const navigated = [];
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl: async () => ({
      ok: true,
      json: async () => ({ gifts: [validGift()] }),
    }),
    local,
    session,
    document: { visibilityState: "visible" },
    navigate: (url) => navigated.push(url),
    renderPanel: () => {},
    log: () => {},
  });
  try {
    await controller.pull();
  } finally {
    controller.stop();
    __setGiftAutoClaimEnabledForTests(false);
  }
  assert.deepStrictEqual(navigated, []);
});

test("giftIdFromLocation reads gift_id from search and full href", () => {
  assert.strictEqual(
    giftIdFromLocation({ search: "?nx_source=group_posting&gift_id=G1", href: "https://www.hero-wars.com/" }),
    "G1",
  );
  assert.strictEqual(
    giftIdFromLocation({ search: "", href: "https://www.hero-wars.com/?gift_id=G2" }),
    "G2",
  );
  assert.strictEqual(giftIdFromLocation({ search: "?foo=1", href: "https://www.hero-wars.com/" }), null);
  assert.strictEqual(giftIdFromLocation(null), null);
});

test("observer resolves a gift_id present in the current page URL without an active claim", () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  writeMailBaseline(local, "Alice", ["id:old"]);
  const reports = [];
  const observer = createGiftObserver({
    local,
    session,
    getAccount: () => "Alice",
    now: () => NOW_MS,
    report: (p) => reports.push(p),
  });
  writeActiveClaim(session, {
    account: "Alice",
    platform: "web",
    gift_id: "2bftVGIDY2",
    url: "https://www.hero-wars.com/?gift_id=2bftVGIDY2",
    started_at: NOW_MS,
    baseline: ["id:old"],
    origin: "url",
  });
  const requestBody = JSON.stringify({
    calls: [
      { name: "registration", args: { giftId: "2bftVGIDY2" }, ident: "reg" },
      { name: "mailGetAll", args: {}, ident: "mail" },
    ],
  });
  const responseText = JSON.stringify({
    results: [
      { ident: "reg", result: { response: { isNewUser: false } } },
      {
        ident: "mail",
        result: {
          response: {
            mail: [{ id: "old", type: "freebie", senderId: -306, ctime: 1, reward: {} }],
          },
        },
      },
    ],
  });
  observer.handleApiResponse(200, responseText, { method: "POST", body: requestBody });
  assert.deepStrictEqual(reports, [
    {
      giftId: "2bftVGIDY2",
      status: "already",
      platform: "web",
      account: "Alice",
      url: "https://www.hero-wars.com/?gift_id=2bftVGIDY2",
      source: "url",
    },
  ]);
  assert.strictEqual(readActiveClaim(session), null);
});

test("observer synthesizes an active claim from registration giftId when none was stored", () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  writeMailBaseline(local, "Alice", ["id:old"]);
  const reports = [];
  const observer = createGiftObserver({
    local,
    session,
    getAccount: () => "Alice",
    now: () => NOW_MS,
    report: (p) => reports.push(p),
  });
  const requestBody = JSON.stringify({
    calls: [
      { name: "registration", args: { giftId: "G1" }, ident: "reg" },
      { name: "mailGetAll", args: {}, ident: "mail" },
    ],
  });
  const responseText = JSON.stringify({
    results: [
      { ident: "reg", result: { response: { isNewUser: false } } },
      {
        ident: "mail",
        result: {
          response: {
            mail: [
              { id: "old", type: "freebie", senderId: -306, ctime: 1, reward: {} },
              { id: "new", type: "freebie", senderId: -306, ctime: NOW_MS / 1000, reward: {} },
            ],
          },
        },
      },
    ],
  });
  observer.handleApiResponse(200, responseText, { method: "POST", body: requestBody });
  assert.deepStrictEqual(reports, [
    {
      giftId: "G1",
      status: "claimed",
      platform: "web",
      account: "Alice",
      url: "https://www.hero-wars.com/?nx_source=group_posting&gift_id=G1",
      source: "registration",
    },
  ]);
  assert.strictEqual(readActiveClaim(session), null);
});

test("observer resolves a URL gift when only mailGetAll is observed", () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  writeMailBaseline(local, "Alice", ["id:old"]);
  writeActiveClaim(session, {
    account: "Alice",
    platform: "web",
    gift_id: "G1",
    url: "https://www.hero-wars.com/?gift_id=G1",
    started_at: NOW_MS,
    baseline: ["id:old"],
    origin: "url",
  });
  const reports = [];
  const observer = createGiftObserver({
    local,
    session,
    getAccount: () => "Alice",
    now: () => NOW_MS,
    report: (p) => reports.push(p),
  });
  const requestBody = JSON.stringify({
    calls: [{ name: "mailGetAll", args: {}, ident: "mail" }],
  });
  const responseText = JSON.stringify({
    results: [
      {
        ident: "mail",
        result: {
          response: {
            mail: [{ id: "old", type: "freebie", senderId: -306, ctime: 1, reward: {} }],
          },
        },
      },
    ],
  });
  observer.handleApiResponse(200, responseText, { method: "POST", body: requestBody });
  assert.deepStrictEqual(reports, [
    {
      giftId: "G1",
      status: "already",
      platform: "web",
      account: "Alice",
      url: "https://www.hero-wars.com/?gift_id=G1",
      source: "url",
    },
  ]);
});

test("installGiftBridge adopts a gift_id from the current URL on load", () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  writeMailBaseline(local, "Alice", ["id:old"]);
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl: async () => ({ ok: false, status: 204 }),
    local,
    session,
    document: { visibilityState: "hidden" },
    location: { search: "?gift_id=G1&nx_source=group_posting", href: "https://www.hero-wars.com/?gift_id=G1" },
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  try {
    const active = readActiveClaim(session);
    assert.strictEqual(active.gift_id, "G1");
    assert.strictEqual(active.origin, "url");
    assert.deepStrictEqual(active.baseline, ["id:old"]);
  } finally {
    controller.stop();
  }
});


test("manual route B open works even during shared reload cooldown", () => {
  const now = NOW_MS;
  const session = memoryStorage({
    [STORAGE_KEY]: JSON.stringify({
      lastReloadAt: now - 1000,
      windowStart: now - 1000,
      reloadCount: 1,
    }),
  });
  const local = memoryStorage({ ...boundPlayer("Alice") });
  let navigated = null;
  assert.strictEqual(
    beginGiftClaim(
      validGift(),
      { local, session, now: () => now, navigate: (u) => (navigated = u) },
      "Alice",
      "manual",
    ),
    true,
  );
  assert.strictEqual(navigated, validGift().url);
  const active = readActiveClaim(session);
  assert.strictEqual(active.origin, "manual");
  assert.strictEqual(
    consumeSharedReloadBudget({ local, session, now: () => now }),
    false,
  );
});

test("observer resolves already when mail list is empty under mail field", () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  writeMailBaseline(local, "Alice", ["id:old"]);
  writeActiveClaim(session, {
    account: "Alice",
    platform: "web",
    gift_id: "G1",
    url: validGift().url,
    started_at: NOW_MS - 5000,
    baseline: ["id:old"],
  });
  const reports = [];
  const observer = createGiftObserver({
    local,
    session,
    getAccount: () => "Alice",
    now: () => NOW_MS,
    report: (p) => reports.push(p),
  });
  const requestBody = JSON.stringify({
    calls: [{ name: "mailGetAll", args: {}, ident: "mail" }],
  });
  const responseText = JSON.stringify({
    results: [
      {
        ident: "mail",
        result: { response: { mail: [] } },
      },
    ],
  });
  observer.handleApiResponse(200, responseText, { method: "POST", body: requestBody });
  assert.deepStrictEqual(reports, [
    {
      giftId: "G1",
      status: "already",
      platform: "web",
      account: "Alice",
      url: validGift().url,
      source: "result",
    },
  ]);
  assert.strictEqual(readActiveClaim(session), null);
});

test("observer resolves claimed when mail is empty and letters holds the new freebie", () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  writeMailBaseline(local, "Alice", ["id:old"]);
  writeActiveClaim(session, {
    account: "Alice",
    platform: "web",
    gift_id: "G1",
    url: validGift().url,
    started_at: NOW_MS - 5000,
    baseline: ["id:old"],
  });
  const reports = [];
  const observer = createGiftObserver({
    local,
    session,
    getAccount: () => "Alice",
    now: () => NOW_MS,
    report: (p) => reports.push(p),
  });
  const requestBody = JSON.stringify({
    calls: [{ name: "mailGetAll", args: {}, ident: "mail" }],
  });
  const responseText = JSON.stringify({
    results: [
      {
        ident: "mail",
        result: {
          response: {
            mail: [],
            letters: [
              { id: "old", type: "freebie", senderId: -306, ctime: 1, reward: {} },
              {
                id: "new",
                type: "freebie",
                senderId: -306,
                ctime: NOW_MS / 1000,
                reward: {},
              },
            ],
          },
        },
      },
    ],
  });
  observer.handleApiResponse(200, responseText, { method: "POST", body: requestBody });
  assert.deepStrictEqual(reports, [
    {
      giftId: "G1",
      status: "claimed",
      platform: "web",
      account: "Alice",
      url: validGift().url,
      source: "result",
    },
  ]);
  assert.strictEqual(readActiveClaim(session), null);
  assert.deepStrictEqual(readMailBaseline(local, "Alice"), ["id:old", "id:new"]);
});

test("observer resolves active claim as already for empty or all-null letters lists", () => {
  for (const letters of [[], [null]]) {
    const local = memoryStorage({ ...boundPlayer("Alice") });
    const session = memoryStorage();
    writeMailBaseline(local, "Alice", ["id:old"]);
    writeActiveClaim(session, {
      account: "Alice",
      platform: "web",
      gift_id: "G1",
      url: validGift().url,
      started_at: NOW_MS - 5000,
      baseline: ["id:old"],
    });
    const reports = [];
    const observer = createGiftObserver({
      local,
      session,
      getAccount: () => "Alice",
      now: () => NOW_MS,
      report: (p) => reports.push(p),
    });
    const requestBody = JSON.stringify({
      calls: [{ name: "mailGetAll", args: {}, ident: "mail" }],
    });
    const responseText = JSON.stringify({
      results: [
        { ident: "mail", result: { response: { letters } } },
      ],
    });
    observer.handleApiResponse(200, responseText, {
      method: "POST",
      body: requestBody,
    });
    assert.deepStrictEqual(reports, [
      {
        giftId: "G1",
        status: "already",
        platform: "web",
        account: "Alice",
        url: validGift().url,
        source: "result",
      },
    ]);
    assert.strictEqual(readActiveClaim(session), null);
    assert.deepStrictEqual(readMailBaseline(local, "Alice"), []);
  }
});

test("extractGiftObservation extracts letters mail lists, filters nulls, and rejects malformed lists", () => {
  const requestBody = JSON.stringify({
    calls: [{ name: "mailGetAll", args: {}, ident: "mail" }],
  });
  const freebie = {
    id: "new",
    type: "freebie",
    senderId: -306,
    ctime: 1,
    reward: {},
  };
  const obs = extractGiftObservation(
    JSON.stringify({
      results: [
        {
          ident: "mail",
          result: { response: { mail: [], letters: [freebie, null] } },
        },
      ],
    }),
    requestBody,
  );
  assert.deepStrictEqual(obs.mails, [freebie]);

  const emptyObs = extractGiftObservation(
    JSON.stringify({
      results: [
        { ident: "mail", result: { response: { letters: [] } } },
      ],
    }),
    requestBody,
  );
  assert.deepStrictEqual(emptyObs.mails, []);

  const nullOnlyObs = extractGiftObservation(
    JSON.stringify({
      results: [
        { ident: "mail", result: { response: { letters: [null] } } },
      ],
    }),
    requestBody,
  );
  assert.deepStrictEqual(nullOnlyObs.mails, []);

  const malformedObs = extractGiftObservation(
    JSON.stringify({
      results: [
        {
          ident: "mail",
          result: { response: { mail: { letters: "bad", x: [] } } },
        },
      ],
    }),
    requestBody,
  );
  assert.strictEqual(malformedObs, null);
});

test("extractGiftObservation accepts all mail list keys in direct, envelope, and nested shapes", () => {
  const requestBody = JSON.stringify({
    calls: [{ name: "mailGetAll", args: {}, ident: "mail" }],
  });
  const freebie = {
    id: "new",
    type: "freebie",
    senderId: -306,
    ctime: 1,
    reward: {},
  };
  for (const key of ["mail", "mails", "messages", "list", "letters"]) {
    const details = [
      { results: [{ ident: "mail", response: { [key]: [freebie] } }] },
      {
        results: [
          {
            ident: "mail",
            result: { response: { [key]: [freebie] } },
          },
        ],
      },
      {
        results: [
          {
            ident: "mail",
            result: { response: { [key]: { letters: [freebie] } } },
          },
        ],
      },
      {
        results: [
          {
            ident: "mail",
            result: { response: { mail: { [key]: [freebie] } } },
          },
        ],
      },
    ];
    for (const detail of details) {
      const obs = extractGiftObservation(JSON.stringify(detail), requestBody);
      assert.ok(obs, `expected observation for key ${key}`);
      assert.deepStrictEqual(obs.mails, [freebie]);
    }
  }
});

test("extractGiftObservation treats empty candidates under every mail list key as empty", () => {
  const requestBody = JSON.stringify({
    calls: [{ name: "mailGetAll", args: {}, ident: "mail" }],
  });
  const freebie = {
    id: "new",
    type: "freebie",
    senderId: -306,
    ctime: 1,
    reward: {},
  };
  for (const key of ["mail", "mails", "messages", "list", "letters"]) {
    for (const response of [
      { [key]: [] },
      { [key]: [null] },
      { [key]: { letters: [] } },
    ]) {
      const obs = extractGiftObservation(
        JSON.stringify({
          results: [{ ident: "mail", result: { response } }],
        }),
        requestBody,
      );
      assert.ok(obs, `expected observation for key ${key}`);
      assert.deepStrictEqual(obs.mails, []);
    }
    const other = key === "letters" ? "mail" : "letters";
    const combined = extractGiftObservation(
      JSON.stringify({
        results: [
          {
            ident: "mail",
            result: { response: { [key]: [], [other]: [freebie] } },
          },
        ],
      }),
      requestBody,
    );
    assert.ok(combined, `expected observation for combined key ${key}`);
    assert.deepStrictEqual(combined.mails, [freebie]);
  }
});

test("extractGiftObservation rejects malformed lists under every mail list key", () => {
  const requestBody = JSON.stringify({
    calls: [{ name: "mailGetAll", args: {}, ident: "mail" }],
  });
  const freebie = {
    id: "new",
    type: "freebie",
    senderId: -306,
    ctime: 1,
    reward: {},
  };
  for (const key of ["mail", "mails", "messages", "list", "letters"]) {
    for (const response of [
      { [key]: "bad" },
      { [key]: ["not-a-mail"] },
      { [key]: [{ foo: "bar" }] },
      { [key]: [{ id: "x", result: {}, ident: "body" }] },
      { [key]: { foo: [freebie] } },
      { [key]: { foo: [] } },
    ]) {
      const obs = extractGiftObservation(
        JSON.stringify({
          results: [{ ident: "mail", result: { response } }],
        }),
        requestBody,
      );
      assert.strictEqual(obs, null, `expected null for key ${key}`);
    }
  }
});

test("extractGiftObservation accepts nested mail letters and rejects unrelated arrays and deep nesting", () => {
  const requestBody = JSON.stringify({
    calls: [{ name: "mailGetAll", args: {}, ident: "mail" }],
  });
  const freebie = {
    id: "new",
    type: "freebie",
    senderId: -306,
    ctime: 1,
    reward: {},
  };
  const nestedObs = extractGiftObservation(
    JSON.stringify({
      results: [
        {
          ident: "mail",
          result: { response: { mail: { letters: [freebie] } } },
        },
      ],
    }),
    requestBody,
  );
  assert.deepStrictEqual(nestedObs.mails, [freebie]);

  for (const response of [{ unrelated: [] }, { unrelated: [{ id: "x" }] }]) {
    const obs = extractGiftObservation(
      JSON.stringify({
        results: [{ ident: "mail", result: { response } }],
      }),
      requestBody,
    );
    assert.strictEqual(obs, null);
  }

  let deep = { mail: [freebie] };
  for (let i = 0; i < 8; i += 1) deep = { wrap: deep };
  const deepObs = extractGiftObservation(
    JSON.stringify({
      results: [{ ident: "mail", result: { response: deep } }],
    }),
    requestBody,
  );
  assert.strictEqual(deepObs, null);
});

test("extractGiftObservation ignores unrelated deep siblings in mail responses", () => {
  const requestBody = JSON.stringify({
    calls: [{ name: "mailGetAll", args: {}, ident: "mail" }],
  });
  let unrelated = { leaf: 1 };
  for (let i = 0; i < 8; i += 1) unrelated = { wrap: unrelated };
  const deepObs = extractGiftObservation(
    JSON.stringify({
      results: [
        {
          ident: "mail",
          result: { response: { letters: [], unrelated } },
        },
      ],
    }),
    requestBody,
  );
  assert.ok(deepObs);
  assert.deepStrictEqual(deepObs.mails, []);
});

test("extractGiftObservation accepts depth 6 and rejects depth 7 nesting", () => {
  const requestBody = JSON.stringify({
    calls: [{ name: "mailGetAll", args: {}, ident: "mail" }],
  });
  const freebie = {
    id: "new",
    type: "freebie",
    senderId: -306,
    ctime: 1,
    reward: {},
  };
  let accepted = { letters: [freebie] };
  for (let i = 0; i < 6; i += 1) accepted = { wrap: accepted };
  const acceptedObs = extractGiftObservation(
    JSON.stringify({
      results: [{ ident: "mail", result: accepted }],
    }),
    requestBody,
  );
  assert.ok(acceptedObs);
  assert.deepStrictEqual(acceptedObs.mails, [freebie]);

  let rejected = { letters: [freebie] };
  for (let i = 0; i < 7; i += 1) rejected = { wrap: rejected };
  const rejectedObs = extractGiftObservation(
    JSON.stringify({
      results: [{ ident: "mail", result: rejected }],
    }),
    requestBody,
  );
  assert.strictEqual(rejectedObs, null);
});

test("extractGiftObservation does not leak mail-key context into nested non-mail keys", () => {
  const requestBody = JSON.stringify({
    calls: [{ name: "mailGetAll", args: {}, ident: "mail" }],
  });
  const freebie = {
    id: "new",
    type: "freebie",
    senderId: -306,
    ctime: 1,
    reward: {},
  };
  const okObs = extractGiftObservation(
    JSON.stringify({
      results: [
        {
          ident: "mail",
          result: { response: { mail: { letters: [freebie] } } },
        },
      ],
    }),
    requestBody,
  );
  assert.deepStrictEqual(okObs.mails, [freebie]);

  for (const response of [
    { mail: { foo: [freebie] } },
    { mail: { foo: [] } },
    { mail: { letters: "bad", foo: [freebie] } },
  ]) {
    const obs = extractGiftObservation(
      JSON.stringify({
        results: [{ ident: "mail", result: { response } }],
      }),
      requestBody,
    );
    assert.strictEqual(obs, null);
  }
});

test("mailKey maps null and missing ctime to an empty string", () => {
  const reward = { starmoney: 10 };
  assert.strictEqual(
    mailKey({ type: "freebie", ctime: null, reward }),
    `ctime::${JSON.stringify(reward)}`,
  );
  assert.strictEqual(
    mailKey({ type: "freebie", reward }),
    `ctime::${JSON.stringify(reward)}`,
  );
  assert.strictEqual(
    mailKey({ type: "freebie", ctime: 123, reward }),
    `ctime:123:${JSON.stringify(reward)}`,
  );
});

test("observeGiftOutcome POSTs to /gifts/observe once and classifies failure", async () => {
  const calls = [];
  const outcome = await observeGiftOutcome({
    baseUrl: "http://127.0.0.1:8765",
    account: "Alice",
    giftId: "G1",
    url: "https://www.hero-wars.com/?gift_id=G1",
    source: "url",
    fetchImpl: async (url, init) => {
      calls.push({ url, init });
      return { ok: false, status: 500 };
    },
  });
  assert.strictEqual(outcome, "retry");
  assert.strictEqual(calls.length, 1);
  assert.strictEqual(calls[0].url, "http://127.0.0.1:8765/gifts/observe");
  assert.deepStrictEqual(JSON.parse(calls[0].init.body), {
    account: "Alice",
    platform: "web",
    gift_id: "G1",
    url: "https://www.hero-wars.com/?gift_id=G1",
    source: "url",
  });
});

test("installGiftBridge observes URL-adopted gift with current allowed href", async () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  const calls = [];
  const fetchImpl = async (url, init) => {
    calls.push({ url, init });
    if (url.includes("/gifts/latest")) {
      return { ok: true, status: 200, json: async () => ({ gifts: [] }) };
    }
    return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
  };
  const href = "https://www.hero-wars.com/?nx_source=group_posting&gift_id=G1";
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl,
    local,
    session,
    document: { visibilityState: "hidden" },
    location: { search: "?gift_id=G1", href },
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  try {
    await new Promise((r) => setTimeout(r, 0));
  } finally {
    controller.stop();
  }
  const observes = calls.filter((c) => c.url.endsWith("/gifts/observe"));
  assert.strictEqual(observes.length, 1);
  assert.deepStrictEqual(JSON.parse(observes[0].init.body), {
    account: "Alice",
    platform: "web",
    gift_id: "G1",
    url: href,
    source: "url",
  });
  assert.strictEqual(readActiveClaim(session).url, href);
});

test("installGiftBridge observes URL-adopted gift with canonical URL on other hosts", async () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  const calls = [];
  const fetchImpl = async (url, init) => {
    calls.push({ url, init });
    if (url.includes("/gifts/latest")) {
      return { ok: true, status: 200, json: async () => ({ gifts: [] }) };
    }
    return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
  };
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl,
    local,
    session,
    document: { visibilityState: "hidden" },
    location: { search: "?gift_id=G2", href: "https://example.com/?gift_id=G2" },
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  try {
    await new Promise((r) => setTimeout(r, 0));
  } finally {
    controller.stop();
  }
  const observes = calls.filter((c) => c.url.endsWith("/gifts/observe"));
  assert.strictEqual(observes.length, 1);
  const body = JSON.parse(observes[0].init.body);
  assert.strictEqual(
    body.url,
    "https://www.hero-wars.com/?nx_source=group_posting&gift_id=G2",
  );
});

test("registration observer observes synthesized gift", async () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  const observed = [];
  const observer = createGiftObserver({
    local,
    session,
    location: null,
    getAccount: () => "Alice",
    now: () => NOW_MS,
    report: () => {},
    observe: (payload) => observed.push(payload),
  });
  const requestBody = JSON.stringify({
    calls: [{ name: "registration", args: { giftId: "G3" }, ident: "reg" }],
  });
  const responseText = JSON.stringify({
    results: [{ ident: "reg", result: { response: { isNewUser: false } } }],
  });
  observer.handleApiResponse(200, responseText, { method: "POST", body: requestBody });
  const active = readActiveClaim(session);
  assert.strictEqual(active.gift_id, "G3");
  assert.strictEqual(
    active.url,
    "https://www.hero-wars.com/?nx_source=group_posting&gift_id=G3",
  );
  assert.strictEqual(active.origin, "registration");
  assert.deepStrictEqual(observed, [
    {
      giftId: "G3",
      platform: "web",
      url: "https://www.hero-wars.com/?nx_source=group_posting&gift_id=G3",
      source: "registration",
      account: "Alice",
    },
  ]);
});

test("installGiftBridge observes registration gift with canonical URL on root hero-wars page", async () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  const calls = [];
  const fetchImpl = async (url, init) => {
    calls.push({ url, init });
    if (url.includes("/gifts/latest")) {
      return { ok: true, status: 200, json: async () => ({ gifts: [] }) };
    }
    return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
  };
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl,
    local,
    session,
    document: { visibilityState: "hidden" },
    location: { search: "", href: "https://www.hero-wars.com/" },
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  const requestBody = JSON.stringify({
    calls: [{ name: "registration", args: { giftId: "G4" }, ident: "reg" }],
  });
  const responseText = JSON.stringify({
    results: [{ ident: "reg", result: { response: { isNewUser: false } } }],
  });
  try {
    controller.handleApiResponse(200, responseText, { method: "POST", body: requestBody });
    await new Promise((r) => setTimeout(r, 0));
  } finally {
    controller.stop();
  }
  const observes = calls.filter((c) => c.url.endsWith("/gifts/observe"));
  assert.strictEqual(observes.length, 1);
  const body = JSON.parse(observes[0].init.body);
  assert.strictEqual(body.gift_id, "G4");
  assert.strictEqual(body.source, "registration");
  assert.strictEqual(
    body.url,
    "https://www.hero-wars.com/?nx_source=group_posting&gift_id=G4",
  );
});

test("installGiftBridge posts /gifts/observe once per gift id within a page", async () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  const calls = [];
  let now = NOW_MS;
  const fetchImpl = async (url, init) => {
    calls.push({ url, init });
    if (url.includes("/gifts/latest")) {
      return { ok: true, status: 200, json: async () => ({ gifts: [] }) };
    }
    return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
  };
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => now,
    fetchImpl,
    local,
    session,
    document: { visibilityState: "hidden" },
    location: null,
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  const requestBody = JSON.stringify({
    calls: [{ name: "registration", args: { giftId: "G5" }, ident: "reg" }],
  });
  const responseText = JSON.stringify({
    results: [{ ident: "reg", result: { response: { isNewUser: false } } }],
  });
  try {
    controller.handleApiResponse(200, responseText, { method: "POST", body: requestBody });
    await new Promise((r) => setTimeout(r, 0));
    now += 31_000;
    controller.checkTimeout();
    controller.handleApiResponse(200, responseText, { method: "POST", body: requestBody });
    await new Promise((r) => setTimeout(r, 0));
  } finally {
    controller.stop();
  }
  const observes = calls.filter((c) => c.url.endsWith("/gifts/observe"));
  assert.strictEqual(observes.length, 1);
  assert.strictEqual(JSON.parse(observes[0].init.body).gift_id, "G5");

  // The dedupe scope is per page load: a fresh controller observes again.
  const freshController = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl,
    local,
    session: memoryStorage(),
    document: { visibilityState: "hidden" },
    location: null,
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  try {
    freshController.handleApiResponse(200, responseText, {
      method: "POST",
      body: requestBody,
    });
    await new Promise((r) => setTimeout(r, 0));
  } finally {
    freshController.stop();
  }
  assert.strictEqual(calls.filter((c) => c.url.endsWith("/gifts/observe")).length, 2);
});

test("stale active claim with different URL gift is superseded", async () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  writeActiveClaim(session, {
    account: "Alice",
    platform: "web",
    gift_id: "OLD",
    url: "https://www.hero-wars.com/?gift_id=OLD",
    started_at: NOW_MS - 5000,
    baseline: [],
    origin: "url",
  });
  const calls = [];
  const href = "https://www.hero-wars.com/?nx_source=group_posting&gift_id=NEW";
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl: async (url, init) => {
      calls.push({ url, init });
      if (url.includes("/gifts/latest")) {
        return { ok: false, status: 204 };
      }
      return { ok: true, status: 200 };
    },
    local,
    session,
    document: { visibilityState: "hidden" },
    location: { search: "?gift_id=NEW", href },
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  try {
    await new Promise((r) => setTimeout(r, 0));
  } finally {
    controller.stop();
  }
  const active = readActiveClaim(session);
  assert.strictEqual(active.gift_id, "NEW");
  assert.strictEqual(active.url, href);
  assert.strictEqual(active.origin, "url");
  const observes = calls.filter((c) => c.url.endsWith("/gifts/observe"));
  assert.strictEqual(observes.length, 1);
  assert.strictEqual(JSON.parse(observes[0].init.body).gift_id, "NEW");
});

test("stale active claim with different registration gift is superseded", () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  writeActiveClaim(session, {
    account: "Alice",
    platform: "web",
    gift_id: "OLD",
    url: "https://www.hero-wars.com/?gift_id=OLD",
    started_at: NOW_MS - 5000,
    baseline: [],
    origin: "registration",
  });
  const observed = [];
  const observer = createGiftObserver({
    local,
    session,
    location: null,
    getAccount: () => "Alice",
    now: () => NOW_MS,
    report: () => {},
    observe: (payload) => observed.push(payload),
  });
  const requestBody = JSON.stringify({
    calls: [{ name: "registration", args: { giftId: "NEW" }, ident: "reg" }],
  });
  const responseText = JSON.stringify({
    results: [{ ident: "reg", result: { response: { isNewUser: false } } }],
  });
  observer.handleApiResponse(200, responseText, { method: "POST", body: requestBody });
  const active = readActiveClaim(session);
  assert.strictEqual(active.gift_id, "NEW");
  assert.strictEqual(
    active.url,
    "https://www.hero-wars.com/?nx_source=group_posting&gift_id=NEW",
  );
  assert.strictEqual(active.origin, "registration");
  assert.strictEqual(observed.length, 1);
  assert.strictEqual(observed[0].giftId, "NEW");
});

test("failed pull respects configured pull interval", async () => {
  const local = memoryStorage({
    ...boundPlayer("Alice"),
    [GIFT_PULL_MINUTES_KEY]: "60",
  });
  const session = memoryStorage();
  let now = NOW_MS;
  let calls = 0;
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => now,
    fetchImpl: async () => {
      calls += 1;
      throw new Error("network down");
    },
    local,
    session,
    document: { visibilityState: "visible" },
    location: null,
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  try {
    await new Promise((r) => setTimeout(r, 0));
    assert.strictEqual(calls, 1);
    now += 60_000;
    await controller.pull();
    assert.strictEqual(calls, 1);
    now += 59 * 60_000;
    await controller.pull();
    assert.strictEqual(calls, 2);
  } finally {
    controller.stop();
  }
});

function makeFakeDocument() {
  class FakeElement {
    constructor(tag) {
      this.tagName = tag;
      this.id = "";
      this.children = [];
      this.parent = null;
      this.style = {};
      this.title = "";
      this._text = "";
      this.listeners = {};
    }
    set textContent(value) {
      this._text = String(value);
      this.children = [];
    }
    get textContent() {
      return this._text + this.children.map((c) => c.textContent).join("");
    }
    appendChild(child) {
      child.parent = this;
      this.children.push(child);
      return child;
    }
    addEventListener(type, fn) {
      (this.listeners[type] ??= []).push(fn);
    }
    click() {
      for (const fn of this.listeners.click ?? []) fn();
    }
    remove() {
      if (this.parent) {
        this.parent.children = this.parent.children.filter((c) => c !== this);
        this.parent = null;
      }
    }
  }
  const body = new FakeElement("body");
  const doc = {
    body,
    createElement(tag) {
      return new FakeElement(tag);
    },
    getElementById(id) {
      const queue = [...body.children];
      while (queue.length) {
        const node = queue.shift();
        if (node.id === id) return node;
        queue.push(...node.children);
      }
      return null;
    },
    findAll(tag) {
      const found = [];
      const queue = [...body.children];
      while (queue.length) {
        const node = queue.shift();
        if (node.tagName === tag) found.push(node);
        queue.push(...node.children);
      }
      return found;
    },
  };
  return { doc, body };
}

async function withFakeDocument(fn) {
  const previous = globalThis.document;
  const { doc, body } = makeFakeDocument();
  globalThis.document = doc;
  try {
    return await fn(doc, body);
  } finally {
    globalThis.document = previous;
  }
}

test("default panel renders gift id, remaining, expiry and reward", async () => {
  await withFakeDocument(async (doc) => {
    const local = memoryStorage({ ...boundPlayer("Alice") });
    const session = memoryStorage();
    let navigated = null;
    const controller = installGiftBridge({
      authServerUrl: "http://127.0.0.1:8765",
      now: () => NOW_MS,
      fetchImpl: async () => ({
        ok: true,
        status: 200,
        json: async () => ({ gifts: [validGift()] }),
      }),
      local,
      session,
      document: doc,
      location: null,
      navigate: (u) => (navigated = u),
      log: () => {},
    });
    try {
      await new Promise((r) => setTimeout(r, 0));
      const panel = doc.getElementById("hw-genie-gift-panel");
      assert.ok(panel);
      const text = panel.textContent;
      assert.ok(text.includes("G1"));
      assert.ok(text.includes("4d 15h left"));
      assert.ok(text.includes("Emeralds x2027"));
      assert.ok(!text.includes("2027-01-05 02:00 UTC"));
      const fullInfo = doc
        .findAll("div")
        .find((d) => typeof d.title === "string" && d.title.includes("2027-01-05 02:00 UTC"));
      assert.ok(fullInfo);
      assert.ok(fullInfo.title.includes(formatExpiry("2027-01-05T02:00:00Z")));
      assert.ok(fullInfo.title.includes("Emeralds x2027"));
      const openButton = doc.findAll("button").find((b) => b.textContent === "開く");
      assert.ok(openButton);
      assert.strictEqual(openButton.title, "このタブで開く");
      openButton.click();
      assert.strictEqual(navigated, validGift().url);
      assert.strictEqual(readActiveClaim(session)?.gift_id, "G1");
    } finally {
      controller.stop();
    }
  });
});

test("openGift refreshes only when beginGiftClaim succeeds", async () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  let openFn = null;
  let renders = 0;
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl: async () => ({
      ok: true,
      status: 200,
      json: async () => ({ gifts: [validGift()] }),
    }),
    local,
    session,
    document: { visibilityState: "visible" },
    location: null,
    navigate: () => {},
    renderPanel: (_gifts, open) => {
      renders += 1;
      openFn = open;
    },
    log: () => {},
  });
  try {
    await new Promise((r) => setTimeout(r, 0));
    assert.strictEqual(renders, 1);
    assert.ok(openFn);
    writeActiveClaim(session, {
      account: "Alice",
      userId: "12345",
      platform: "web",
      gift_id: "OTHER",
      url: "https://www.hero-wars.com/?nx_source=group_posting&gift_id=OTHER",
      started_at: NOW_MS - 1000,
      baseline: [],
    });
    openFn(validGift());
    assert.strictEqual(renders, 1);
    assert.strictEqual(readActiveClaim(session)?.gift_id, "OTHER");

    clearActiveClaim(session);
    openFn(validGift());
    assert.strictEqual(renders, 2);
    assert.strictEqual(readActiveClaim(session)?.gift_id, "G1");
  } finally {
    controller.stop();
  }
});

test("openGift refreshes when a navigate failure clears a stale active claim", async () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  writeActiveClaim(session, {
    account: "Bob",
    userId: "111",
    platform: "web",
    gift_id: "OTHER",
    url: "https://www.hero-wars.com/?nx_source=group_posting&gift_id=OTHER",
    started_at: NOW_MS - 1000,
    baseline: [],
  });
  let openFn = null;
  let renders = 0;
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl: async () => ({
      ok: true,
      status: 200,
      json: async () => ({ gifts: [validGift()] }),
    }),
    local,
    session,
    document: { visibilityState: "visible" },
    location: null,
    navigate: () => {
      throw new Error("navigation blocked");
    },
    renderPanel: (_gifts, open) => {
      renders += 1;
      openFn = open;
    },
    log: () => {},
  });
  try {
    await new Promise((r) => setTimeout(r, 0));
    assert.strictEqual(renders, 1);
    openFn(validGift());
    assert.strictEqual(renders, 2);
    assert.strictEqual(readActiveClaim(session), null);
  } finally {
    controller.stop();
  }
});

test("periodic timer pulls when visible and clears on stop", async () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  const realSetInterval = globalThis.setInterval;
  const realClearInterval = globalThis.clearInterval;
  let tick = null;
  let cleared = false;
  globalThis.setInterval = (fn, delay) => {
    if (delay === 60000) {
      tick = fn;
      return { unref() {} };
    }
    return realSetInterval(fn, delay);
  };
  globalThis.clearInterval = (id) => {
    if (id && typeof id === "object") {
      cleared = true;
      return;
    }
    realClearInterval(id);
  };
  let pulls = 0;
  let now = NOW_MS;
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => now,
    fetchImpl: async () => {
      pulls += 1;
      return {
        ok: true,
        status: 200,
        text: async () => JSON.stringify({ gifts: [] }),
      };
    },
    local,
    session,
    document: { visibilityState: "visible" },
    location: null,
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  try {
    await new Promise((r) => setTimeout(r, 0));
    pulls = 0;
    assert.ok(tick);
    now += 60 * 60_000;
    tick();
    await new Promise((r) => setTimeout(r, 0));
    assert.ok(pulls >= 1);
  } finally {
    controller.stop();
    assert.strictEqual(cleared, true);
    globalThis.setInterval = realSetInterval;
    globalThis.clearInterval = realClearInterval;
  }
});

test("adoptCurrentUrlGift discards active claim from another user id", async () => {
  const local = memoryStorage(boundPlayer("Bob", "222"));
  const session = memoryStorage();
  writeActiveClaim(session, {
    account: "Alice",
    userId: "111",
    platform: "web",
    gift_id: "G1",
    url: validGift().url,
    started_at: NOW_MS - 1000,
    baseline: [],
  });
  const calls = [];
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl: async (url) => {
      calls.push(url);
      if (url.includes("/gifts/latest")) {
        return { ok: true, status: 200, text: async () => JSON.stringify({ gifts: [] }) };
      }
      return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
    },
    local,
    session,
    document: { visibilityState: "hidden" },
    location: { href: "https://www.hero-wars.com/?gift_id=G1", search: "?gift_id=G1" },
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  try {
    await new Promise((r) => setTimeout(r, 0));
    const active = readActiveClaim(session);
    assert.ok(active);
    assert.strictEqual(active.account, "Bob");
    assert.strictEqual(active.userId, "222");
  } finally {
    controller.stop();
  }
});

test("default panel dismissal sets session key and removes panel", async () => {
  await withFakeDocument(async (doc) => {
    const local = memoryStorage({ ...boundPlayer("Alice") });
    const session = memoryStorage();
    const controller = installGiftBridge({
      authServerUrl: "http://127.0.0.1:8765",
      now: () => NOW_MS,
      fetchImpl: async () => ({
        ok: true,
        status: 200,
        json: async () => ({ gifts: [validGift()] }),
      }),
      local,
      session,
      document: doc,
      location: null,
      navigate: () => {},
      log: () => {},
    });
    try {
      await new Promise((r) => setTimeout(r, 0));
      assert.ok(doc.getElementById("hw-genie-gift-panel"));
      const close = doc.findAll("button").find((b) => b.textContent === "×");
      assert.ok(close);
      close.click();
      assert.strictEqual(session.data[GIFT_PANEL_DISMISSED_KEY], "1");
      assert.strictEqual(doc.getElementById("hw-genie-gift-panel"), null);
    } finally {
      controller.stop();
    }
  });
});

test("filterPanelGifts excludes the current URL gift and active claim gift", () => {
  const gifts = [
    validGift(),
    validGift({
      gift_id: "G2",
      url: "https://www.hero-wars.com/?nx_source=group_posting&gift_id=G2",
    }),
  ];
  assert.deepStrictEqual(
    filterPanelGifts(gifts, { urlGiftId: "G1" }).map((g) => g.gift_id),
    ["G2"],
  );
  assert.deepStrictEqual(
    filterPanelGifts(gifts, { activeGiftId: "G2" }).map((g) => g.gift_id),
    ["G1"],
  );
  assert.deepStrictEqual(
    filterPanelGifts(gifts, { urlGiftId: "G1", activeGiftId: "G2" }),
    [],
  );
  assert.deepStrictEqual(filterPanelGifts(gifts, {}).map((g) => g.gift_id), [
    "G1",
    "G2",
  ]);
});

test("filterPanelGifts matches platform and gift_id together", () => {
  const webGift = validGift();
  const fbGift = validGift({
    platform: "facebook",
    url: "https://www.facebook.com/?nx_source=group_posting&gift_id=G1",
  });
  const noPlatformGift = { ...validGift(), platform: undefined };

  const excludedByUrl = filterPanelGifts([webGift, fbGift], {
    urlGiftId: "G1",
    urlPlatform: "facebook",
  });
  assert.deepStrictEqual(excludedByUrl, [webGift]);

  const excludedByActive = filterPanelGifts([webGift, fbGift], {
    activeGiftId: "G1",
    activePlatform: "facebook",
  });
  assert.deepStrictEqual(excludedByActive, [webGift]);

  assert.deepStrictEqual(
    filterPanelGifts([webGift, fbGift], { urlGiftId: "G1" }).map(
      (g) => g.platform,
    ),
    ["facebook"],
  );
  assert.deepStrictEqual(
    filterPanelGifts([noPlatformGift, fbGift], {
      urlGiftId: "G1",
      urlPlatform: "WEB",
    }).map((g) => g.platform),
    ["facebook"],
  );
});

test("installGiftBridge panel exclusion compares platform and gift_id", async () => {
  const local = memoryStorage({
    ...boundPlayer("Alice"),
    [GIFT_PULL_MINUTES_KEY]: "60",
  });
  const session = memoryStorage();
  writeActiveClaim(session, {
    account: "Alice",
    userId: "12345",
    platform: "facebook",
    gift_id: "G1",
    url: "https://www.facebook.com/?nx_source=group_posting&gift_id=G1",
    started_at: NOW_MS - 5000,
    baseline: [],
  });
  const rendered = [];
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl: async (url) => {
      if (url.includes("/gifts/latest")) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            gifts: [
              validGift(),
              validGift({
                platform: "facebook",
                url: "https://www.facebook.com/?nx_source=group_posting&gift_id=G1",
              }),
            ],
          }),
        };
      }
      return { ok: true, status: 200 };
    },
    local,
    session,
    document: { visibilityState: "visible" },
    location: null,
    navigate: () => {},
    renderPanel: (gifts) =>
      rendered.push(gifts.map((g) => `${g.platform}:${g.gift_id}`)),
    log: () => {},
  });
  try {
    await new Promise((r) => setTimeout(r, 0));
    assert.deepStrictEqual(rendered[rendered.length - 1], ["web:G1"]);
  } finally {
    controller.stop();
  }
});

test("default panel is hidden when the current URL gift is already open in this tab", async () => {
  await withFakeDocument(async (doc) => {
    const local = memoryStorage({ ...boundPlayer("Alice") });
    const session = memoryStorage();
    const controller = installGiftBridge({
      authServerUrl: "http://127.0.0.1:8765",
      now: () => NOW_MS,
      fetchImpl: async () => ({
        ok: true,
        status: 200,
        json: async () => ({ gifts: [validGift()] }),
      }),
      local,
      session,
      document: doc,
      location: {
        href: "https://www.hero-wars.com/?nx_source=group_posting&gift_id=G1",
        search: "?nx_source=group_posting&gift_id=G1",
      },
      navigate: () => {},
      log: () => {},
    });
    try {
      await new Promise((r) => setTimeout(r, 0));
      assert.strictEqual(doc.getElementById("hw-genie-gift-panel"), null);
      assert.strictEqual(readActiveClaim(session)?.gift_id, "G1");
    } finally {
      controller.stop();
    }
  });
});

test("default panel keeps other gifts while excluding the URL gift", async () => {
  await withFakeDocument(async (doc) => {
    const local = memoryStorage({ ...boundPlayer("Alice") });
    const session = memoryStorage();
    const other = validGift({
      gift_id: "G2",
      url: "https://www.hero-wars.com/?nx_source=group_posting&gift_id=G2",
    });
    const controller = installGiftBridge({
      authServerUrl: "http://127.0.0.1:8765",
      now: () => NOW_MS,
      fetchImpl: async () => ({
        ok: true,
        status: 200,
        json: async () => ({ gifts: [validGift(), other] }),
      }),
      local,
      session,
      document: doc,
      location: {
        href: "https://www.hero-wars.com/?nx_source=group_posting&gift_id=G1",
        search: "?nx_source=group_posting&gift_id=G1",
      },
      navigate: () => {},
      log: () => {},
    });
    try {
      await new Promise((r) => setTimeout(r, 0));
      const panel = doc.getElementById("hw-genie-gift-panel");
      assert.ok(panel);
      assert.ok(panel.textContent.includes("G2"));
      assert.ok(!panel.textContent.includes("G1"));
    } finally {
      controller.stop();
    }
  });
});

test("default panel excludes the active claim gift", async () => {
  await withFakeDocument(async (doc) => {
    const local = memoryStorage({ ...boundPlayer("Alice") });
    const session = memoryStorage();
    const other = validGift({
      gift_id: "G2",
      url: "https://www.hero-wars.com/?nx_source=group_posting&gift_id=G2",
    });
    writeActiveClaim(session, {
      account: "Alice",
      userId: "12345",
      platform: "web",
      gift_id: "G2",
      url: other.url,
      started_at: NOW_MS - 1000,
      baseline: [],
    });
    const controller = installGiftBridge({
      authServerUrl: "http://127.0.0.1:8765",
      now: () => NOW_MS,
      fetchImpl: async () => ({
        ok: true,
        status: 200,
        json: async () => ({
          gifts: [
            validGift(),
            other,
            validGift({
              gift_id: "G3",
              url: "https://www.hero-wars.com/?nx_source=group_posting&gift_id=G3",
            }),
          ],
        }),
      }),
      local,
      session,
      document: doc,
      location: null,
      navigate: () => {},
      log: () => {},
    });
    try {
      await new Promise((r) => setTimeout(r, 0));
      const panel = doc.getElementById("hw-genie-gift-panel");
      assert.ok(panel);
      assert.ok(panel.textContent.includes("G1"));
      assert.ok(panel.textContent.includes("G3"));
      assert.ok(!panel.textContent.includes("G2"));
    } finally {
      controller.stop();
    }
  });
});

test("dismissed panel stays hidden across later pulls", async () => {
  await withFakeDocument(async (doc) => {
    const local = memoryStorage({
      ...boundPlayer("Alice"),
      [GIFT_PULL_MINUTES_KEY]: "60",
    });
    const session = memoryStorage();
    let now = NOW_MS;
    const controller = installGiftBridge({
      authServerUrl: "http://127.0.0.1:8765",
      now: () => now,
      fetchImpl: async () => ({
        ok: true,
        status: 200,
        json: async () => ({ gifts: [validGift()] }),
      }),
      local,
      session,
      document: doc,
      location: null,
      navigate: () => {},
      log: () => {},
    });
    try {
      await new Promise((r) => setTimeout(r, 0));
      const close = doc.findAll("button").find((b) => b.textContent === "×");
      assert.ok(close);
      close.click();
      assert.strictEqual(doc.getElementById("hw-genie-gift-panel"), null);
      now += 60 * 60_000;
      await controller.pull();
      assert.strictEqual(doc.getElementById("hw-genie-gift-panel"), null);
    } finally {
      controller.stop();
    }
  });
});

test("dismissed panel stays hidden for the page when session storage writes fail", async () => {
  await withFakeDocument(async (doc) => {
    const local = memoryStorage({ ...boundPlayer("Alice") });
    const session = {
      getItem() {
        return null;
      },
      setItem() {
        throw new Error("quota exceeded");
      },
      removeItem() {},
    };
    let now = NOW_MS;
    const controller = installGiftBridge({
      authServerUrl: "http://127.0.0.1:8765",
      now: () => now,
      fetchImpl: async () => ({
        ok: true,
        status: 200,
        json: async () => ({ gifts: [validGift()] }),
      }),
      local,
      session,
      document: doc,
      location: null,
      navigate: () => {},
      log: () => {},
    });
    try {
      await new Promise((r) => setTimeout(r, 0));
      const close = doc.findAll("button").find((b) => b.textContent === "×");
      assert.ok(close);
      close.click();
      assert.strictEqual(doc.getElementById("hw-genie-gift-panel"), null);
      now += 60 * 60_000;
      await controller.pull();
      assert.strictEqual(doc.getElementById("hw-genie-gift-panel"), null);
    } finally {
      controller.stop();
    }
  });
});

test("successful empty pull removes stale panel and passes empty list to renderer", async () => {
  await withFakeDocument(async (doc) => {
    const local = memoryStorage({
      ...boundPlayer("Alice"),
      [GIFT_PULL_MINUTES_KEY]: "30",
    });
    const session = memoryStorage();
    let now = NOW_MS;
    let panel = [validGift()];
    const controller = installGiftBridge({
      authServerUrl: "http://127.0.0.1:8765",
      now: () => now,
      fetchImpl: async () => ({
        ok: true,
        status: 200,
        json: async () => ({ gifts: panel }),
      }),
      local,
      session,
      document: doc,
      location: null,
      navigate: () => {},
      log: () => {},
    });
    try {
      await new Promise((r) => setTimeout(r, 0));
      assert.ok(doc.getElementById("hw-genie-gift-panel"));
      panel = [];
      now += 30 * 60_000;
      await controller.pull();
      assert.strictEqual(doc.getElementById("hw-genie-gift-panel"), null);
    } finally {
      controller.stop();
    }
  });

  const local = memoryStorage({
    ...boundPlayer("Alice"),
    [GIFT_PULL_MINUTES_KEY]: "30",
  });
  const session = memoryStorage();
  let now = NOW_MS;
  let gifts = [validGift()];
  const rendered = [];
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => now,
    fetchImpl: async () => ({
      ok: true,
      status: 200,
      json: async () => ({ gifts }),
    }),
    local,
    session,
    document: { visibilityState: "visible" },
    location: null,
    navigate: () => {},
    renderPanel: (items) => rendered.push(items.map((g) => g.gift_id)),
    log: () => {},
  });
  try {
    await new Promise((r) => setTimeout(r, 0));
    gifts = [];
    now += 30 * 60_000;
    await controller.pull();
    assert.deepStrictEqual(rendered, [["G1"], []]);
  } finally {
    controller.stop();
  }
});


test("allowed gift URL requires https and an allowed host with platform match", () => {
  assert.strictEqual(
    isAllowedGiftUrl("https://www.hero-wars.com/?gift_id=G1", "web"),
    true,
  );
  assert.strictEqual(
    isAllowedGiftUrl("https://www.facebook.com/?gift_id=FB1", "facebook"),
    true,
  );
  assert.strictEqual(isAllowedGiftUrl("javascript:alert(1)?gift_id=G1"), false);
  assert.strictEqual(isAllowedGiftUrl("http://www.hero-wars.com/?gift_id=G1"), false);
  assert.strictEqual(isAllowedGiftUrl("https://evil.example.com/?gift_id=G1"), false);
  assert.strictEqual(
    isAllowedGiftUrl("https://www.facebook.com/?gift_id=FB1", "web"),
    false,
  );
  assert.strictEqual(
    isAllowedGiftUrl("https://www.hero-wars.com/?gift_id=G1", "facebook"),
    false,
  );
  assert.strictEqual(
    isAllowedGiftUrl("https://user:pass@www.hero-wars.com/?gift_id=G1"),
    false,
  );
  assert.strictEqual(
    isAllowedGiftUrl("https://www.hero-wars.com:8443/?gift_id=G1"),
    false,
  );
  for (const malformed of [
    "https:www.hero-wars.com/?gift_id=G1",
    "https:/www.hero-wars.com/?gift_id=G1",
    "https:///www.hero-wars.com/?gift_id=G1",
    "https://",
    "https://www.hero-wars.com/?gift_id=G1&x=\x9b",
    "https://www.hero-wars.com\\@evil.com/?gift_id=G1",
    "https://www.hero-wars.com/?gift_id=G1\u200b",
  ]) {
    assert.strictEqual(isAllowedGiftUrl(malformed, "web"), false, malformed);
  }
});

test("sourceForOrigin maps origin variants to report sources", () => {
  assert.strictEqual(sourceForOrigin("registration"), "registration");
  assert.strictEqual(sourceForOrigin("url"), "url");
  assert.strictEqual(sourceForOrigin("result"), "result");
  assert.strictEqual(sourceForOrigin(undefined), "result");
  assert.strictEqual(sourceForOrigin("auto"), "result");
  assert.strictEqual(sourceForOrigin("manual"), "result");
});

test("safe storage helpers and installGiftBridge tolerate throwing storage getters", async () => {
  const localDesc = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
  const sessionDesc = Object.getOwnPropertyDescriptor(globalThis, "sessionStorage");
  const throwing = {
    configurable: true,
    get() {
      throw new Error("storage denied");
    },
  };
  Object.defineProperty(globalThis, "localStorage", throwing);
  Object.defineProperty(globalThis, "sessionStorage", throwing);
  try {
    assert.strictEqual(safeLocalStorage(), null);
    assert.strictEqual(safeSessionStorage(), null);
    const controller = installGiftBridge({
      authServerUrl: "http://127.0.0.1:8765",
      now: () => NOW_MS,
      fetchImpl: async () => ({ ok: true, status: 200, json: async () => ({ gifts: [] }) }),
      document: { visibilityState: "hidden" },
      location: null,
      navigate: () => {},
      renderPanel: () => {},
      log: () => {},
    });
    controller.stop();
  } finally {
    if (localDesc) Object.defineProperty(globalThis, "localStorage", localDesc);
    else delete globalThis.localStorage;
    if (sessionDesc) Object.defineProperty(globalThis, "sessionStorage", sessionDesc);
    else delete globalThis.sessionStorage;
  }
});

test("active claim is ignored after the live user id changes", () => {
  const claim = {
    account: "Alice",
    userId: "111",
    platform: "web",
    gift_id: "G1",
    url: validGift().url,
    started_at: NOW_MS,
    baseline: [],
  };
  assert.strictEqual(
    activeClaimMatchesCurrentUser(claim, memoryStorage(boundPlayer("Alice", "111"))),
    true,
  );
  assert.strictEqual(
    activeClaimMatchesCurrentUser(claim, memoryStorage(boundPlayer("Bob", "222"))),
    false,
  );
  assert.strictEqual(
    activeClaimMatchesCurrentUser({ ...claim, userId: undefined }, memoryStorage(boundPlayer("Bob", "222"))),
    true,
  );
  const session = memoryStorage();
  writeActiveClaim(session, claim);
  const reports = [];
  const observer = createGiftObserver({
    local: memoryStorage(boundPlayer("Bob", "222")),
    session,
    getAccount: () => "Bob",
    now: () => NOW_MS,
    report: (p) => reports.push(p),
  });
  observer.checkTimeout(NOW_MS + 60_000);
  assert.deepStrictEqual(reports, []);
  assert.strictEqual(readActiveClaim(session), null);
});

test("shared reload budget is fail-closed when local storage is unavailable", () => {
  const logs = [];
  const session = memoryStorage();
  assert.strictEqual(
    consumeSharedReloadBudget({
      local: null,
      session,
      now: () => NOW_MS,
      log: (message) => logs.push(message),
    }),
    false,
  );
  assert.ok(logs.some((message) => message.includes("localStorage unavailable")));
});

test("presentation rejects invalid URLs and platform mismatches", () => {
  const gifts = [
    validGift(),
    validGift({ gift_id: "JS", url: "javascript:alert(1)?gift_id=JS" }),
    validGift({ gift_id: "HTTP", url: "http://www.hero-wars.com/?gift_id=HTTP" }),
    validGift({ gift_id: "EVIL", url: "https://evil.example.com/?gift_id=EVIL" }),
    validGift({
      gift_id: "MISMATCH",
      platform: "web",
      url: "https://www.facebook.com/?gift_id=MISMATCH",
    }),
    validGift({
      gift_id: "FB1",
      platform: "facebook",
      url: "https://www.facebook.com/?gift_id=FB1",
    }),
  ];
  assert.deepStrictEqual(
    filterPresentableGifts(gifts, NOW_MS).map((g) => g.gift_id),
    ["G1", "FB1"],
  );
});

test("observeUrlForGift never reuses javascript or non-allowed hrefs", () => {
  assert.strictEqual(
    observeUrlForGift(
      { search: "?gift_id=G1", href: "javascript:alert(1)?gift_id=G1" },
      "G1",
    ),
    "https://www.hero-wars.com/?nx_source=group_posting&gift_id=G1",
  );
  assert.strictEqual(
    observeUrlForGift(
      { search: "?gift_id=G1", href: "http://www.hero-wars.com/?gift_id=G1" },
      "G1",
    ),
    "https://www.hero-wars.com/?nx_source=group_posting&gift_id=G1",
  );
});

test("beginGiftClaim refuses invalid or platform-mismatched URLs before navigation", () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  const navigated = [];
  const deps = {
    local,
    session,
    now: () => NOW_MS,
    navigate: (url) => navigated.push(url),
  };
  assert.strictEqual(
    beginGiftClaim(
      validGift({ url: "javascript:alert(1)?gift_id=G1" }),
      deps,
      "Alice",
      "manual",
    ),
    false,
  );
  assert.strictEqual(
    beginGiftClaim(
      validGift({
        platform: "web",
        url: "https://www.facebook.com/?gift_id=G1",
      }),
      deps,
      "Alice",
      "manual",
    ),
    false,
  );
  assert.deepStrictEqual(navigated, []);
  assert.strictEqual(readActiveClaim(session), null);
});

test("installGiftBridge reports facebook platform and claim account after account switch", async () => {
  const local = memoryStorage({ ...boundPlayer("Bob") });
  const session = memoryStorage();
  writeMailBaseline(local, "Alice", ["id:old"]);
  writeActiveClaim(session, {
    account: "Alice",
    platform: "facebook",
    gift_id: "FB1",
    url: "https://www.facebook.com/?gift_id=FB1",
    started_at: NOW_MS - 5000,
    baseline: ["id:old"],
  });
  const calls = [];
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl: async (url, init) => {
      calls.push({ url, init });
      return { ok: true, status: 200, json: async () => ({ gifts: [] }) };
    },
    local,
    session,
    document: { visibilityState: "hidden" },
    location: null,
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  const requestBody = JSON.stringify({
    calls: [{ name: "mailGetAll", args: {}, ident: "mail" }],
  });
  const responseText = JSON.stringify({
    results: [
      {
        ident: "mail",
        result: {
          response: {
            mail: [
              { id: "old", type: "freebie", senderId: -306, ctime: 1, reward: {} },
            ],
          },
        },
      },
    ],
  });
  try {
    controller.handleApiResponse(200, responseText, { method: "POST", body: requestBody });
    await new Promise((r) => setTimeout(r, 0));
  } finally {
    controller.stop();
  }
  const results = calls.filter((c) => c.url.endsWith("/gifts/result"));
  assert.strictEqual(results.length, 1);
  assert.deepStrictEqual(JSON.parse(results[0].init.body), {
    account: "Alice",
    platform: "facebook",
    gift_id: "FB1",
    status: "already",
  });
});


test("installGiftBridge schedules claim timeout after XHR observation creates active claim", async () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  const calls = [];
  let now = NOW_MS;
  const realSetTimeout = globalThis.setTimeout;
  const realClearTimeout = globalThis.clearTimeout;
  const scheduled = [];
  globalThis.setTimeout = (fn, delay, ...args) => {
    if (delay === 1000) {
      scheduled.push(fn);
      return { fakeClaimTimer: true };
    }
    return realSetTimeout(fn, delay, ...args);
  };
  globalThis.clearTimeout = (id) => {
    if (id && id.fakeClaimTimer) return;
    realClearTimeout(id);
  };
  const fetchImpl = async (url, init) => {
    calls.push({ url, init });
    return { ok: true, status: 200, json: async () => ({ gifts: [] }) };
  };
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => now,
    fetchImpl,
    local,
    session,
    document: { visibilityState: "hidden" },
    location: null,
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  try {
    assert.strictEqual(scheduled.length, 0);
    const requestBody = JSON.stringify({
      calls: [{ name: "registration", args: { giftId: "G1" }, ident: "reg" }],
    });
    const responseText = JSON.stringify({
      results: [{ ident: "reg", result: { response: { isNewUser: false } } }],
    });
    controller.handleApiResponse(200, responseText, { method: "POST", body: requestBody });
    assert.strictEqual(readActiveClaim(session).gift_id, "G1");
    assert.strictEqual(scheduled.length, 1);
    now += 31_000;
    scheduled.shift()();
    await new Promise((resolve) => realSetTimeout(resolve, 0));
    assert.strictEqual(readActiveClaim(session), null);
    const results = calls.filter((c) => c.url.endsWith("/gifts/result"));
    assert.strictEqual(results.length, 1);
    const body = JSON.parse(results[0].init.body);
    assert.strictEqual(body.gift_id, "G1");
    assert.strictEqual(body.status, "error");
    assert.ok(body.error.includes("timed out"));
  } finally {
    controller.stop();
    globalThis.setTimeout = realSetTimeout;
    globalThis.clearTimeout = realClearTimeout;
  }
});


test("presentation rejects unparseable or missing expires_at and boundary values", () => {
  const gifts = [
    validGift({ gift_id: "BAD_DATE", expires_at: "not-a-date" }),
    validGift({ gift_id: "EMPTY_DATE", expires_at: "" }),
    validGift({ gift_id: "MISSING_DATE", expires_at: undefined }),
    validGift({ gift_id: "BOUNDARY", expires_at: new Date(NOW_MS).toISOString() }),
    validGift({ gift_id: "ZERO_REM", remaining_seconds: 0 }),
    validGift({ gift_id: "NAN_REM", remaining_seconds: Number.NaN }),
    validGift({ gift_id: "STR_REM", remaining_seconds: "10" }),
    validGift({
      gift_id: "OK",
      url: "https://www.hero-wars.com/?gift_id=OK",
      expires_at: new Date(NOW_MS + 1000).toISOString(),
      remaining_seconds: 1,
    }),
  ];
  assert.deepStrictEqual(
    filterPresentableGifts(gifts, NOW_MS).map((g) => g.gift_id),
    ["OK"],
  );
});

test("facebook payload URL is recognized and observed as canonical web URL", async () => {
  const giftId = "FBPAYLOAD";
  const payload = encodeURIComponent(
    JSON.stringify({ nx_source: "group_posting", gift_id: giftId }),
  );
  const fbUrl = `https://www.facebook.com/gaming/play/1701433570146040/?context_type=SOLO&source=fb_gg_url&payload=${payload}`;
  assert.strictEqual(
    giftIdFromLocation({
      search: `?context_type=SOLO&payload=${payload}`,
      href: fbUrl,
    }),
    giftId,
  );
  assert.strictEqual(
    observeUrlForGift({ search: "", href: fbUrl }, giftId),
    `https://www.hero-wars.com/?nx_source=group_posting&gift_id=${giftId}`,
  );

  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  const calls = [];
  const fetchImpl = async (url, init) => {
    calls.push({ url, init });
    if (url.includes("/gifts/latest")) {
      return { ok: true, status: 200, json: async () => ({ gifts: [] }) };
    }
    return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
  };
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl,
    local,
    session,
    document: { visibilityState: "hidden" },
    location: { search: `?context_type=SOLO&payload=${payload}`, href: fbUrl },
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  try {
    await new Promise((r) => setTimeout(r, 0));
  } finally {
    controller.stop();
  }
  const observes = calls.filter((c) => c.url.endsWith("/gifts/observe"));
  assert.strictEqual(observes.length, 1);
  const body = JSON.parse(observes[0].init.body);
  assert.strictEqual(body.platform, "web");
  assert.strictEqual(body.gift_id, giftId);
  assert.strictEqual(
    body.url,
    `https://www.hero-wars.com/?nx_source=group_posting&gift_id=${giftId}`,
  );
  assert.strictEqual(readActiveClaim(session).platform, "web");
});

test("URL-adopted gift is not re-adopted after claim resolution on next pull", async () => {
  const local = memoryStorage({
    ...boundPlayer("Alice"),
    [GIFT_PULL_MINUTES_KEY]: "60",
  });
  const session = memoryStorage();
  const calls = [];
  let now = NOW_MS;
  const fetchImpl = async (url, init) => {
    calls.push({ url, init });
    if (url.includes("/gifts/latest")) {
      return { ok: true, status: 200, json: async () => ({ gifts: [] }) };
    }
    return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
  };
  const href = "https://www.hero-wars.com/?nx_source=group_posting&gift_id=G1";
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => now,
    fetchImpl,
    local,
    session,
    document: { visibilityState: "visible" },
    location: { search: "?gift_id=G1", href },
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  try {
    await new Promise((r) => setTimeout(r, 0));
    assert.strictEqual(readActiveClaim(session).gift_id, "G1");
    const requestBody = JSON.stringify({
      calls: [{ name: "mailGetAll", args: {}, ident: "mail" }],
    });
    const responseText = JSON.stringify({
      results: [
        {
          ident: "mail",
          result: {
            response: {
              mail: [
                {
                  id: "new",
                  type: "freebie",
                  senderId: -306,
                  ctime: now / 1000,
                  reward: {},
                },
              ],
            },
          },
        },
      ],
    });
    controller.handleApiResponse(200, responseText, {
      method: "POST",
      body: requestBody,
    });
    await new Promise((r) => setTimeout(r, 0));
    assert.strictEqual(readActiveClaim(session), null);
    now += 60 * 60_000;
    await controller.pull();
    await new Promise((r) => setTimeout(r, 0));
    assert.strictEqual(readActiveClaim(session), null);
    assert.strictEqual(calls.filter((c) => c.url.endsWith("/gifts/observe")).length, 1);
  } finally {
    controller.stop();
  }
});

test("reportGiftResultOutcome classifies retryable and permanent failures", async () => {
  const base = {
    baseUrl: "http://127.0.0.1:8765",
    account: "Alice",
    giftId: "G1",
    status: "claimed",
  };
  const withResponse = (response) =>
    reportGiftResultOutcome({
      ...base,
      fetchImpl: async () => response,
    });
  assert.strictEqual(await withResponse({ ok: true, status: 200 }), "ok");
  assert.strictEqual(await withResponse({ ok: false, status: 500 }), "retry");
  assert.strictEqual(await withResponse({ ok: false, status: 408 }), "retry");
  assert.strictEqual(await withResponse({ ok: false, status: 429 }), "retry");
  assert.strictEqual(await withResponse({ ok: false, status: 400 }), "drop");
  assert.strictEqual(await withResponse({ ok: false, status: 404 }), "drop");
  assert.strictEqual(
    await reportGiftResultOutcome({
      ...base,
      fetchImpl: async () => {
        throw new Error("network down");
      },
    }),
    "retry",
  );
});

test("installGiftBridge retains failed result report and flushes it on next pull", async () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  writeMailBaseline(local, "Alice", ["id:old"]);
  writeActiveClaim(session, {
    account: "Alice",
    platform: "web",
    gift_id: "G1",
    url: "https://www.hero-wars.com/?gift_id=G1",
    started_at: NOW_MS - 5000,
    baseline: ["id:old"],
  });
  let failReport = true;
  const calls = [];
  const fetchImpl = async (url, init) => {
    calls.push({ url, init });
    if (url.includes("/gifts/latest")) {
      return { ok: true, status: 200, json: async () => ({ gifts: [] }) };
    }
    if (url.endsWith("/gifts/result")) {
      if (failReport) return { ok: false, status: 500 };
      return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
    }
    return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
  };
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl,
    local,
    session,
    document: { visibilityState: "hidden" },
    location: null,
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  try {
    const requestBody = JSON.stringify({
      calls: [{ name: "mailGetAll", args: {}, ident: "mail" }],
    });
    const responseText = JSON.stringify({
      results: [
        {
          ident: "mail",
          result: {
            response: {
              mail: [
                { id: "old", type: "freebie", senderId: -306, ctime: 1, reward: {} },
              ],
            },
          },
        },
      ],
    });
    controller.handleApiResponse(200, responseText, {
      method: "POST",
      body: requestBody,
    });
    await new Promise((r) => setTimeout(r, 0));
    const stored = JSON.parse(local.data[GIFT_PENDING_RESULTS_KEY]);
    assert.strictEqual(stored.length, 1);
    assert.deepStrictEqual(stored[0], {
      account: "Alice",
      platform: "web",
      giftId: "G1",
      status: "already",
      url: "https://www.hero-wars.com/?gift_id=G1",
      source: "result",
    });
    failReport = false;
    await controller.pull();
    await new Promise((r) => setTimeout(r, 0));
    assert.strictEqual(local.data[GIFT_PENDING_RESULTS_KEY], undefined);
    const resultCalls = calls.filter((c) => c.url.endsWith("/gifts/result"));
    assert.strictEqual(resultCalls.length, 2);
    assert.deepStrictEqual(JSON.parse(resultCalls[1].init.body), {
      account: "Alice",
      platform: "web",
      gift_id: "G1",
      status: "already",
    });
  } finally {
    controller.stop();
  }
});

test("installGiftBridge drops permanent 400 result reports without queueing", async () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  writeMailBaseline(local, "Alice", ["id:old"]);
  writeActiveClaim(session, {
    account: "Alice",
    platform: "web",
    gift_id: "G1",
    url: "https://www.hero-wars.com/?gift_id=G1",
    started_at: NOW_MS - 5000,
    baseline: ["id:old"],
  });
  const calls = [];
  const fetchImpl = async (url, init) => {
    calls.push({ url, init });
    if (url.includes("/gifts/latest")) {
      return { ok: true, status: 200, json: async () => ({ gifts: [] }) };
    }
    return { ok: false, status: 400 };
  };
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl,
    local,
    session,
    document: { visibilityState: "hidden" },
    location: null,
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  try {
    const requestBody = JSON.stringify({
      calls: [{ name: "mailGetAll", args: {}, ident: "mail" }],
    });
    const responseText = JSON.stringify({
      results: [
        {
          ident: "mail",
          result: {
            response: {
              mail: [
                { id: "old", type: "freebie", senderId: -306, ctime: 1, reward: {} },
              ],
            },
          },
        },
      ],
    });
    controller.handleApiResponse(200, responseText, {
      method: "POST",
      body: requestBody,
    });
    await new Promise((r) => setTimeout(r, 0));
    assert.strictEqual(local.data[GIFT_PENDING_RESULTS_KEY], undefined);
    await controller.pull();
    await new Promise((r) => setTimeout(r, 0));
    assert.strictEqual(calls.filter((c) => c.url.endsWith("/gifts/result")).length, 1);
  } finally {
    controller.stop();
  }
});


test("gift_id and URL gift_id validation is shared across presentable and claim helpers", () => {
  assert.strictEqual(isValidGiftId("G1"), true);
  assert.strictEqual(isValidGiftId("A_b-1"), true);
  assert.strictEqual(isValidGiftId("bad|id"), false);
  assert.strictEqual(isValidGiftId("bad id"), false);
  assert.strictEqual(isValidGiftId("x".repeat(129)), false);
  assert.strictEqual(isValidGiftId(""), false);

  const mismatch = validGift({
    gift_id: "G1",
    url: "https://www.hero-wars.com/?gift_id=G2",
  });
  assert.strictEqual(filterPresentableGifts([mismatch], NOW_MS).length, 0);
  const badId = validGift({
    gift_id: "bad|id",
    url: "https://www.hero-wars.com/?gift_id=bad%7Cid",
  });
  assert.strictEqual(filterPresentableGifts([badId], NOW_MS).length, 0);

  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  const navigated = [];
  const deps = {
    local,
    session,
    now: () => NOW_MS,
    navigate: (url) => navigated.push(url),
  };
  assert.strictEqual(beginGiftClaim(mismatch, deps, "Alice", "manual"), false);
  assert.strictEqual(beginGiftClaim(badId, deps, "Alice", "manual"), false);
  assert.deepStrictEqual(navigated, []);
  assert.strictEqual(readActiveClaim(session), null);

  assert.strictEqual(
    observeUrlForGift(
      { href: "https://www.hero-wars.com/?gift_id=G2" },
      "G1",
    ),
    "https://www.hero-wars.com/?nx_source=group_posting&gift_id=G1",
  );
  assert.strictEqual(
    observeUrlForGift(
      { href: "https://www.hero-wars.com/?gift_id=G1" },
      "bad|id",
    ),
    "",
  );
  assert.strictEqual(
    giftIdFromLocation({
      href: "https://www.hero-wars.com/?gift_id=bad%7Cid",
    }),
    null,
  );
  assert.strictEqual(giftIdFromLocation({ search: "?gift_id=bad|id" }), null);
});

test("report waits for delayed observe before sending result", async () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  const calls = [];
  let releaseObserve;
  const observeGate = new Promise((resolve) => {
    releaseObserve = resolve;
  });
  const fetchImpl = async (url, init) => {
    calls.push({ url, init });
    if (url.includes("/gifts/latest")) {
      return { ok: true, status: 200, json: async () => ({ gifts: [] }) };
    }
    if (url.endsWith("/gifts/observe")) {
      await observeGate;
      return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
    }
    return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
  };
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl,
    local,
    session,
    document: { visibilityState: "hidden" },
    location: null,
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  try {
    const requestBody = JSON.stringify({
      calls: [
        { name: "registration", args: { giftId: "G1" }, ident: "reg" },
        { name: "mailGetAll", args: {}, ident: "mail" },
      ],
    });
    const responseText = JSON.stringify({
      results: [
        { ident: "reg", result: { response: { isNewUser: false } } },
        {
          ident: "mail",
          result: {
            response: {
              mail: [
                {
                  id: "new",
                  type: "freebie",
                  senderId: -306,
                  ctime: NOW_MS / 1000,
                  reward: {},
                },
              ],
            },
          },
        },
      ],
    });
    controller.handleApiResponse(200, responseText, {
      method: "POST",
      body: requestBody,
    });
    await new Promise((r) => setTimeout(r, 0));
    assert.strictEqual(calls.filter((c) => c.url.endsWith("/gifts/observe")).length, 1);
    assert.strictEqual(calls.filter((c) => c.url.endsWith("/gifts/result")).length, 0);
    releaseObserve();
    await new Promise((r) => setTimeout(r, 0));
    await new Promise((r) => setTimeout(r, 0));
    const observeIndex = calls.findIndex((c) => c.url.endsWith("/gifts/observe"));
    const resultIndex = calls.findIndex((c) => c.url.endsWith("/gifts/result"));
    assert.ok(observeIndex !== -1);
    assert.ok(resultIndex > observeIndex);
  } finally {
    controller.stop();
  }
});

test("failed observe is retried before result and queued result flushes after observe succeeds", async () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  const calls = [];
  let observeAttempts = 0;
  const fetchImpl = async (url, init) => {
    calls.push({ url, init });
    if (url.includes("/gifts/latest")) {
      return { ok: true, status: 200, json: async () => ({ gifts: [] }) };
    }
    if (url.endsWith("/gifts/observe")) {
      observeAttempts += 1;
      if (observeAttempts <= 2) return { ok: false, status: 500 };
      return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
    }
    return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
  };
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl,
    local,
    session,
    document: { visibilityState: "hidden" },
    location: null,
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  try {
    const requestBody = JSON.stringify({
      calls: [
        { name: "registration", args: { giftId: "G3" }, ident: "reg" },
        { name: "mailGetAll", args: {}, ident: "mail" },
      ],
    });
    const responseText = JSON.stringify({
      results: [
        { ident: "reg", result: { response: { isNewUser: false } } },
        {
          ident: "mail",
          result: {
            response: {
              mail: [
                {
                  id: "new",
                  type: "freebie",
                  senderId: -306,
                  ctime: NOW_MS / 1000,
                  reward: {},
                },
              ],
            },
          },
        },
      ],
    });
    controller.handleApiResponse(200, responseText, {
      method: "POST",
      body: requestBody,
    });
    await new Promise((r) => setTimeout(r, 0));
    await new Promise((r) => setTimeout(r, 0));
    assert.strictEqual(observeAttempts, 2);
    assert.strictEqual(calls.filter((c) => c.url.endsWith("/gifts/result")).length, 0);
    const stored = JSON.parse(local.data[GIFT_PENDING_RESULTS_KEY]);
    assert.strictEqual(stored.length, 1);
    assert.strictEqual(stored[0].giftId, "G3");

    await controller.pull();
    await new Promise((r) => setTimeout(r, 0));
    assert.strictEqual(observeAttempts, 3);
    assert.strictEqual(calls.filter((c) => c.url.endsWith("/gifts/result")).length, 1);
    assert.strictEqual(local.data[GIFT_PENDING_RESULTS_KEY], undefined);
    assert.strictEqual(readActiveClaim(session), null);
  } finally {
    controller.stop();
  }
});

test("observe failure can be retried by a later observation for the same gift", async () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  const calls = [];
  let observeAttempts = 0;
  const fetchImpl = async (url, init) => {
    calls.push({ url, init });
    if (url.includes("/gifts/latest")) {
      return { ok: true, status: 200, json: async () => ({ gifts: [] }) };
    }
    if (url.endsWith("/gifts/observe")) {
      observeAttempts += 1;
      if (observeAttempts === 1) return { ok: false, status: 500 };
      return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
    }
    return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
  };
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl,
    local,
    session,
    document: { visibilityState: "hidden" },
    location: null,
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  try {
    const requestBody = JSON.stringify({
      calls: [{ name: "registration", args: { giftId: "G4" }, ident: "reg" }],
    });
    const responseText = JSON.stringify({
      results: [{ ident: "reg", result: { response: { isNewUser: false } } }],
    });
    controller.handleApiResponse(200, responseText, {
      method: "POST",
      body: requestBody,
    });
    await new Promise((r) => setTimeout(r, 0));
    assert.strictEqual(observeAttempts, 1);
    // Clear the active claim so a later registration observation can re-observe.
    clearActiveClaim(session);
    controller.handleApiResponse(200, responseText, {
      method: "POST",
      body: requestBody,
    });
    await new Promise((r) => setTimeout(r, 0));
    assert.strictEqual(observeAttempts, 2);
  } finally {
    controller.stop();
  }
});


test("observeGiftOutcome classifies ok/retry/drop", async () => {
  const base = {
    baseUrl: "http://127.0.0.1:8765",
    account: "Alice",
    giftId: "G1",
    url: "https://www.hero-wars.com/?gift_id=G1",
    source: "url",
  };
  const withResponse = (response) =>
    observeGiftOutcome({ ...base, fetchImpl: async () => response });
  assert.strictEqual(await withResponse({ ok: true, status: 200 }), "ok");
  assert.strictEqual(await withResponse({ ok: false, status: 500 }), "retry");
  assert.strictEqual(await withResponse({ ok: false, status: 408 }), "retry");
  assert.strictEqual(await withResponse({ ok: false, status: 429 }), "retry");
  assert.strictEqual(await withResponse({ ok: false, status: 400 }), "drop");
  assert.strictEqual(await withResponse({ ok: false, status: 404 }), "drop");
  assert.strictEqual(await withResponse({ ok: false, status: 422 }), "drop");
  assert.strictEqual(
    await observeGiftOutcome({
      ...base,
      fetchImpl: async () => {
        throw new Error("network down");
      },
    }),
    "retry",
  );
});

test("observe permanent 4xx drop does not queue result and does not block later pulls", async () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  const calls = [];
  const fetchImpl = async (url, init) => {
    calls.push({ url, init });
    if (url.includes("/gifts/latest")) {
      return { ok: true, status: 200, json: async () => ({ gifts: [] }) };
    }
    if (url.endsWith("/gifts/observe")) {
      return { ok: false, status: 400 };
    }
    return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
  };
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl,
    local,
    session,
    document: { visibilityState: "hidden" },
    location: null,
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  try {
    const requestBody = JSON.stringify({
      calls: [
        { name: "registration", args: { giftId: "G1" }, ident: "reg" },
        { name: "mailGetAll", args: {}, ident: "mail" },
      ],
    });
    const responseText = JSON.stringify({
      results: [
        { ident: "reg", result: { response: { isNewUser: false } } },
        {
          ident: "mail",
          result: {
            response: {
              mail: [
                {
                  id: "new",
                  type: "freebie",
                  senderId: -306,
                  ctime: NOW_MS / 1000,
                  reward: {},
                },
              ],
            },
          },
        },
      ],
    });
    controller.handleApiResponse(200, responseText, {
      method: "POST",
      body: requestBody,
    });
    await new Promise((r) => setTimeout(r, 0));
    await new Promise((r) => setTimeout(r, 0));
    assert.strictEqual(calls.filter((c) => c.url.endsWith("/gifts/observe")).length, 1);
    assert.strictEqual(calls.filter((c) => c.url.endsWith("/gifts/result")).length, 1);
    assert.strictEqual(local.data[GIFT_PENDING_RESULTS_KEY], undefined);
    await controller.pull();
    await new Promise((r) => setTimeout(r, 0));
    assert.strictEqual(calls.filter((c) => c.url.endsWith("/gifts/observe")).length, 1);
    assert.strictEqual(calls.filter((c) => c.url.endsWith("/gifts/result")).length, 1);
  } finally {
    controller.stop();
  }
});

test("pending flush ignores permanent observe drop, reports result, and continues", async () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  const calls = [];
  let observeAttempts = 0;
  const fetchImpl = async (url, init) => {
    calls.push({ url, init });
    if (url.includes("/gifts/latest")) {
      return { ok: true, status: 200, json: async () => ({ gifts: [] }) };
    }
    if (url.endsWith("/gifts/observe")) {
      observeAttempts += 1;
      if (observeAttempts >= 3) return { ok: false, status: 400 };
      return { ok: false, status: 500 };
    }
    return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
  };
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl,
    local,
    session,
    document: { visibilityState: "hidden" },
    location: null,
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  try {
    const requestBody = JSON.stringify({
      calls: [
        { name: "registration", args: { giftId: "G_DROP" }, ident: "reg" },
        { name: "mailGetAll", args: {}, ident: "mail" },
      ],
    });
    const responseText = JSON.stringify({
      results: [
        { ident: "reg", result: { response: { isNewUser: false } } },
        {
          ident: "mail",
          result: {
            response: {
              mail: [
                {
                  id: "new",
                  type: "freebie",
                  senderId: -306,
                  ctime: NOW_MS / 1000,
                  reward: {},
                },
              ],
            },
          },
        },
      ],
    });
    controller.handleApiResponse(200, responseText, {
      method: "POST",
      body: requestBody,
    });
    await new Promise((r) => setTimeout(r, 0));
    await new Promise((r) => setTimeout(r, 0));
    const stored = JSON.parse(local.data[GIFT_PENDING_RESULTS_KEY]);
    assert.strictEqual(stored.length, 1);
    assert.strictEqual(stored[0].giftId, "G_DROP");
    stored.push({
      account: "Alice",
      platform: "web",
      giftId: "G_NEXT",
      status: "already",
    });
    local.setItem(GIFT_PENDING_RESULTS_KEY, JSON.stringify(stored));

    await controller.pull();
    await new Promise((r) => setTimeout(r, 0));
    const resultBodies = calls
      .filter((c) => c.url.endsWith("/gifts/result"))
      .map((c) => JSON.parse(c.init.body).gift_id);
    assert.deepStrictEqual(resultBodies, ["G_DROP", "G_NEXT"]);
    assert.strictEqual(local.data[GIFT_PENDING_RESULTS_KEY], undefined);
  } finally {
    controller.stop();
  }
});

test("pull releases pulling lock when response body stalls past timeout", async () => {
  const local = memoryStorage({
    ...boundPlayer("Alice"),
    [GIFT_PULL_MINUTES_KEY]: "60",
  });
  const session = memoryStorage();
  const calls = [];
  let now = NOW_MS;
  let stallBody = true;
  const fetchImpl = async (url) => {
    calls.push(url);
    if (url.includes("/gifts/latest")) {
      if (stallBody) {
        return {
          ok: true,
          status: 200,
          text: () => new Promise(() => {}),
        };
      }
      return {
        ok: true,
        status: 200,
        text: async () => JSON.stringify({ gifts: [] }),
      };
    }
    return { ok: true, status: 200 };
  };
  const realSetTimeout = globalThis.setTimeout;
  const realClearTimeout = globalThis.clearTimeout;
  const timers = [];
  globalThis.setTimeout = (fn, delay, ...args) => {
    if (delay === 5000) {
      const id = { fn, cleared: false };
      timers.push(id);
      return id;
    }
    return realSetTimeout(fn, delay, ...args);
  };
  globalThis.clearTimeout = (id) => {
    if (id && typeof id === "object" && "cleared" in id) {
      id.cleared = true;
      return;
    }
    realClearTimeout(id);
  };
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => now,
    fetchImpl,
    local,
    session,
    document: { visibilityState: "visible" },
    location: null,
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  try {
    await new Promise((r) => realSetTimeout(r, 0));
    const activeTimers = timers.filter((t) => !t.cleared);
    assert.ok(activeTimers.length >= 1);
    activeTimers[activeTimers.length - 1].fn();
    await new Promise((r) => realSetTimeout(r, 0));
    stallBody = false;
    now += 60 * 60_000;
    await controller.pull();
    await new Promise((r) => realSetTimeout(r, 0));
    assert.strictEqual(calls.filter((u) => u.includes("/gifts/latest")).length, 2);
  } finally {
    controller.stop();
    globalThis.setTimeout = realSetTimeout;
    globalThis.clearTimeout = realClearTimeout;
  }
});

test("pending write failure exits flush loop instead of reposting forever", async () => {
  const entry = {
    account: "Alice",
    platform: "web",
    giftId: "G1",
    status: "claimed",
  };
  const base = memoryStorage({
    ...boundPlayer("Alice"),
    [GIFT_PENDING_RESULTS_KEY]: JSON.stringify([entry]),
  });
  const failing = {
    getItem: (key) => base.getItem(key),
    setItem: (key, value) => {
      if (key === GIFT_PENDING_RESULTS_KEY) throw new Error("quota exceeded");
      base.setItem(key, value);
    },
    removeItem: (key) => {
      if (key === GIFT_PENDING_RESULTS_KEY) throw new Error("quota exceeded");
      base.removeItem(key);
    },
  };
  assert.strictEqual(writePendingGiftResults(failing, []), false);
  assert.strictEqual(writePendingGiftResults(failing, [entry]), false);
  assert.strictEqual(enqueuePendingGiftResult(failing, entry), false);

  let resultCalls = 0;
  const fetchImpl = async (url) => {
    if (url.includes("/gifts/latest")) {
      return { ok: true, status: 200, json: async () => ({ gifts: [] }) };
    }
    if (url.endsWith("/gifts/result")) {
      resultCalls += 1;
      if (resultCalls >= 4) return { ok: false, status: 500 };
      return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
    }
    return { ok: true, status: 200 };
  };
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl,
    local: failing,
    session: memoryStorage(),
    document: { visibilityState: "hidden" },
    location: null,
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  try {
    await new Promise((r) => setTimeout(r, 0));
    await new Promise((r) => setTimeout(r, 0));
    assert.strictEqual(resultCalls, 1);
    await controller.pull();
    await new Promise((r) => setTimeout(r, 0));
    assert.strictEqual(resultCalls, 1);
  } finally {
    controller.stop();
  }
});

test("gift_id extraction requires exactly one valid value without trimming", () => {
  assert.strictEqual(
    giftIdFromUrlString("https://www.hero-wars.com/?gift_id=G1"),
    "G1",
  );
  assert.strictEqual(
    giftIdFromUrlString("https://www.hero-wars.com/?gift_id=G1&gift_id=G2"),
    null,
  );
  assert.strictEqual(
    giftIdFromUrlString("https://www.hero-wars.com/?gift_id=G1&gift_id=G1"),
    null,
  );
  assert.strictEqual(
    giftIdFromUrlString("https://www.hero-wars.com/?gift_id=%20G1"),
    null,
  );
  assert.strictEqual(
    giftIdFromUrlString("https://www.hero-wars.com/?gift_id=G1%20"),
    null,
  );
  const payload = encodeURIComponent(
    JSON.stringify({ nx_source: "group_posting", gift_id: "FB1" }),
  );
  const fbUrl = `https://www.facebook.com/gaming/play/1701433570146040/?payload=${payload}`;
  assert.strictEqual(giftIdFromUrlString(fbUrl), "FB1");
  assert.strictEqual(
    giftIdFromUrlString(`${fbUrl}&gift_id=FB2`),
    null,
  );
  assert.strictEqual(
    giftIdFromUrlString(
      `https://www.hero-wars.com/?payload=${encodeURIComponent(
        JSON.stringify({ gift_id: "G1" }),
      )}`,
    ),
    null,
  );
  assert.strictEqual(
    giftIdFromLocation({
      href: "https://www.hero-wars.com/?gift_id=G1&gift_id=G2",
    }),
    null,
  );
  assert.strictEqual(
    filterPresentableGifts(
      [
        validGift({
          url: "https://www.hero-wars.com/?gift_id=G1&gift_id=G2",
        }),
      ],
      NOW_MS,
    ).length,
    0,
  );
});

test("adopting an existing active claim still observes the URL gift once per page load", async () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  writeActiveClaim(session, {
    account: "Alice",
    platform: "web",
    gift_id: "G1",
    url: "https://www.hero-wars.com/?gift_id=G1",
    started_at: NOW_MS - 1000,
    baseline: null,
    origin: "manual",
  });
  const calls = [];
  const fetchImpl = async (url, init) => {
    calls.push({ url, init });
    if (url.includes("/gifts/latest")) {
      return { ok: true, status: 200, json: async () => ({ gifts: [] }) };
    }
    return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
  };
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl,
    local,
    session,
    document: { visibilityState: "visible" },
    location: {
      search: "?gift_id=G1",
      href: "https://www.hero-wars.com/?gift_id=G1",
    },
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  try {
    await new Promise((r) => setTimeout(r, 0));
    const observes = calls.filter((c) => c.url.endsWith("/gifts/observe"));
    assert.strictEqual(observes.length, 1);
    const body = JSON.parse(observes[0].init.body);
    assert.strictEqual(body.gift_id, "G1");
    assert.strictEqual(body.source, "url");
    assert.strictEqual(body.account, "Alice");
    const active = readActiveClaim(session);
    assert.strictEqual(active.gift_id, "G1");
    assert.strictEqual(active.started_at, NOW_MS - 1000);
  } finally {
    controller.stop();
  }
});


test("direct result success removes an existing pending result for the same gift", async () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  writeMailBaseline(local, "Alice", ["id:old"]);
  writeActiveClaim(session, {
    account: "Alice",
    platform: "web",
    gift_id: "G1",
    url: "https://www.hero-wars.com/?gift_id=G1",
    started_at: NOW_MS - 5000,
    baseline: ["id:old"],
  });
  const calls = [];
  const fetchImpl = async (url, init) => {
    calls.push({ url, init });
    if (url.includes("/gifts/latest")) {
      return { ok: true, status: 200, json: async () => ({ gifts: [] }) };
    }
    return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
  };
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl,
    local,
    session,
    document: { visibilityState: "hidden" },
    location: null,
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  try {
    await new Promise((r) => setTimeout(r, 0));
    local.setItem(
      GIFT_PENDING_RESULTS_KEY,
      JSON.stringify([
        {
          account: "Alice",
          platform: "web",
          giftId: "G1",
          status: "already",
        },
      ]),
    );
    const requestBody = JSON.stringify({
      calls: [{ name: "mailGetAll", args: {}, ident: "mail" }],
    });
    const responseText = JSON.stringify({
      results: [
        {
          ident: "mail",
          result: {
            response: {
              mail: [
                { id: "old", type: "freebie", senderId: -306, ctime: 1, reward: {} },
              ],
            },
          },
        },
      ],
    });
    controller.handleApiResponse(200, responseText, {
      method: "POST",
      body: requestBody,
    });
    await new Promise((r) => setTimeout(r, 0));
    await new Promise((r) => setTimeout(r, 0));
    assert.strictEqual(local.data[GIFT_PENDING_RESULTS_KEY], undefined);
    assert.strictEqual(calls.filter((c) => c.url.endsWith("/gifts/result")).length, 1);
    await controller.pull();
    await new Promise((r) => setTimeout(r, 0));
    assert.strictEqual(calls.filter((c) => c.url.endsWith("/gifts/result")).length, 1);
  } finally {
    controller.stop();
  }
});

test("beginGiftClaim derives platform from facebook URL when unspecified", () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  const gift = validGift({
    platform: undefined,
    gift_id: "FB1",
    url: "https://www.facebook.com/?gift_id=FB1",
  });
  assert.strictEqual(
    beginGiftClaim(
      gift,
      { local, session, now: () => NOW_MS, navigate: () => {} },
      "Alice",
      "manual",
    ),
    true,
  );
  const active = readActiveClaim(session);
  assert.ok(active);
  assert.strictEqual(active.platform, "facebook");
});

test("stop removes the visibilitychange listener", () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  let addedHandler = null;
  let removedHandler = null;
  const fakeDoc = {
    visibilityState: "hidden",
    body: null,
    addEventListener: (type, fn) => {
      if (type === "visibilitychange") addedHandler = fn;
    },
    removeEventListener: (type, fn) => {
      if (type === "visibilitychange") removedHandler = fn;
    },
  };
  const previousDocument = globalThis.document;
  globalThis.document = fakeDoc;
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl: async () => ({
      ok: true,
      status: 200,
      json: async () => ({ gifts: [] }),
    }),
    local,
    session,
    document: fakeDoc,
    location: null,
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  try {
    assert.strictEqual(typeof addedHandler, "function");
    controller.stop();
    assert.strictEqual(removedHandler, addedHandler);
  } finally {
    controller.stop();
    globalThis.document = previousDocument;
  }
});


test("beginGiftClaim refuses manual open of another gift while an active claim exists", () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  writeActiveClaim(session, {
    account: "Alice",
    platform: "web",
    gift_id: "GIFT_A",
    url: "https://www.hero-wars.com/?gift_id=GIFT_A",
    started_at: NOW_MS - 5000,
    baseline: ["id:old"],
    origin: "manual",
  });
  const navigated = [];
  const logs = [];
  const giftB = validGift({
    gift_id: "GIFT_B",
    url: "https://www.hero-wars.com/?gift_id=GIFT_B",
  });
  assert.strictEqual(
    beginGiftClaim(
      giftB,
      {
        local,
        session,
        now: () => NOW_MS,
        navigate: (url) => navigated.push(url),
        log: (message) => logs.push(message),
      },
      "Alice",
      "manual",
    ),
    false,
  );
  assert.deepStrictEqual(navigated, []);
  const active = readActiveClaim(session);
  assert.strictEqual(active.gift_id, "GIFT_A");
  assert.strictEqual(active.url, "https://www.hero-wars.com/?gift_id=GIFT_A");
  assert.strictEqual(active.started_at, NOW_MS - 5000);
  assert.deepStrictEqual(active.baseline, ["id:old"]);
  assert.ok(logs.some((message) => message.includes("refusing to overwrite")));
});


test("report persists pending before sending and resends after interruption", async () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  writeMailBaseline(local, "Alice", ["id:old"]);
  writeActiveClaim(session, {
    account: "Alice",
    platform: "web",
    gift_id: "G1",
    url: "https://www.hero-wars.com/?gift_id=G1",
    started_at: NOW_MS - 5000,
    baseline: ["id:old"],
  });
  let releaseResult;
  const hangingResult = new Promise((resolve) => {
    releaseResult = resolve;
  });
  const fetchImpl1 = async (url, init) => {
    if (url.includes("/gifts/latest")) {
      return { ok: true, status: 200, json: async () => ({ gifts: [] }) };
    }
    if (url.endsWith("/gifts/observe")) {
      return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
    }
    if (url.endsWith("/gifts/result")) {
      return await hangingResult;
    }
    return { ok: true, status: 200 };
  };
  const controller1 = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl: fetchImpl1,
    local,
    session,
    document: { visibilityState: "hidden" },
    location: null,
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  try {
    const requestBody = JSON.stringify({
      calls: [{ name: "mailGetAll", args: {}, ident: "mail" }],
    });
    const responseText = JSON.stringify({
      results: [
        {
          ident: "mail",
          result: {
            response: {
              mail: [
                { id: "old", type: "freebie", senderId: -306, ctime: 1, reward: {} },
              ],
            },
          },
        },
      ],
    });
    controller1.handleApiResponse(200, responseText, {
      method: "POST",
      body: requestBody,
    });
    const stored = JSON.parse(local.data[GIFT_PENDING_RESULTS_KEY]);
    assert.strictEqual(stored.length, 1);
    assert.strictEqual(stored[0].giftId, "G1");
    await new Promise((r) => setTimeout(r, 0));
    await new Promise((r) => setTimeout(r, 0));
    controller1.stop();
  } finally {
    releaseResult({ ok: true, status: 200, json: async () => ({ status: "ok" }) });
  }

  const calls2 = [];
  const fetchImpl2 = async (url, init) => {
    calls2.push({ url, init });
    if (url.includes("/gifts/latest")) {
      return { ok: true, status: 200, json: async () => ({ gifts: [] }) };
    }
    if (url.endsWith("/gifts/observe")) {
      return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
    }
    return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
  };
  const controller2 = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl: fetchImpl2,
    local,
    session,
    document: { visibilityState: "hidden" },
    location: null,
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  try {
    await new Promise((r) => setTimeout(r, 0));
    await new Promise((r) => setTimeout(r, 0));
    await new Promise((r) => setTimeout(r, 0));
    const resultCalls = calls2.filter((c) => c.url.endsWith("/gifts/result"));
    assert.strictEqual(resultCalls.length, 1);
    assert.strictEqual(JSON.parse(resultCalls[0].init.body).gift_id, "G1");
    assert.strictEqual(local.data[GIFT_PENDING_RESULTS_KEY], undefined);
  } finally {
    controller2.stop();
  }
});

test("pending flush after reload observes persisted URL before reporting result", async () => {
  const entry = {
    account: "Alice",
    platform: "web",
    giftId: "G_RELOAD",
    status: "claimed",
    url: "https://www.hero-wars.com/?gift_id=G_RELOAD",
    source: "userscript",
  };
  const local = memoryStorage({
    ...boundPlayer("Alice"),
    [GIFT_PENDING_RESULTS_KEY]: JSON.stringify([entry]),
  });
  const observed = new Set();
  const calls = [];
  const fetchImpl = async (url, init) => {
    calls.push({ url, init });
    if (url.includes("/gifts/latest")) {
      return { ok: true, status: 200, json: async () => ({ gifts: [] }) };
    }
    if (url.endsWith("/gifts/observe")) {
      const body = JSON.parse(init.body);
      observed.add(body.gift_id);
      return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
    }
    if (url.endsWith("/gifts/result")) {
      const body = JSON.parse(init.body);
      if (!observed.has(body.gift_id)) return { ok: false, status: 404 };
      return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
    }
    return { ok: true, status: 200 };
  };
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl,
    local,
    session: memoryStorage(),
    document: { visibilityState: "hidden" },
    location: null,
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  try {
    for (let i = 0; i < 6; i += 1) {
      await new Promise((r) => setTimeout(r, 0));
    }
    const observes = calls.filter((c) => c.url.endsWith("/gifts/observe"));
    assert.strictEqual(observes.length, 1);
    const observeBody = JSON.parse(observes[0].init.body);
    assert.strictEqual(observeBody.url, entry.url);
    assert.strictEqual(observeBody.source, entry.source);
    const results = calls.filter((c) => c.url.endsWith("/gifts/result"));
    assert.strictEqual(results.length, 1);
    assert.strictEqual(JSON.parse(results[0].init.body).gift_id, "G_RELOAD");
    assert.strictEqual(local.data[GIFT_PENDING_RESULTS_KEY], undefined);
  } finally {
    controller.stop();
  }
});

test("stop prevents in-flight pull from rendering and blocks later observations", async () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  let releaseFetch;
  const hangingFetch = new Promise((resolve) => {
    releaseFetch = resolve;
  });
  const observes = [];
  const rendered = [];
  const fetchImpl = async (url, init) => {
    if (url.includes("/gifts/latest")) return await hangingFetch;
    if (url.endsWith("/gifts/observe")) observes.push({ url, init });
    return { ok: true, status: 200 };
  };
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl,
    local,
    session,
    document: { visibilityState: "visible" },
    location: null,
    navigate: () => {},
    renderPanel: (items) => rendered.push(items),
    log: () => {},
  });
  try {
    await new Promise((r) => setTimeout(r, 0));
    controller.stop();
    const requestBody = JSON.stringify({
      calls: [{ name: "registration", args: { giftId: "G1" }, ident: "reg" }],
    });
    const responseText = JSON.stringify({
      results: [{ ident: "reg", result: { response: { isNewUser: false } } }],
    });
    controller.handleApiResponse(200, responseText, {
      method: "POST",
      body: requestBody,
    });
    assert.strictEqual(readActiveClaim(session), null);
    assert.strictEqual(observes.length, 0);
    releaseFetch({
      ok: true,
      status: 200,
      text: async () => JSON.stringify({ gifts: [validGift()] }),
    });
    await new Promise((r) => setTimeout(r, 0));
    await new Promise((r) => setTimeout(r, 0));
    assert.deepStrictEqual(rendered, []);
  } finally {
    controller.stop();
  }
});

test("stop prevents claim watch timer from re-registering", () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  writeMailBaseline(local, "Alice", ["id:old"]);
  writeActiveClaim(session, {
    account: "Alice",
    platform: "web",
    gift_id: "G1",
    url: "https://www.hero-wars.com/?gift_id=G1",
    started_at: NOW_MS - 5000,
    baseline: ["id:old"],
  });
  const realSetTimeout = globalThis.setTimeout;
  const realClearTimeout = globalThis.clearTimeout;
  const scheduled = [];
  globalThis.setTimeout = (fn, delay, ...args) => {
    if (delay === 1000) {
      const id = { fn, cleared: false };
      scheduled.push(id);
      return id;
    }
    return realSetTimeout(fn, delay, ...args);
  };
  globalThis.clearTimeout = (id) => {
    if (id && typeof id === "object" && "cleared" in id) {
      id.cleared = true;
      return;
    }
    realClearTimeout(id);
  };
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl: async (url) => {
      if (url.includes("/gifts/latest")) {
        return { ok: true, status: 200, json: async () => ({ gifts: [] }) };
      }
      return { ok: true, status: 200 };
    },
    local,
    session,
    document: { visibilityState: "hidden" },
    location: null,
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  try {
    assert.strictEqual(scheduled.length, 1);
    controller.stop();
    scheduled[0].fn();
    assert.strictEqual(scheduled.length, 1);
    assert.strictEqual(readActiveClaim(session).gift_id, "G1");
  } finally {
    controller.stop();
    globalThis.setTimeout = realSetTimeout;
    globalThis.clearTimeout = realClearTimeout;
  }
});

test("extractGiftObservation skips response parsing when calls are unrelated", () => {
  const originalParse = JSON.parse;
  let parseCalls = 0;
  JSON.parse = (...args) => {
    parseCalls += 1;
    return originalParse(...args);
  };
  try {
    const body = JSON.stringify({
      calls: [{ name: "userGetInfo", args: {}, ident: "info" }],
    });
    const response = JSON.stringify({
      results: [{ ident: "info", result: { response: { level: 1 } } }],
    });
    assert.strictEqual(extractGiftObservation(response, body), null);
    assert.strictEqual(parseCalls, 1);
  } finally {
    JSON.parse = originalParse;
  }
});

test("invalid registration giftId does not create claim, observe, or report", () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  const reports = [];
  const observes = [];
  const observer = createGiftObserver({
    local,
    session,
    location: null,
    getAccount: () => "Alice",
    now: () => NOW_MS,
    report: (p) => reports.push(p),
    observe: (p) => observes.push(p),
  });
  const requestBody = JSON.stringify({
    calls: [{ name: "registration", args: { giftId: "bad|id" }, ident: "reg" }],
  });
  const responseText = JSON.stringify({
    results: [{ ident: "reg", result: { response: { isNewUser: false } } }],
  });
  observer.handleApiResponse(200, responseText, { method: "POST", body: requestBody });
  assert.strictEqual(readActiveClaim(session), null);
  assert.deepStrictEqual(observes, []);
  assert.deepStrictEqual(reports, []);
});

test("observe payload retry cache handles more than 200 keys and re-set keys", async () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  let observeCalls = 0;
  const fetchImpl = async (url) => {
    if (url.includes("/gifts/latest")) {
      return { ok: true, status: 200, json: async () => ({ gifts: [] }) };
    }
    if (url.endsWith("/gifts/observe")) {
      observeCalls += 1;
      return { ok: false, status: 500 };
    }
    return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
  };
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl,
    local,
    session,
    document: { visibilityState: "hidden" },
    location: null,
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  try {
    for (let i = 0; i < 205; i += 1) {
      clearActiveClaim(session);
      const giftId = `G${i}`;
      controller.handleApiResponse(
        200,
        JSON.stringify({
          results: [{ ident: "reg", result: { response: { isNewUser: false } } }],
        }),
        {
          method: "POST",
          body: JSON.stringify({
            calls: [{ name: "registration", args: { giftId }, ident: "reg" }],
          }),
        },
      );
    }
    await new Promise((r) => setTimeout(r, 0));
    await new Promise((r) => setTimeout(r, 0));
    assert.strictEqual(observeCalls, 205);
    clearActiveClaim(session);
    controller.handleApiResponse(
      200,
      JSON.stringify({
        results: [{ ident: "reg", result: { response: { isNewUser: false } } }],
      }),
      {
        method: "POST",
        body: JSON.stringify({
          calls: [{ name: "registration", args: { giftId: "G0" }, ident: "reg" }],
        }),
      },
    );
    await new Promise((r) => setTimeout(r, 0));
    assert.strictEqual(observeCalls, 206);
  } finally {
    controller.stop();
  }
});


test("permanent observe drop is not re-observed for the same gift in one page", async () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  let observeCalls = 0;
  const fetchImpl = async (url) => {
    if (url.includes("/gifts/latest")) {
      return { ok: true, status: 200, json: async () => ({ gifts: [] }) };
    }
    if (url.endsWith("/gifts/observe")) {
      observeCalls += 1;
      return { ok: false, status: 400 };
    }
    return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
  };
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl,
    local,
    session,
    document: { visibilityState: "hidden" },
    location: null,
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  try {
    const requestBody = JSON.stringify({
      calls: [{ name: "registration", args: { giftId: "G1" }, ident: "reg" }],
    });
    const responseText = JSON.stringify({
      results: [{ ident: "reg", result: { response: { isNewUser: false } } }],
    });
    controller.handleApiResponse(200, responseText, {
      method: "POST",
      body: requestBody,
    });
    await new Promise((r) => setTimeout(r, 0));
    assert.strictEqual(observeCalls, 1);
    clearActiveClaim(session);
    controller.handleApiResponse(200, responseText, {
      method: "POST",
      body: requestBody,
    });
    await new Promise((r) => setTimeout(r, 0));
    assert.strictEqual(observeCalls, 1);
  } finally {
    controller.stop();
  }
});

test("flush continues when pending entry is replaced with a new status while awaiting", async () => {
  const entry = {
    account: "Alice",
    platform: "web",
    giftId: "G1",
    status: "already",
  };
  const local = memoryStorage({
    ...boundPlayer("Alice"),
    [GIFT_PENDING_RESULTS_KEY]: JSON.stringify([entry]),
  });
  const session = memoryStorage();
  let releaseFirst;
  const firstGate = new Promise((resolve) => {
    releaseFirst = resolve;
  });
  const resultBodies = [];
  let resultCalls = 0;
  const fetchImpl = async (url, init) => {
    if (url.includes("/gifts/latest")) {
      return { ok: true, status: 200, json: async () => ({ gifts: [] }) };
    }
    if (url.endsWith("/gifts/result")) {
      resultCalls += 1;
      resultBodies.push(JSON.parse(init.body));
      if (resultCalls === 1) {
        return await firstGate;
      }
      return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
    }
    return { ok: true, status: 200 };
  };
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl,
    local,
    session,
    document: { visibilityState: "hidden" },
    location: null,
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  try {
    await new Promise((r) => setTimeout(r, 0));
    assert.strictEqual(resultCalls, 1);
    local.setItem(
      GIFT_PENDING_RESULTS_KEY,
      JSON.stringify([
        {
          account: "Alice",
          platform: "web",
          giftId: "G1",
          status: "error",
          error: "new-error",
        },
      ]),
    );
    releaseFirst({ ok: true, status: 200, json: async () => ({ status: "ok" }) });
    for (let i = 0; i < 5; i += 1) {
      await new Promise((r) => setTimeout(r, 0));
    }
    assert.strictEqual(resultCalls, 2);
    assert.deepStrictEqual(resultBodies.map((b) => b.status), ["already", "error"]);
    assert.strictEqual(resultBodies[1].error, "new-error");
    assert.strictEqual(local.data[GIFT_PENDING_RESULTS_KEY], undefined);
  } finally {
    controller.stop();
  }
});


test("visibilitychange is registered on opts.document even without global document", async () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  let addedHandler = null;
  let removedHandler = null;
  const fakeDoc = {
    visibilityState: "hidden",
    body: null,
    addEventListener: (type, fn) => {
      if (type === "visibilitychange") addedHandler = fn;
    },
    removeEventListener: (type, fn) => {
      if (type === "visibilitychange") removedHandler = fn;
    },
  };
  let latestCalls = 0;
  const hadGlobalDocument = Object.prototype.hasOwnProperty.call(globalThis, "document");
  const previousDocument = globalThis.document;
  delete globalThis.document;
  try {
    const controller = installGiftBridge({
      authServerUrl: "http://127.0.0.1:8765",
      now: () => NOW_MS,
      fetchImpl: async (url) => {
        if (url.includes("/gifts/latest")) {
          latestCalls += 1;
          return { ok: true, status: 200, json: async () => ({ gifts: [] }) };
        }
        return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
      },
      local,
      session,
      document: fakeDoc,
      location: null,
      navigate: () => {},
      renderPanel: () => {},
      log: () => {},
    });
    try {
      assert.strictEqual(typeof addedHandler, "function");
      await new Promise((r) => setTimeout(r, 0));
      assert.strictEqual(latestCalls, 0);
      fakeDoc.visibilityState = "visible";
      addedHandler();
      for (let i = 0; i < 3; i += 1) {
        await new Promise((r) => setTimeout(r, 0));
      }
      assert.strictEqual(latestCalls, 1);
      controller.stop();
      assert.strictEqual(removedHandler, addedHandler);
    } finally {
      controller.stop();
    }
  } finally {
    if (hadGlobalDocument) {
      globalThis.document = previousDocument;
    }
  }
});


test("gift_id extraction rejects blanks and blank duplicate query values", () => {
  assert.strictEqual(
    giftIdFromUrlString("https://www.hero-wars.com/?gift_id="),
    null,
  );
  assert.strictEqual(
    giftIdFromUrlString("https://www.hero-wars.com/?gift_id=G1&gift_id="),
    null,
  );
});

test("allowed gift URL rejects empty userinfo in authority", () => {
  assert.strictEqual(
    isAllowedGiftUrl("https://:@www.hero-wars.com/?gift_id=G1", "web"),
    false,
  );
  assert.strictEqual(
    isAllowedGiftUrl("https://@www.hero-wars.com/?gift_id=G1", "web"),
    false,
  );
  assert.strictEqual(
    isAllowedGiftUrl(
      "https://www.hero-wars.com/?gift_id=G1&contact=a@b.example",
      "web",
    ),
    true,
  );
});

test("extractGiftObservation reads registration error from a single result wrapper", () => {
  const requestBody = JSON.stringify({
    calls: [{ name: "registration", args: { giftId: "G1" } }],
  });
  const responseText = JSON.stringify({
    result: { error: { name: "GiftNotFound" } },
  });
  const obs = extractGiftObservation(responseText, requestBody);
  assert.ok(obs && obs.registration);
  assert.strictEqual(obs.registration.giftId, "G1");
  assert.strictEqual(obs.registration.ok, false);
  assert.strictEqual(obs.registration.errorName, "GiftNotFound");
});

test("auto beginGiftClaim restores reload budget state when navigation throws", () => {
  const now = NOW_MS;
  const local = memoryStorage({
    ...boundPlayer("Alice"),
    [GIFT_AUTO_CLAIM_KEY]: "1",
  });
  const session = memoryStorage();
  assert.strictEqual(
    beginGiftClaim(
      validGift(),
      {
        local,
        session,
        now: () => now,
        navigate: () => {
          throw new Error("navigation failed");
        },
      },
      "Alice",
      "auto",
    ),
    false,
  );
  assert.strictEqual(session.data[STORAGE_KEY], undefined);
  assert.strictEqual(readActiveClaim(session), null);

  let navigated = null;
  assert.strictEqual(
    beginGiftClaim(
      validGift(),
      {
        local,
        session,
        now: () => now,
        navigate: (url) => {
          navigated = url;
        },
      },
      "Alice",
      "auto",
    ),
    true,
  );
  assert.strictEqual(navigated, validGift().url);

  const previousRaw = JSON.stringify({
    lastReloadAt: now - 60_000,
    windowStart: now - 60_000,
    reloadCount: 1,
  });
  const sessionWithBudget = memoryStorage({ [STORAGE_KEY]: previousRaw });
  assert.strictEqual(
    beginGiftClaim(
      validGift(),
      {
        local,
        session: sessionWithBudget,
        now: () => now,
        navigate: () => {
          throw new Error("navigation failed");
        },
      },
      "Alice",
      "auto",
    ),
    false,
  );
  assert.strictEqual(sessionWithBudget.data[STORAGE_KEY], previousRaw);
  assert.strictEqual(readActiveClaim(sessionWithBudget), null);
});

test("pull logs status and response detail when gifts/latest is non-2xx", async () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  const logs = [];
  let resolveLog;
  const logged = new Promise((resolve) => {
    resolveLog = resolve;
  });
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl: async (url) => {
      if (url.includes("/gifts/latest")) {
        return {
          ok: false,
          status: 503,
          text: async () => JSON.stringify({ detail: "database unavailable" }),
          json: async () => ({ detail: "database unavailable" }),
        };
      }
      return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
    },
    local,
    session,
    document: { visibilityState: "visible" },
    location: null,
    navigate: () => {},
    renderPanel: () => {},
    log: (message) => {
      logs.push(message);
      if (message.includes("503")) resolveLog();
    },
  });
  try {
    await logged;
  } finally {
    controller.stop();
  }
  assert.ok(
    logs.some(
      (message) =>
        message.includes("503") && message.includes("database unavailable"),
    ),
  );
});

test("pull does not fetch gifts/latest before a pending flush completes", async () => {
  const local = memoryStorage({
    ...boundPlayer("Alice"),
    [GIFT_PENDING_RESULTS_KEY]: JSON.stringify([
      {
        account: "Alice",
        platform: "web",
        giftId: "G1",
        status: "claimed",
        url: "https://www.hero-wars.com/?gift_id=G1",
        source: "result",
      },
    ]),
  });
  const session = memoryStorage();
  let releaseObserve;
  const observeGate = new Promise((resolve) => {
    releaseObserve = resolve;
  });
  let observeStartedResolve;
  const observeStarted = new Promise((resolve) => {
    observeStartedResolve = resolve;
  });
  const calls = [];
  const fetchImpl = async (url) => {
    calls.push(url);
    if (url.includes("/gifts/latest")) {
      return { ok: true, status: 200, json: async () => ({ gifts: [] }) };
    }
    if (url.endsWith("/gifts/observe")) {
      observeStartedResolve();
      await observeGate;
      return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
    }
    return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
  };
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl,
    local,
    session,
    document: { visibilityState: "visible" },
    location: null,
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  try {
    await observeStarted;
    const duplicatePull = controller.pull();
    await new Promise((r) => setTimeout(r, 0));
    assert.strictEqual(
      calls.filter((url) => url.includes("/gifts/latest")).length,
      0,
    );
    releaseObserve();
    await duplicatePull;
    for (let i = 0; i < 5; i += 1) {
      await new Promise((r) => setTimeout(r, 0));
    }
    assert.strictEqual(
      calls.filter((url) => url.includes("/gifts/latest")).length,
      1,
    );
  } finally {
    controller.stop();
  }
});

test("pull waits for a pending flush started by a report before fetching latest", async () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  writeMailBaseline(local, "Alice", ["id:old"]);
  writeActiveClaim(session, {
    account: "Alice",
    platform: "web",
    gift_id: "G1",
    url: "https://www.hero-wars.com/?gift_id=G1",
    started_at: NOW_MS - 5000,
    baseline: ["id:old"],
    origin: "manual",
  });
  const doc = { visibilityState: "hidden" };
  let releaseObserve;
  const observeGate = new Promise((resolve) => {
    releaseObserve = resolve;
  });
  let observeStartedResolve;
  const observeStarted = new Promise((resolve) => {
    observeStartedResolve = resolve;
  });
  const calls = [];
  const fetchImpl = async (url) => {
    calls.push(url);
    if (url.includes("/gifts/latest")) {
      return { ok: true, status: 200, json: async () => ({ gifts: [] }) };
    }
    if (url.endsWith("/gifts/observe")) {
      observeStartedResolve();
      await observeGate;
      return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
    }
    return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
  };
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl,
    local,
    session,
    document: doc,
    location: null,
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  try {
    await new Promise((r) => setTimeout(r, 0));
    const requestBody = JSON.stringify({
      calls: [{ name: "mailGetAll", args: {}, ident: "mail" }],
    });
    const responseText = JSON.stringify({
      results: [
        {
          ident: "mail",
          result: {
            response: {
              mail: [
                { id: "old", type: "freebie", senderId: -306, ctime: 1, reward: {} },
                {
                  id: "new",
                  type: "freebie",
                  senderId: -306,
                  ctime: NOW_MS / 1000,
                  reward: {},
                },
              ],
            },
          },
        },
      ],
    });
    controller.handleApiResponse(200, responseText, {
      method: "POST",
      body: requestBody,
    });
    await observeStarted;
    doc.visibilityState = "visible";
    const pullPromise = controller.pull();
    await new Promise((r) => setTimeout(r, 0));
    assert.strictEqual(
      calls.filter((url) => url.includes("/gifts/latest")).length,
      0,
    );
    releaseObserve();
    await pullPromise;
    for (let i = 0; i < 5; i += 1) {
      await new Promise((r) => setTimeout(r, 0));
    }
    assert.strictEqual(
      calls.filter((url) => url.includes("/gifts/latest")).length,
      1,
    );
  } finally {
    controller.stop();
  }
});


test("registration success for G1 does not let a later G2 error response resolve G1", () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  writeMailBaseline(local, "Alice", ["id:old"]);
  writeActiveClaim(session, {
    account: "Alice",
    platform: "web",
    gift_id: "G1",
    url: "https://www.hero-wars.com/?gift_id=G1",
    started_at: NOW_MS - 5000,
    baseline: ["id:old"],
    origin: "registration",
  });
  const reports = [];
  const observer = createGiftObserver({
    local,
    session,
    getAccount: () => "Alice",
    now: () => NOW_MS,
    report: (payload) => reports.push(payload),
  });
  const firstBody = JSON.stringify({
    calls: [{ name: "registration", args: { giftId: "G1" }, ident: "reg" }],
  });
  const firstResponse = JSON.stringify({
    results: [{ ident: "reg", result: { response: { isNewUser: false } } }],
  });
  observer.handleApiResponse(200, firstResponse, {
    method: "POST",
    body: firstBody,
  });

  const secondBody = JSON.stringify({
    calls: [
      { name: "registration", args: { giftId: "G2" }, ident: "reg" },
      { name: "mailGetAll", args: {}, ident: "mail" },
    ],
  });
  const secondResponse = JSON.stringify({
    results: [
      { ident: "reg", error: { name: "GiftNotFound" } },
      {
        ident: "mail",
        result: {
          response: {
            mail: [
              {
                id: "new",
                type: "freebie",
                senderId: -306,
                ctime: NOW_MS / 1000,
                reward: {},
              },
            ],
          },
        },
      },
    ],
  });
  observer.handleApiResponse(200, secondResponse, {
    method: "POST",
    body: secondBody,
  });

  assert.deepStrictEqual(reports, []);
  assert.strictEqual(readActiveClaim(session)?.gift_id, "G1");
});

test("allowed gift URL rejects control characters and whitespace", () => {
  const base = "https://www.hero-wars.com/?gift_id=G1";
  assert.strictEqual(isAllowedGiftUrl(base, "web"), true);
  const invalid = [
    base + "\n",
    " " + base,
    base + " ",
    base + "\x00",
    base + "\x7f",
    base + "\t",
    "https://www.hero-wars.com/?gift_id=G1&x=a b",
  ];
  for (const url of invalid) {
    assert.strictEqual(isAllowedGiftUrl(url, "web"), false, JSON.stringify(url));
  }
});

test("long gift URL is rejected and observeUrlForGift falls back to canonical URL", () => {
  const longUrl =
    "https://www.hero-wars.com/?gift_id=G1&pad=" + "a".repeat(1024);
  assert.strictEqual(isAllowedGiftUrl(longUrl, "web"), false);
  assert.strictEqual(
    observeUrlForGift({ href: longUrl }, "G1"),
    "https://www.hero-wars.com/?nx_source=group_posting&gift_id=G1",
  );
  assert.strictEqual(
    filterPresentableGifts([validGift({ url: longUrl })], NOW_MS).length,
    0,
  );
});

test("presentation requires is_valid === true", () => {
  const missing = validGift();
  delete missing.is_valid;
  const gifts = [
    missing,
    validGift({ is_valid: 0 }),
    validGift({ is_valid: "false" }),
    validGift({ is_valid: null }),
    validGift({ is_valid: undefined }),
    validGift(),
  ];
  const presentable = filterPresentableGifts(gifts, NOW_MS);
  assert.deepStrictEqual(presentable.map((g) => g.gift_id), ["G1"]);
  assert.strictEqual(presentable.length, 1);
});

test("observe dedup sets keep more than 200 gifts for the page lifetime", async () => {
  for (const drop of [false, true]) {
    const local = memoryStorage({ ...boundPlayer("Alice") });
    const session = memoryStorage();
    let observeCalls = 0;
    const controller = installGiftBridge({
      authServerUrl: "http://127.0.0.1:8765",
      now: () => NOW_MS,
      fetchImpl: async (url) => {
        if (url.includes("/gifts/latest")) {
          return { ok: true, status: 200, json: async () => ({ gifts: [] }) };
        }
        if (url.endsWith("/gifts/observe")) {
          observeCalls += 1;
          if (drop) return { ok: false, status: 400 };
          return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
        }
        return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
      },
      local,
      session,
      document: { visibilityState: "hidden" },
      location: null,
      navigate: () => {},
      renderPanel: () => {},
      log: () => {},
    });
    try {
      const sendRegistration = (giftId) => {
        const requestBody = JSON.stringify({
          calls: [{ name: "registration", args: { giftId }, ident: "reg" }],
        });
        const responseText = JSON.stringify({
          results: [
            { ident: "reg", result: { response: { isNewUser: false } } },
          ],
        });
        controller.handleApiResponse(200, responseText, {
          method: "POST",
          body: requestBody,
        });
      };
      for (let i = 0; i < 205; i += 1) {
        sendRegistration(`G${i}`);
      }
      for (let i = 0; i < 5; i += 1) {
        await new Promise((r) => setTimeout(r, 0));
      }
      assert.strictEqual(observeCalls, 205);
      sendRegistration("G0");
      for (let i = 0; i < 5; i += 1) {
        await new Promise((r) => setTimeout(r, 0));
      }
      assert.strictEqual(observeCalls, 205);
    } finally {
      controller.stop();
    }
  }
});


test("observer resolves already when mail list is empty under list field", () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  writeMailBaseline(local, "Alice", ["id:old"]);
  writeActiveClaim(session, {
    account: "Alice",
    platform: "web",
    gift_id: "G1",
    url: validGift().url,
    started_at: NOW_MS - 5000,
    baseline: ["id:old"],
  });
  const reports = [];
  const observer = createGiftObserver({
    local,
    session,
    getAccount: () => "Alice",
    now: () => NOW_MS,
    report: (p) => reports.push(p),
  });
  const requestBody = JSON.stringify({
    calls: [{ name: "mailGetAll", args: {}, ident: "mail" }],
  });
  const responseText = JSON.stringify({
    results: [
      {
        ident: "mail",
        result: { response: { list: [] } },
      },
    ],
  });
  observer.handleApiResponse(200, responseText, { method: "POST", body: requestBody });
  assert.deepStrictEqual(reports, [
    {
      giftId: "G1",
      status: "already",
      platform: "web",
      account: "Alice",
      url: validGift().url,
      source: "result",
    },
  ]);
  assert.strictEqual(readActiveClaim(session), null);
});

test("facebook location falls back to canonical web observe URL", async () => {
  const local = memoryStorage(boundPlayer("Alice"));
  const session = memoryStorage();
  const loc = { href: "https://www.facebook.com/?gift_id=G1" };
  const observeBodies = [];
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl: async (url, init) => {
      if (url.includes("/gifts/latest")) {
        return { ok: true, status: 200, json: async () => ({ gifts: [] }) };
      }
      if (url.endsWith("/gifts/observe")) {
        observeBodies.push(JSON.parse(init.body));
        return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
      }
      return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
    },
    local,
    session,
    document: { visibilityState: "hidden" },
    location: loc,
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  try {
    const requestBody = JSON.stringify({
      calls: [{ name: "registration", args: { giftId: "G1" }, ident: "reg" }],
    });
    const responseText = JSON.stringify({
      results: [{ ident: "reg", result: { response: { isNewUser: false } } }],
    });
    controller.handleApiResponse(200, responseText, {
      method: "POST",
      body: requestBody,
    });
    for (let i = 0; i < 3; i += 1) {
      await new Promise((r) => setTimeout(r, 0));
    }
    assert.strictEqual(observeBodies.length, 1);
    assert.strictEqual(observeBodies[0].platform, "web");
    assert.strictEqual(
      observeBodies[0].url,
      "https://www.hero-wars.com/?nx_source=group_posting&gift_id=G1",
    );
  } finally {
    controller.stop();
  }
});

test("report falls back to in-memory retry when pending result persistence fails", async () => {
  const base = memoryStorage({ ...boundPlayer("Alice") });
  const local = {
    getItem: (key) => base.getItem(key),
    setItem: (key, value) => {
      if (key === GIFT_PENDING_RESULTS_KEY) throw new Error("quota exceeded");
      base.setItem(key, value);
    },
    removeItem: (key) => {
      if (key === GIFT_PENDING_RESULTS_KEY) throw new Error("quota exceeded");
      base.removeItem(key);
    },
  };
  const session = memoryStorage();
  writeMailBaseline(local, "Alice", ["id:old"]);
  writeActiveClaim(session, {
    account: "Alice",
    platform: "web",
    gift_id: "G1",
    url: validGift().url,
    started_at: NOW_MS - 5000,
    baseline: ["id:old"],
    origin: "manual",
  });
  const logs = [];
  let resultAttempts = 0;
  const fetchImpl = async (url) => {
    if (url.includes("/gifts/latest")) {
      return { ok: true, status: 200, json: async () => ({ gifts: [] }) };
    }
    if (url.endsWith("/gifts/observe")) {
      return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
    }
    if (url.endsWith("/gifts/result")) {
      resultAttempts += 1;
      if (resultAttempts === 1) return { ok: false, status: 500 };
      return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
    }
    return { ok: true, status: 200 };
  };
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl,
    local,
    session,
    document: { visibilityState: "hidden" },
    location: null,
    navigate: () => {},
    renderPanel: () => {},
    log: (message) => logs.push(message),
  });
  try {
    await new Promise((r) => setTimeout(r, 0));
    const requestBody = JSON.stringify({
      calls: [{ name: "mailGetAll", args: {}, ident: "mail" }],
    });
    const responseText = JSON.stringify({
      results: [
        { ident: "mail", result: { response: { mail: [] } } },
      ],
    });
    controller.handleApiResponse(200, responseText, {
      method: "POST",
      body: requestBody,
    });
    for (let i = 0; i < 5; i += 1) await new Promise((r) => setTimeout(r, 0));
    assert.strictEqual(resultAttempts, 1);
    assert.ok(
      logs.some((message) =>
        message.includes("failed to persist pending result"),
      ),
    );
    await controller.pull();
    for (let i = 0; i < 3; i += 1) await new Promise((r) => setTimeout(r, 0));
    assert.strictEqual(resultAttempts, 2);
    assert.strictEqual(base.data[GIFT_PENDING_RESULTS_KEY], undefined);
  } finally {
    controller.stop();
  }
});

test("report reposts the same result after it was already completed", async () => {
  const local = memoryStorage({ ...boundPlayer("Alice") });
  const session = memoryStorage();
  writeMailBaseline(local, "Alice", ["id:old"]);
  const resultBodies = [];
  const fetchImpl = async (url, init) => {
    if (url.includes("/gifts/latest")) {
      return { ok: true, status: 200, json: async () => ({ gifts: [] }) };
    }
    if (url.endsWith("/gifts/observe")) {
      return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
    }
    if (url.endsWith("/gifts/result")) {
      resultBodies.push(JSON.parse(init.body));
      return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
    }
    return { ok: true, status: 200 };
  };
  const controller = installGiftBridge({
    authServerUrl: "http://127.0.0.1:8765",
    now: () => NOW_MS,
    fetchImpl,
    local,
    session,
    document: { visibilityState: "hidden" },
    location: null,
    navigate: () => {},
    renderPanel: () => {},
    log: () => {},
  });
  try {
    await new Promise((r) => setTimeout(r, 0));
    const claim = {
      account: "Alice",
      platform: "web",
      gift_id: "G1",
      url: validGift().url,
      started_at: NOW_MS - 5000,
      baseline: ["id:old"],
      origin: "manual",
    };
    const requestBody = JSON.stringify({
      calls: [{ name: "mailGetAll", args: {}, ident: "mail" }],
    });
    const responseText = JSON.stringify({
      results: [
        { ident: "mail", result: { response: { mail: [] } } },
      ],
    });
    writeActiveClaim(session, claim);
    controller.handleApiResponse(200, responseText, {
      method: "POST",
      body: requestBody,
    });
    for (let i = 0; i < 5; i += 1) await new Promise((r) => setTimeout(r, 0));
    assert.strictEqual(resultBodies.length, 1);
    assert.strictEqual(resultBodies[0].status, "already");

    writeActiveClaim(session, claim);
    controller.handleApiResponse(200, responseText, {
      method: "POST",
      body: requestBody,
    });
    for (let i = 0; i < 5; i += 1) await new Promise((r) => setTimeout(r, 0));
    assert.strictEqual(resultBodies.length, 2);
    assert.deepStrictEqual(resultBodies[1], resultBodies[0]);
  } finally {
    controller.stop();
  }
});

test("observer baseline null resolves claimed/already from freebie ctimes", () => {
  const run = (ctime) => {
    const local = memoryStorage(boundPlayer("Alice"));
    const session = memoryStorage();
    writeActiveClaim(session, {
      account: "Alice",
      userId: "12345",
      platform: "web",
      gift_id: "G1",
      url: validGift().url,
      started_at: NOW_MS - 5000,
      baseline: null,
    });
    const reports = [];
    const observer = createGiftObserver({
      local,
      session,
      getAccount: () => "Alice",
      now: () => NOW_MS,
      report: (p) => reports.push(p),
    });
    const requestBody = JSON.stringify({
      calls: [{ name: "mailGetAll", args: {}, ident: "mail" }],
    });
    const responseText = JSON.stringify({
      results: [
        {
          ident: "mail",
          result: {
            response: {
              mail: [
                { id: "m1", type: "freebie", senderId: -306, ctime, reward: {} },
              ],
            },
          },
        },
      ],
    });
    observer.handleApiResponse(200, responseText, { method: "POST", body: requestBody });
    return reports;
  };
  assert.strictEqual(run(NOW_MS / 1000)[0].status, "claimed");
  assert.strictEqual(run(NOW_MS / 1000 - 60)[0].status, "already");
});

test("extractGiftObservation reads top-level error-only response", () => {
  const requestBody = JSON.stringify({
    calls: [{ name: "registration", args: { giftId: "G1" } }],
  });
  const obs = extractGiftObservation(
    JSON.stringify({ error: { name: "InvalidSession" } }),
    requestBody,
  );
  assert.ok(obs && obs.registration);
  assert.strictEqual(obs.registration.ok, false);
  assert.strictEqual(obs.registration.errorName, "InvalidSession");
});

test("extractGiftObservation trims registration error names", () => {
  const requestBody = JSON.stringify({
    calls: [{ name: "registration", args: { giftId: "G1" } }],
  });
  for (const [error, expected] of [
    ["  Boom  ", "Boom"],
    [{ name: "  Boom  " }, "Boom"],
    [{ name: "   " }, "registration error"],
  ]) {
    const obs = extractGiftObservation(
      JSON.stringify({ result: { error } }),
      requestBody,
    );
    assert.ok(obs && obs.registration);
    assert.strictEqual(obs.registration.ok, false);
    assert.strictEqual(obs.registration.errorName, expected);
  }
});

test("extractGiftObservation treats nameless registration errors as failures", () => {
  const requestBody = JSON.stringify({
    calls: [{ name: "registration", args: { giftId: "G1" } }],
  });
  for (const error of [{ message: "denied" }, {}]) {
    const wrapped = JSON.stringify({ result: { error } });
    const wrappedObs = extractGiftObservation(wrapped, requestBody);
    assert.ok(wrappedObs && wrappedObs.registration);
    assert.strictEqual(wrappedObs.registration.ok, false);
    assert.strictEqual(
      wrappedObs.registration.errorName,
      "registration error",
    );

    const listed = JSON.stringify({ results: [{ error }] });
    const listedObs = extractGiftObservation(listed, requestBody);
    assert.ok(listedObs && listedObs.registration);
    assert.strictEqual(listedObs.registration.ok, false);
    assert.strictEqual(
      listedObs.registration.errorName,
      "registration error",
    );
  }
});
