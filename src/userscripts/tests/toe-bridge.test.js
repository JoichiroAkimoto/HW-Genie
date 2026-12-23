// Regression tests for the ToE bridge engine gate (toe-bridge.ts).
//
// Background: frames without the game engine (e.g. the top window while the
// game lives in a cross-origin iframe) must never claim jobs. Previously the
// top window claimed first and submitted a dummy loss, consuming the job
// before the engine frame could compute the real result — which made it look
// like the Titan Arena screen had to be open.
import { test } from "node:test";
import assert from "node:assert";
import { readFileSync } from "node:fs";
import { RELOAD_PENDING_KEY, TOE_DIAG_KEY, TOE_ENABLED, __resetBridgeForTests, __setToeEnabledForTests, battleConfigFor, capturedClassNames, ensureEngineBridge, formatLiveDiag, getF, getFn, getProtoFn, hasBattleEngine, hasLocalEngine, installToeBridge, observeRegistration, realmDiag, resolveSignalKey, resolveToeModel, safeGameOf, storeCapturedClass, submitResult, submitWithRetry, tick, toeDataReady, waitForRival, waitForToeModel } from "../toe-bridge.ts";

const FULL_ENGINE = {
  BattlePresets: function () {},
  BattleInstantPlay: function () {},
  DataStorage: {},
};

test("TOE_ENABLED defaults to false in normal source (DEV-only separation)", () => {
  // Assert the shipped source text directly so this holds regardless of
  // module state or test execution order.
  const srcUrl = new URL("../toe-bridge.ts", import.meta.url);
  const src = readFileSync(srcUrl, "utf8");
  assert.ok(
    src.includes('const TOE_VARIANT: string = "__TOE_VARIANT_NORMAL__"'),
    "normal source must ship with the NORMAL sentinel",
  );
  // The live module binding agrees once no test has flipped it; the reset
  // helper also restores this shipped default.
  __resetBridgeForTests();
  assert.strictEqual(TOE_ENABLED, false);
});

test("disabled build installs no traps and starts no polling", () => {
  __setToeEnabledForTests(false);
  const prevWindow = globalThis.window;
  const origSetInterval = globalThis.setInterval;
  const origSetTimeout = globalThis.setTimeout;
  let timersStarted = 0;
  globalThis.window = {};
  globalThis.setInterval = (...args) => {
    timersStarted += 1;
    return origSetInterval(...args);
  };
  globalThis.setTimeout = (...args) => {
    timersStarted += 1;
    return origSetTimeout(...args);
  };
  try {
    ensureEngineBridge();
    const holder = {};
    holder["game.battle.controller.thread.BattlePresets"] = function () {};
    assert.deepStrictEqual(capturedClassNames(), []);
    // No polling, no timers: returns a bare stop handle.
    const stop = installToeBridge({ authServerUrl: "http://localhost:9" });
    assert.strictEqual(typeof stop, "function");
    assert.strictEqual(timersStarted, 0, "disabled build must start no timers");
    // No Object.prototype trap was installed either.
    const desc = Object.getOwnPropertyDescriptor(
      Object.prototype,
      "game.battle.controller.thread.BattlePresets",
    );
    assert.ok(!desc || (desc.set === undefined && desc.get === undefined));
    stop();
  } finally {
    globalThis.setInterval = origSetInterval;
    globalThis.setTimeout = origSetTimeout;
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
    __resetBridgeForTests(); // restores shipped default for the rest
  }
});

test("nullish or empty game objects have no engine", () => {
  assert.strictEqual(hasBattleEngine(null), false);
  assert.strictEqual(hasBattleEngine(undefined), false);
  assert.strictEqual(hasBattleEngine({}), false);
});

test("missing BattlePresets means no engine", () => {
  const { BattlePresets, ...rest } = FULL_ENGINE;
  assert.strictEqual(hasBattleEngine(rest), false);
});

test("missing BattleInstantPlay means no engine", () => {
  const { BattleInstantPlay, ...rest } = FULL_ENGINE;
  assert.strictEqual(hasBattleEngine(rest), false);
});

test("missing DataStorage means no engine", () => {
  const { DataStorage, ...rest } = FULL_ENGINE;
  assert.strictEqual(hasBattleEngine(rest), false);
});

test("full engine object is detected", () => {
  assert.strictEqual(hasBattleEngine(FULL_ENGINE), true);
});

test("hasLocalEngine is false with no game window (bare node env)", () => {
  __resetBridgeForTests();
  // No window/document globals here, so no candidate can carry an engine.
  assert.strictEqual(hasLocalEngine(), false);
});

test("tick performs zero fetch when no local engine", async () => {
  __resetBridgeForTests();
  const calls = [];
  const origFetch = globalThis.fetch;
  globalThis.fetch = async (...args) => {
    calls.push(args);
    throw new Error("tick must not fetch without an engine");
  };
  try {
    await tick("", "http://127.0.0.1:1");
  } finally {
    if (origFetch === undefined) delete globalThis.fetch;
    else globalThis.fetch = origFetch;
  }
  assert.strictEqual(calls.length, 0);
});

test("safeGameOf returns Game or the object itself without throwing", () => {
  const game = { id: 1 };
  assert.strictEqual(safeGameOf({ Game: game }), game);
  assert.deepStrictEqual(safeGameOf({}), {});
  assert.strictEqual(safeGameOf(null), null);
  assert.strictEqual(safeGameOf(undefined), undefined);
});

test("getF resolves minified key via __properties__", () => {
  const cls = { prototype: { __properties__: { a1: "get_result", b2: "other" } } };
  assert.strictEqual(getF(cls, "get_result"), "a1");
  assert.throws(() => getF(cls, "missing"), /not found/);
});

test("getFn/getProtoFn resolve by ordinal", () => {
  assert.strictEqual(getFn({ x: 1, y: 2 }, 1), "y");
  assert.strictEqual(getProtoFn({ prototype: { p: 1, q: 2 } }, 0), "p");
});

test("getFn/getProtoFn throw on out-of-range ordinals like the Python engine", () => {
  assert.throws(
    () => getFn({ x: 1, y: 2 }, 5),
    /Ordinal 5 out of range in Haxe class keys/,
  );
  assert.throws(
    () => getProtoFn({ prototype: { p: 1, q: 2 } }, 5),
    /Ordinal 5 out of range in Haxe prototype keys/,
  );
});

const signalLike = () => ({ add: () => {}, dispatch: () => {} });
// Real game shape (signals.Signal1): ``add`` inherited from signals.Base and a
// ``subscribe`` method; its dispatch method is minified per build (no literal
// ``dispatch``), which used to make every job a dummy.
const haxeSignalLike = () => ({ add: () => {}, subscribe: () => {}, S: () => {} });

test("resolveSignalKey prefers the pinned ordinal", () => {
  const keys = Array.from({ length: 11 }, (_, i) => `k${i}`);
  const proto = Object.fromEntries(keys.map((k) => [k, k]));
  const instance = Object.fromEntries(keys.map((k) => [k, signalLike()]));
  const spec = resolveSignalKey(instance, { prototype: proto }, 10);
  assert.deepStrictEqual(spec, { key: "k10", index: 10 });
});

test("resolveSignalKey accepts the Haxe signals.Signal1 shape", () => {
  const keys = Array.from({ length: 11 }, (_, i) => `k${i}`);
  const proto = Object.fromEntries(keys.map((k) => [k, k]));
  const instance = Object.fromEntries(keys.map((k) => [k, haxeSignalLike()]));
  assert.deepStrictEqual(resolveSignalKey(instance, { prototype: proto }, 10), {
    key: "k10",
    index: 10,
  });
  // Drift fallback must also recognize the shape (no literal ``dispatch``).
  const drifted = { a: 0, sig: haxeSignalLike() };
  assert.deepStrictEqual(resolveSignalKey(drifted, { prototype: { a: 1, sig: 2 } }, 10), {
    key: "sig",
    index: 1,
  });
});

test("resolveSignalKey falls back when the ordinal drifted", () => {
  // 2026-11-20 game update shifted the signal to a different index.
  const proto = { a: 1, b: 2, signal: 3 };
  const instance = { a: 0, b: 0, signal: signalLike() };
  const spec = resolveSignalKey(instance, { prototype: proto }, 10);
  assert.deepStrictEqual(spec, { key: "signal", index: 2 });
});

test("resolveSignalKey returns null when no signal is present", () => {
  const proto = { a: 1, b: 2 };
  assert.strictEqual(resolveSignalKey({ a: {}, b: {} }, { prototype: proto }, 10), null);
});

test("resolveSignalKey skips a pinned key that is not a signal", () => {
  // The pinned ordinal still lands on a field, but that field is a List-like
  // value (only ``add``): the scan must continue to a real later signal.
  const proto = { a: 1, b: 2, pinned: 3, signal: 4 };
  const instance = {
    a: { add: () => {} },
    b: 0,
    pinned: { add: () => {} },
    signal: signalLike(),
  };
  const spec = resolveSignalKey(instance, { prototype: proto }, 2);
  assert.deepStrictEqual(spec, { key: "signal", index: 3 });
});

test("resolveSignalKey ignores List-like fields with only add", () => {
  const proto = { a: 1, b: 2 };
  const instance = { a: { add: () => {} }, b: { add: () => {} } };
  assert.strictEqual(resolveSignalKey(instance, { prototype: proto }, 10), null);
});

test("resolveSignalKey finds a signal that is an own instance field", () => {
  const proto = { a: 1, b: 2 };
  const instance = { a: 0, b: 0, ownSignal: signalLike() };
  assert.deepStrictEqual(resolveSignalKey(instance, { prototype: proto }, 10), {
    key: "ownSignal",
    index: -1,
  });
});

test("battleConfigFor maps titan_arena to clan PvP (client TitanArenaBattleThread)", () => {
  // The game's own ToE thread uses get_titanClanPvp; get_titanPvpManual
  // progress is rejected as Invalid battle.
  assert.strictEqual(battleConfigFor("titan_arena"), "get_titanClanPvp");
  assert.strictEqual(battleConfigFor("titan_arena_wall"), "get_titanClanPvp");
  assert.strictEqual(battleConfigFor("mission"), "get_titanPvpManual");
});

test("safeGameOf swallows cross-origin access throws", () => {
  // A cross-origin WindowProxy throws DOMException on any property read.
  // readAccount maps every candidate through safeGameOf, so this must never
  // propagate (previously: `tick error: Permission denied...` every second
  // once the game iframe loaded).
  const evil = new Proxy(
    {},
    {
      get() {
        throw new Error("Permission denied to access property");
      },
    },
  );
  assert.strictEqual(safeGameOf(evil), undefined);
});

test("ensureEngineBridge is a safe no-op without a DOM", () => {
  __resetBridgeForTests();
  // bun/node env: no window global must not throw.
  assert.strictEqual(ensureEngineBridge(), undefined);
});

test("ensureEngineBridge captures class registration via traps", () => {
  __resetBridgeForTests();
  __setToeEnabledForTests(true);
  const prevWindow = globalThis.window;
  const props = [
    "game.battle.controller.thread.BattlePresets",
    "game.battle.controller.instant.BattleInstantPlay",
    "game.battle.controller.instant.MultiBattleInstantReplay",
    "game.battle.controller.MultiBattleResult",
    "game.data.storage.DataStorage",
    "game.data.storage.battle.BattleConfigStorage",
  ];
  globalThis.window = {};
  try {
    ensureEngineBridge();
    function FakePresets() {}
    const holder = {};
    // Simulate the Haxe bundle registering the class on some object.
    holder["game.battle.controller.thread.BattlePresets"] = FakePresets;
    // The ref lands in our own store. window.Game is left untouched
    // (no global created — other scripts' feature detection unaffected).
    assert.ok(capturedClassNames().includes("BattlePresets"));
    assert.strictEqual(globalThis.window.Game, undefined);
    // Game keeps working: the holder carries a plain own data property,
    // exactly as if no trap had ever existed (Goodwin-safe: enumeration,
    // wrapping assignments and re-reads all behave natively).
    assert.strictEqual(holder["game.battle.controller.thread.BattlePresets"], FakePresets);
    assert.ok(Object.keys(holder).includes("game.battle.controller.thread.BattlePresets"));
    assert.ok(!Object.keys(holder).some((k) => k.endsWith("_")));
  } finally {
    for (const p of props) {
      try {
        delete Object.prototype[p];
      } catch {}
    }
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
  }
});

test("realmDiag reports without throwing in bare env", () => {
  __resetBridgeForTests();
  const line = realmDiag();
  assert.match(line, /trapsOwned=\d+ captured=\d+ engine=false/);
});

test("trap capture feeds capturedClassNames (no window.Game needed)", () => {
  __resetBridgeForTests();
  __setToeEnabledForTests(true);
  const prevWindow = globalThis.window;
  // Frozen window: gameBridge() cannot attach Game, but the trap's own
  // capturedClasses store must still receive the class.
  globalThis.window = Object.freeze({});
  const props = [
    "game.battle.controller.thread.BattlePresets",
    "game.battle.controller.instant.BattleInstantPlay",
    "game.data.storage.DataStorage",
  ];
  try {
    ensureEngineBridge();
    function FakePresets() {}
    const holder = {};
    holder["game.battle.controller.thread.BattlePresets"] = FakePresets;
    assert.ok(capturedClassNames().includes("BattlePresets"));
    assert.strictEqual(holder["game.battle.controller.thread.BattlePresets"], FakePresets);
  } finally {
    for (const p of props) {
      try {
        delete Object.prototype[p];
      } catch {}
    }
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
  }
});

test("traps stay installed for the session (HWH parity)", () => {
  // Removing traps mid-boot stalls game loading at 1-2%: the runtime may
  // resolve classes via these paths lazily. Like HWH, traps persist.
  __resetBridgeForTests();
  __setToeEnabledForTests(true);
  const prevWindow = globalThis.window;
  const props = [
    "game.battle.controller.thread.BattlePresets",
    "game.battle.controller.instant.BattleInstantPlay",
    "game.battle.controller.instant.MultiBattleInstantReplay",
    "game.battle.controller.MultiBattleResult",
    "game.data.storage.DataStorage",
    "game.data.storage.battle.BattleConfigStorage",
  ];
  globalThis.window = {};
  try {
    ensureEngineBridge();
    const holder = {};
    for (const p of props) {
      holder[p] = function () {};
    }
    for (const p of props) {
      const d = Object.getOwnPropertyDescriptor(Object.prototype, p);
      assert.ok(d && typeof d.set === "function", `${p} trap persists`);
    }
    // Values are plain own data properties; no ghost keys leak anywhere.
    assert.strictEqual(typeof holder[props[0]], "function");
    assert.ok(!Object.keys(holder).some((k) => k.endsWith("_")));
  } finally {
    for (const p of props) {
      try {
        delete Object.prototype[p];
      } catch {}
    }
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
  }
});

test("non-function BattlePresets never passes the engine gate", () => {
  __resetBridgeForTests();
  __setToeEnabledForTests(true);
  const prevWindow = globalThis.window;
  globalThis.window = {};
  try {
    ensureEngineBridge();
    const holder = {};
    // Pollute captures with non-callable classes (trap self-capture bug).
    holder["game.battle.controller.thread.BattlePresets"] = { notAFunction: true };
    holder["game.battle.controller.instant.BattleInstantPlay"] = { notAFunction: true };
    holder["game.data.storage.DataStorage"] = {};
    assert.strictEqual(hasBattleEngine({ BattlePresets: {}, BattleInstantPlay: {}, DataStorage: {} }), false);
    assert.strictEqual(hasLocalEngine(), false);
  } finally {
    for (const p of [
      "game.battle.controller.thread.BattlePresets",
      "game.battle.controller.instant.BattleInstantPlay",
      "game.data.storage.DataStorage",
    ]) {
      try { delete Object.prototype[p]; } catch {}
    }
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
    __resetBridgeForTests();
  }
});

test("double ensureEngineBridge does not mis-log owned traps", () => {
  __resetBridgeForTests();
  __setToeEnabledForTests(true);
  const prevWindow = globalThis.window;
  globalThis.window = {};
  const logs = [];
  const origLog = console.log;
  console.log = (...a) => { logs.push(a.join(" ")); };
  try {
    ensureEngineBridge();
    ensureEngineBridge();
    assert.ok(!logs.some((l) => l.includes("already owned")), `no owned log on re-install, got: ${logs}`);
  } finally {
    console.log = origLog;
    for (const p of [
      "game.battle.controller.thread.BattlePresets",
      "game.battle.controller.instant.BattleInstantPlay",
      "game.battle.controller.instant.MultiBattleInstantReplay",
      "game.battle.controller.MultiBattleResult",
      "game.data.storage.DataStorage",
      "game.data.storage.battle.BattleConfigStorage",
    ]) {
      try { delete Object.prototype[p]; } catch {}
    }
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
    __resetBridgeForTests();
  }
});

test("submitWithRetry retries once after failure", async () => {
  let calls = 0;
  const origFetch = globalThis.fetch;
  globalThis.fetch = async () => {
    calls += 1;
    if (calls === 1) return { ok: false, status: 404 };
    return { ok: true, status: 200 };
  };
  try {
    const ok = await submitWithRetry("jid", "acc", { progress: [], result: { win: true, stars: 3 } }, "http://127.0.0.1:1");
    assert.strictEqual(ok, true);
    assert.strictEqual(calls, 2);
  } finally {
    if (origFetch === undefined) delete globalThis.fetch;
    else globalThis.fetch = origFetch;
  }
});

test("submitWithRetry reports failure after second miss", async () => {
  let calls = 0;
  const origFetch = globalThis.fetch;
  globalThis.fetch = async () => {
    calls += 1;
    return { ok: false, status: 404 };
  };
  try {
    const ok = await submitWithRetry("jid", "acc", { progress: [], result: { win: false, stars: 0 } }, "http://127.0.0.1:1");
    assert.strictEqual(ok, false);
    assert.strictEqual(calls, 2);
  } finally {
    if (origFetch === undefined) delete globalThis.fetch;
    else globalThis.fetch = origFetch;
  }
});

test("tick retries submit once on 404 (injected failing fetch)", async () => {
  __resetBridgeForTests();
  __setToeEnabledForTests(true);
  const prevWindow = globalThis.window;
  globalThis.window = { Game: { BattlePresets: function () {}, BattleInstantPlay: function () {}, DataStorage: {} } };
  const origFetch = globalThis.fetch;
  let submits = 0;
  globalThis.fetch = async (url, opts = {}) => {
    const u = String(url);
    if (u.includes("/toe/next")) {
      return { ok: true, status: 200, json: async () => ({ id: "j1", account: "", battle: { type: "titan_arena" } }) };
    }
    if (u.includes("/result")) {
      submits += 1;
      if (submits === 1) return { ok: false, status: 404 };
      return { ok: true, status: 200 };
    }
    return { ok: false, status: 404 };
  };
  try {
    await tick("", "http://127.0.0.1:1");
    assert.strictEqual(submits, 2);
  } finally {
    globalThis.fetch = origFetch;
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
    __resetBridgeForTests();
  }
});

test("tick computes a titan_arena battle with get_titanClanPvp and replay presets", async () => {
  __resetBridgeForTests();
  __setToeEnabledForTests(true);
  const prevWindow = globalThis.window;
  const origFetch = globalThis.fetch;
  const origSetTimeout = globalThis.setTimeout;
  // Capture (and clear) real timers so the 10s compute safety timeout does not
  // keep the test process alive after the promise resolved.
  const timers = [];

  // --- Fake Haxe engine (the exact client shapes the bridge resolves) ---
  // BattleConfigStorage: minified -> original getter name map.
  function BattleConfigStorage() {}
  BattleConfigStorage.prototype.__properties__ = {
    X: "get_titanClanPvp",
    Y: "get_titanPvpManual",
  };

  // DataStorage: ordinal 25 (``Object.keys(ds)[25]``) resolves to the store.
  const resolvedGetters = [];
  const config = { configId: "titan_clan_pvp" };
  const store = {
    X: () => {
      resolvedGetters.push("get_titanClanPvp");
      return config;
    },
    Y: () => {
      resolvedGetters.push("get_titanPvpManual");
      return config;
    },
  };
  const dataStorage = {};
  for (let i = 0; i < 25; i += 1) dataStorage[`k${i}`] = {};
  dataStorage.store = store;

  // BattlePresets: ordinary function capturing the constructor arguments.
  const presetsArgs = [];
  function BattlePresets(...args) {
    presetsArgs.push(args);
  }

  // BattleInstantPlay: completion signal as an own instance field (the scan
  // path, so the pinned ordinal 10 stays absent), ``get_result`` via
  // __properties__.
  function BattleInstantPlay() {
    this.sigCallbacks = [];
    this.sig = {
      add: (cb) => {
        this.sigCallbacks.push(cb);
      },
      dispatch: () => {},
    };
  }
  BattleInstantPlay.prototype.__properties__ = { a: "get_result" };
  BattleInstantPlay.prototype.start = function () {
    const progress = [
      { attackers: { heroes: { "1": { hp: 100 } } }, defenders: { heroes: {} } },
    ];
    const result = { win: true, stars: 3 };
    const battleInstant = {
      a: () => ({
        p: () => progress,
        r: () => result,
      }),
    };
    for (const cb of this.sigCallbacks) cb(battleInstant);
  };

  function MultiBattleResult() {}
  MultiBattleResult.prototype.__properties__ = {
    p: "get_progress",
    r: "get_result",
  };

  globalThis.window = {
    Game: {
      BattlePresets,
      BattleInstantPlay,
      DataStorage: dataStorage,
      BattleConfigStorage,
      MultiBattleResult,
    },
  };

  let submittedBody = null;
  const submittedUrls = [];
  globalThis.fetch = async (url, opts = {}) => {
    const u = String(url);
    if (u.includes("/toe/next")) {
      return {
        ok: true,
        status: 200,
        json: async () => ({ id: "job1", account: "", battle: { type: "titan_arena" } }),
      };
    }
    if (u.includes("/result")) {
      submittedUrls.push(u);
      submittedBody = JSON.parse(String(opts.body ?? "{}"));
      return { ok: true, status: 200 };
    }
    return { ok: false, status: 404 };
  };
  globalThis.setTimeout = (fn, ms, ...rest) => {
    const id = origSetTimeout(fn, ms, ...rest);
    timers.push(id);
    return id;
  };
  try {
    await tick("", "http://127.0.0.1:1");
  } finally {
    for (const id of timers) clearTimeout(id);
    globalThis.setTimeout = origSetTimeout;
    globalThis.fetch = origFetch;
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
    __resetBridgeForTests();
  }

  // The config getter resolved to the clan-PvP getter, never PvP-manual.
  assert.deepStrictEqual(resolvedGetters, ["get_titanClanPvp"]);
  // Exact BattlePresets(isReplay, autoToggleable, autoOnStart, config, showBothTeams).
  // isReplay=false: offline sims cannot produce the effects.ultReseed
  // battleSeed_next proof, so the instant/skip path (no reseed session) is used.
  assert.strictEqual(presetsArgs.length, 1);
  assert.deepStrictEqual(presetsArgs[0], [false, false, true, config, false]);
  // The computed {progress, result} reached /toe/job/<id>/result.
  assert.strictEqual(submittedUrls.length, 1);
  assert.ok(submittedUrls[0].endsWith("/toe/job/job1/result"));
  assert.deepStrictEqual(submittedBody.result.progress, [
    { attackers: { heroes: { "1": { hp: 100 } } }, defenders: { heroes: {} } },
  ]);
  assert.deepStrictEqual(submittedBody.result.result, { win: true, stars: 3 });
});

test("tick honors job.configGetter override for Invasion hero battles", async () => {
  __resetBridgeForTests();
  __setToeEnabledForTests(true);
  const prevWindow = globalThis.window;
  const origFetch = globalThis.fetch;
  const origSetTimeout = globalThis.setTimeout;
  const timers = [];

  function BattleConfigStorage() {}
  BattleConfigStorage.prototype.__properties__ = {
    X: "get_invasionTitan",
    Y: "get_invasion",
  };

  const resolvedGetters = [];
  const config = { configId: "invasion_hero" };
  const store = {
    X: () => {
      resolvedGetters.push("get_invasionTitan");
      return config;
    },
    Y: () => {
      resolvedGetters.push("get_invasion");
      return config;
    },
  };
  const dataStorage = {};
  for (let i = 0; i < 30; i += 1) dataStorage[`k${i}`] = {};
  // Simulate Haxe DataStorage ordinal drift: the BattleConfigStorage instance
  // moved away from index 25. The bridge must find it via its __class__ link.
  store.__class__ = BattleConfigStorage;
  dataStorage.moved = store;

  const presetsArgs = [];
  function BattlePresets(...args) {
    presetsArgs.push(args);
  }

  function BattleInstantPlay() {
    this.sigCallbacks = [];
    this.sig = {
      add: (cb) => {
        this.sigCallbacks.push(cb);
      },
      dispatch: () => {},
    };
  }
  BattleInstantPlay.prototype.__properties__ = { a: "get_result" };
  BattleInstantPlay.prototype.start = function () {
    const progress = [
      { attackers: { heroes: { "1": { hp: 100 } } }, defenders: { heroes: {} } },
    ];
    const result = { win: true, stars: 3, serverVersion: 308 };
    const battleInstant = {
      a: () => ({
        p: () => progress,
        r: () => result,
      }),
    };
    for (const cb of this.sigCallbacks) cb(battleInstant);
  };

  function MultiBattleResult() {}
  MultiBattleResult.prototype.__properties__ = {
    p: "get_progress",
    r: "get_result",
  };

  globalThis.window = {
    Game: {
      BattlePresets,
      BattleInstantPlay,
      DataStorage: dataStorage,
      BattleConfigStorage,
      MultiBattleResult,
    },
  };

  let submittedBody = null;
  globalThis.fetch = async (url, opts = {}) => {
    const u = String(url);
    if (u.includes("/toe/next")) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          id: "inv1",
          account: "",
          battle: {
            type: "invasion_boss_2623",
            effects: { battleConfig: "invasion_titan" },
          },
          configGetter: "get_invasion",
        }),
      };
    }
    if (u.includes("/result")) {
      submittedBody = JSON.parse(String(opts.body ?? "{}"));
      return { ok: true, status: 200 };
    }
    return { ok: false, status: 404 };
  };
  globalThis.setTimeout = (fn, ms, ...rest) => {
    const id = origSetTimeout(fn, ms, ...rest);
    timers.push(id);
    return id;
  };
  try {
    await tick("", "http://127.0.0.1:1");
  } finally {
    for (const id of timers) clearTimeout(id);
    globalThis.setTimeout = origSetTimeout;
    globalThis.fetch = origFetch;
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
    __resetBridgeForTests();
  }

  assert.deepStrictEqual(resolvedGetters, ["get_invasion"]);
  assert.strictEqual(presetsArgs.length, 1);
  assert.deepStrictEqual(presetsArgs[0], [false, false, true, config, false]);
  assert.deepStrictEqual(submittedBody.result.result, {
    win: true,
    stars: 3,
    serverVersion: 308,
  });
});

test("tick falls back to scanning any object with the config getter when __class__ is absent", async () => {
  __resetBridgeForTests();
  __setToeEnabledForTests(true);
  const prevWindow = globalThis.window;
  const origFetch = globalThis.fetch;
  const origSetTimeout = globalThis.setTimeout;
  const timers = [];

  function BattleConfigStorage() {}
  BattleConfigStorage.prototype.__properties__ = { Y: "get_invasion" };
  const resolvedGetters = [];
  const config = { configId: "invasion_fallback" };
  const store = {
    Y: () => {
      resolvedGetters.push("get_invasion");
      return config;
    },
  };
  // Fewer than 26 DataStorage keys and no __class__ link: the second fallback
  // must select any object exposing the requested getter function.
  const dataStorage = { a: {}, b: {}, moved: store };

  const presetsArgs = [];
  function BattlePresets(...args) {
    presetsArgs.push(args);
  }
  function BattleInstantPlay() {
    this.sigCallbacks = [];
    this.sig = {
      add: (cb) => this.sigCallbacks.push(cb),
      dispatch: () => {},
    };
  }
  BattleInstantPlay.prototype.__properties__ = { a: "get_result" };
  BattleInstantPlay.prototype.start = function () {
    const progress = [
      { attackers: { heroes: { "1": { hp: 100 } } }, defenders: { heroes: {} } },
    ];
    const result = { win: true, stars: 3, serverVersion: 308 };
    const battleInstant = { a: () => ({ p: () => progress, r: () => result }) };
    for (const cb of this.sigCallbacks) cb(battleInstant);
  };
  function MultiBattleResult() {}
  MultiBattleResult.prototype.__properties__ = { p: "get_progress", r: "get_result" };

  globalThis.window = {
    Game: {
      BattlePresets,
      BattleInstantPlay,
      DataStorage: dataStorage,
      BattleConfigStorage,
      MultiBattleResult,
    },
  };
  let submittedBody = null;
  globalThis.fetch = async (url, opts = {}) => {
    const u = String(url);
    if (u.includes("/toe/next")) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          id: "inv-fallback",
          account: "",
          battle: { type: "invasion_boss_2623" },
          configGetter: "get_invasion",
        }),
      };
    }
    if (u.includes("/result")) {
      submittedBody = JSON.parse(String(opts.body ?? "{}"));
      return { ok: true, status: 200 };
    }
    return { ok: false, status: 404 };
  };
  globalThis.setTimeout = (fn, ms, ...rest) => {
    const id = origSetTimeout(fn, ms, ...rest);
    timers.push(id);
    return id;
  };
  try {
    await tick("", "http://127.0.0.1:1");
  } finally {
    for (const id of timers) clearTimeout(id);
    globalThis.setTimeout = origSetTimeout;
    globalThis.fetch = origFetch;
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
    __resetBridgeForTests();
  }

  assert.deepStrictEqual(resolvedGetters, ["get_invasion"]);
  assert.strictEqual(presetsArgs.length, 1);
  assert.deepStrictEqual(presetsArgs[0], [false, false, true, config, false]);
  assert.deepStrictEqual(submittedBody.result.result, {
    win: true,
    stars: 3,
    serverVersion: 308,
  });
});

test("tick falls back to account-less /toe/next on 204 and computes another account's sim job", async () => {
  __resetBridgeForTests();
  __setToeEnabledForTests(true);
  const prevWindow = globalThis.window;
  const origFetch = globalThis.fetch;
  const origSetTimeout = globalThis.setTimeout;
  const timers = [];

  function BattleConfigStorage() {}
  BattleConfigStorage.prototype.__properties__ = { Y: "get_invasion" };
  const config = { configId: "fallback_multi" };
  const store = { __class__: BattleConfigStorage, Y: () => config };
  const dataStorage = { moved: store };

  function BattlePresets() {}
  function BattleInstantPlay() {
    this.sigCallbacks = [];
    this.sig = { add: (cb) => this.sigCallbacks.push(cb), dispatch: () => {} };
  }
  BattleInstantPlay.prototype.__properties__ = { a: "get_result" };
  BattleInstantPlay.prototype.start = function () {
    const progress = [
      { attackers: { heroes: { "1": { hp: 100 } } }, defenders: { heroes: {} } },
    ];
    const result = { win: true, stars: 3 };
    const battleInstant = { a: () => ({ p: () => progress, r: () => result }) };
    for (const cb of this.sigCallbacks) cb(battleInstant);
  };
  function MultiBattleResult() {}
  MultiBattleResult.prototype.__properties__ = { p: "get_progress", r: "get_result" };

  globalThis.window = {
    Game: {
      BattlePresets,
      BattleInstantPlay,
      DataStorage: dataStorage,
      BattleConfigStorage,
      MultiBattleResult,
    },
  };

  const pollUrls = [];
  let submittedBody = null;
  globalThis.fetch = async (url, opts = {}) => {
    const u = String(url);
    if (u.includes("/toe/next")) {
      pollUrls.push(u);
      if (u.includes("account=Alice")) {
        return { ok: false, status: 204 };
      }
      return {
        ok: true,
        status: 200,
        json: async () => ({
          id: "bob-sim",
          account: "Bob",
          battle: { type: "invasion_boss_2623" },
          configGetter: "get_invasion",
        }),
      };
    }
    if (u.includes("/result")) {
      submittedBody = JSON.parse(String(opts.body ?? "{}"));
      return { ok: true, status: 200 };
    }
    return { ok: false, status: 404 };
  };
  globalThis.setTimeout = (fn, ms, ...rest) => {
    const id = origSetTimeout(fn, ms, ...rest);
    timers.push(id);
    return id;
  };
  try {
    await tick("Alice", "http://127.0.0.1:1");
  } finally {
    for (const id of timers) clearTimeout(id);
    globalThis.setTimeout = origSetTimeout;
    globalThis.fetch = origFetch;
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
    __resetBridgeForTests();
  }

  assert.deepStrictEqual(pollUrls, [
    "http://127.0.0.1:1/toe/next?account=Alice",
    "http://127.0.0.1:1/toe/next",
  ]);
  assert.ok(submittedBody);
  assert.deepStrictEqual(submittedBody.result.result, { win: true, stars: 3 });
});

test("installToeBridge exposes the DEV debug handle only in dev builds", () => {
  const prevWindow = globalThis.window;
  const origSetInterval = globalThis.setInterval;
  globalThis.setInterval = () => 1;
  try {
    __resetBridgeForTests();
    globalThis.window = { Game: { BattlePresets: function () {}, BattleInstantPlay: function () {}, DataStorage: {} } };
    // Normal build: TOE_ENABLED is false, so no handle is installed.
    __setToeEnabledForTests(false);
    let stop = installToeBridge({ authServerUrl: "http://127.0.0.1:1" });
    assert.strictEqual(globalThis.window.__hwGenieToe, undefined);
    stop();

    // Dev build: the eval-driven debug handle is installed.
    __setToeEnabledForTests(true);
    stop = installToeBridge({ authServerUrl: "http://127.0.0.1:1" });
    const handle = globalThis.window.__hwGenieToe;
    assert.ok(handle);
    assert.strictEqual(typeof handle.captured, "function");
    assert.strictEqual(typeof handle.capturedNames, "function");
    assert.strictEqual(typeof handle.compute, "function");
    assert.deepStrictEqual(handle.captured(), {});
    stop();
  } finally {
    globalThis.setInterval = origSetInterval;
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
    __resetBridgeForTests();
  }
});

test("storeCapturedClass upgrades stale refs", () => {
  __resetBridgeForTests();
  function F1() {}
  function F2() {}
  assert.strictEqual(storeCapturedClass("BattlePresets", F1), true);
  assert.strictEqual(storeCapturedClass("BattlePresets", F1), false);
  assert.strictEqual(storeCapturedClass("BattlePresets", F2), true);
  assert.ok(capturedClassNames().includes("BattlePresets"));
});

test("foreign traps are chained, not skipped", () => {
  __resetBridgeForTests();
  __setToeEnabledForTests(true);
  const prevWindow = globalThis.window;
  const prop = "game.battle.controller.thread.BattlePresets";
  const foreignSeen = [];
  globalThis.window = {};
  try {
    Object.defineProperty(Object.prototype, prop, {
      configurable: true,
      set(v) {
        foreignSeen.push(v);
      },
      get() {
        return undefined;
      },
    });
    ensureEngineBridge();
    function F() {}
    const holder = {};
    holder[prop] = F;
    // Foreign trap still observed the registration (call-through first).
    assert.deepStrictEqual(foreignSeen, [F]);
    // And we captured it too.
    assert.ok(capturedClassNames().includes("BattlePresets"));
    // Holder carries a plain own prop (transparent for later wrappers).
    assert.strictEqual(holder[prop], F);
  } finally {
    try {
      delete Object.prototype[prop];
    } catch {}
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
  }
});

test("re-registration on a fresh holder upgrades the ref", () => {
  __resetBridgeForTests();
  __setToeEnabledForTests(true);
  const prevWindow = globalThis.window;
  const prop = "game.battle.controller.thread.BattlePresets";
  globalThis.window = {};
  try {
    ensureEngineBridge();
    function F1() {}
    function F2() {}
    ({})[prop] = F1;
    assert.ok(capturedClassNames().includes("BattlePresets"));
    ({})[prop] = F2;
    // captured store drives compute; window.Game stays untouched.
    assert.strictEqual(globalThis.window.Game, undefined);
    // Value identity: F2 is stored (upgrade happened), re-storing is a no-op.
    assert.strictEqual(storeCapturedClass("BattlePresets", F2), false);
  } finally {
    try {
      delete Object.prototype[prop];
    } catch {}
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
  }
});

test("Goodwin-first: chained foreign trap keeps both sides working", () => {
  __resetBridgeForTests();
  __setToeEnabledForTests(true);
  const prevWindow = globalThis.window;
  const prop = "game.battle.controller.thread.BattlePresets";
  globalThis.window = {};
  const foreignSeen = [];
  try {
    // Goodwin-style foreign trap installed before us.
    Object.defineProperty(Object.prototype, prop, {
      configurable: true,
      set(v) {
        foreignSeen.push(v);
      },
      get() {
        return undefined;
      },
    });
    ensureEngineBridge();
    function F() {}
    const holder = {};
    holder[prop] = F;
    // Foreign observer still fired (call-through first).
    assert.deepStrictEqual(foreignSeen, [F]);
    // We captured too, and the holder looks native.
    assert.ok(capturedClassNames().includes("BattlePresets"));
    assert.strictEqual(holder[prop], F);
    assert.ok(!("Game" in globalThis.window));
  } finally {
    try {
      delete Object.prototype[prop];
    } catch {}
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
  }
});

test("Goodwin-second overwrite keeps working after our capture", () => {
  __resetBridgeForTests();
  __setToeEnabledForTests(true);
  const prevWindow = globalThis.window;
  const prop = "game.battle.controller.thread.BattlePresets";
  globalThis.window = {};
  try {
    ensureEngineBridge();
    function F1() {}
    const h1 = {};
    h1[prop] = F1;
    // Goodwin overwrites our trap with its own wrapper later.
    function F2() {}
    Object.defineProperty(Object.prototype, prop, {
      configurable: true,
      set(v) {
        this[prop + "_gw"] = v;
      },
      get() {
        return this[prop + "_gw"];
      },
    });
    const h2 = {};
    h2[prop] = F2;
    // Goodwin's path works natively on the fresh holder.
    assert.strictEqual(h2[prop], F2);
    // Upgrade mechanics on the live store: F2 replaces F1, repeat is a no-op.
    assert.strictEqual(storeCapturedClass("BattlePresets", F2), true);
    assert.strictEqual(storeCapturedClass("BattlePresets", F2), false);
  } finally {
    try {
      delete Object.prototype[prop];
    } catch {}
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
  }
});

test("delete-after-capture reads as undefined (transparent)", () => {
  __resetBridgeForTests();
  __setToeEnabledForTests(true);
  const prevWindow = globalThis.window;
  const prop = "game.battle.controller.thread.BattlePresets";
  globalThis.window = {};
  try {
    ensureEngineBridge();
    function F() {}
    const holder = {};
    holder[prop] = F;
    assert.strictEqual(holder[prop], F);
    delete holder[prop];
    // Without the materialized-holder guard this would return the stale
    // ghost value; transparent behavior is undefined.
    assert.strictEqual(holder[prop], undefined);
    assert.ok(!Object.keys(holder).some((k) => k.endsWith("_")));
  } finally {
    try {
      delete Object.prototype[prop];
    } catch {}
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
  }
});

test("frozen holder still served via ghost fallback", () => {
  __resetBridgeForTests();
  __setToeEnabledForTests(true);
  const prevWindow = globalThis.window;
  const prop = "game.battle.controller.thread.BattlePresets";
  globalThis.window = {};
  try {
    ensureEngineBridge();
    function F() {}
    const holder = Object.freeze({});
    // defineProperty on frozen holder throws -> ghost fallback path.
    observeRegistration("BattlePresets", prop, F, holder);
    assert.ok(capturedClassNames().includes("BattlePresets"));
  } finally {
    try {
      delete Object.prototype[prop];
    } catch {}
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
  }
});

test("tick drains up to maxJobs queued jobs in one pass", async () => {
  __resetBridgeForTests();
  __setToeEnabledForTests(true);
  const prevWindow = globalThis.window;
  globalThis.window = { Game: { BattlePresets: function () {}, BattleInstantPlay: function () {}, DataStorage: {} } };
  const origFetch = globalThis.fetch;
  let claims = 0;
  let submits = 0;
  globalThis.fetch = async (url) => {
    const u = String(url);
    if (u.includes("/toe/next")) {
      claims += 1;
      // Three queued jobs: the cap must stop the drain before the third.
      if (claims > 3) return { ok: false, status: 204 };
      return {
        ok: true,
        status: 200,
        json: async () => ({ id: `j${claims}`, account: "", battle: { type: "titan_arena" } }),
      };
    }
    if (u.includes("/result")) {
      submits += 1;
      return { ok: true, status: 200 };
    }
    return { ok: false, status: 404 };
  };
  try {
    await tick("", "http://127.0.0.1:1", 2);
    // Two jobs claimed and submitted; the third is left for the next tick.
    assert.strictEqual(claims, 2);
    assert.strictEqual(submits, 2);
  } finally {
    globalThis.fetch = origFetch;
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
    __resetBridgeForTests();
  }
});

test("tick stops draining when shouldStop turns true", async () => {
  __resetBridgeForTests();
  __setToeEnabledForTests(true);
  const prevWindow = globalThis.window;
  globalThis.window = { Game: { BattlePresets: function () {}, BattleInstantPlay: function () {}, DataStorage: {} } };
  const origFetch = globalThis.fetch;
  let claims = 0;
  let submits = 0;
  let submittedBody = null;
  globalThis.fetch = async (url, opts = {}) => {
    const u = String(url);
    if (u.includes("/toe/next")) {
      claims += 1;
      return {
        ok: true,
        status: 200,
        json: async () => ({ id: `j${claims}`, account: "", battle: { type: "titan_arena" } }),
      };
    }
    if (u.includes("/result")) {
      submits += 1;
      submittedBody = JSON.parse(String(opts.body ?? "{}"));
      return { ok: true, status: 200 };
    }
    return { ok: false, status: 404 };
  };
  try {
    let checks = 0;
    // False at the top of the first drain iteration, true afterwards:
    // stop() must interrupt an in-flight drain.
    const shouldStop = () => {
      checks += 1;
      return checks > 1;
    };
    await tick("", "http://127.0.0.1:1", 3, shouldStop);
    assert.strictEqual(claims, 1);
    assert.strictEqual(submits, 1);
    // The dummy payload carries the failing stage for CLI diagnostics.
    assert.match(submittedBody.result.error, /config getter resolution failed/);
  } finally {
    globalThis.fetch = origFetch;
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
    __resetBridgeForTests();
  }
});

test("installToeBridge serializes overlapping interval ticks", async () => {
  __resetBridgeForTests();
  __setToeEnabledForTests(true);
  const prevWindow = globalThis.window;
  const origFetch = globalThis.fetch;
  const origSetInterval = globalThis.setInterval;
  const origSetTimeout = globalThis.setTimeout;
  // Real timer captured before stubbing: used to flush the loop's microtasks.
  const realSetTimeout = globalThis.setTimeout;
  globalThis.window = { Game: { BattlePresets: function () {}, BattleInstantPlay: function () {}, DataStorage: {} } };
  let nextCalls = 0;
  let resolveNext;
  const pendingNext = new Promise((resolve) => {
    resolveNext = resolve;
  });
  globalThis.fetch = async (url) => {
    if (String(url).includes("/toe/next")) {
      nextCalls += 1;
      return pendingNext;
    }
    return { ok: false, status: 404 };
  };
  let tickCallback = null;
  globalThis.setInterval = (cb) => {
    tickCallback = cb;
    return 1;
  };
  globalThis.setTimeout = () => 0;
  let stop = null;
  try {
    stop = installToeBridge({ authServerUrl: "http://127.0.0.1:1" });
    // Two interval ticks before the first claim settles: the running guard
    // must stop the second from starting another /toe/next request.
    tickCallback();
    tickCallback();
    assert.strictEqual(nextCalls, 1);
    resolveNext({ ok: false, status: 204 });
    await pendingNext;
    await new Promise((resolve) => realSetTimeout(resolve, 0));
    assert.strictEqual(nextCalls, 1);
    // The guard released: a later tick polls again.
    tickCallback();
    await new Promise((resolve) => realSetTimeout(resolve, 0));
    assert.strictEqual(nextCalls, 2);
  } finally {
    if (stop) stop();
    globalThis.fetch = origFetch;
    globalThis.setInterval = origSetInterval;
    globalThis.setTimeout = origSetTimeout;
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
    __resetBridgeForTests();
  }
});

test("battleConfigFor maps PvP types and keeps ToE fallback", () => {
  assert.strictEqual(battleConfigFor("arena"), "get_pvp");
  assert.strictEqual(battleConfigFor("Arena"), "get_pvp");
  // Python's config_getter_for trims; the bridge must agree.
  assert.strictEqual(battleConfigFor(" Arena "), "get_pvp");
  assert.strictEqual(battleConfigFor("grand"), "get_pvp");
  assert.strictEqual(battleConfigFor("pvp"), "get_pvp");
  assert.strictEqual(battleConfigFor("clan_domination"), "get_pvp");
  assert.strictEqual(battleConfigFor("pvp_manual"), "get_pvpManual");
  assert.strictEqual(battleConfigFor("challenge"), "get_pvpManual");
  assert.strictEqual(battleConfigFor("TITAN_ARENA"), "get_titanClanPvp");
  assert.strictEqual(battleConfigFor("unknown"), "get_titanPvpManual");
  assert.strictEqual(battleConfigFor(""), "get_titanPvpManual");
  assert.strictEqual(battleConfigFor(null), "get_titanPvpManual");
  assert.strictEqual(battleConfigFor(undefined), "get_titanPvpManual");
});

test("battleConfigFor maps Invasion battles to the client's stall config", () => {
  // InvasionActionDescBoss uses get_invasionTitan for titan stalls and
  // get_invasion for hero stalls. Offline progress must use the same config.
  // Exact "invasion" matches Python's config_getter_for (Hero getter).
  assert.strictEqual(battleConfigFor("invasion"), "get_invasion");
  assert.strictEqual(
    battleConfigFor("invasion", { battleConfig: "invasion_titan" }),
    "get_invasionTitan",
  );
  assert.strictEqual(
    battleConfigFor("invasion", { battleConfig: "invasion" }),
    "get_invasion",
  );
  assert.strictEqual(battleConfigFor("invasion_boss_2758"), "get_invasionTitan");
  assert.strictEqual(
    battleConfigFor("invasion_boss_2758", { battleConfig: "invasion_titan" }),
    "get_invasionTitan",
  );
  assert.strictEqual(
    battleConfigFor("invasion_boss_2758", { battleConfig: "invasion" }),
    "get_invasion",
  );
  // effects.battleConfig takes precedence for any type string (Python parity).
  assert.strictEqual(
    battleConfigFor("arena", { battleConfig: "invasion" }),
    "get_invasion",
  );
  assert.strictEqual(
    battleConfigFor("titan_arena", { battleConfig: "invasion_titan" }),
    "get_invasionTitan",
  );
  assert.strictEqual(
    battleConfigFor(undefined, { battleConfig: "invasion_titan" }),
    "get_invasionTitan",
  );
});

test("battleConfigFor expands the Python battle-type aliases", () => {
  // Python's config_getter_for maps ga -> grand -> get_pvp and
  // toe -> titan_arena -> get_titanClanPvp; the bridge must agree so a
  // challenge replay is never simulated with the ToE config (or vice versa).
  assert.strictEqual(battleConfigFor("ga"), "get_pvp");
  assert.strictEqual(battleConfigFor("GA"), "get_pvp");
  assert.strictEqual(battleConfigFor("toe"), "get_titanClanPvp");
  assert.strictEqual(battleConfigFor(" ToE "), "get_titanClanPvp");
  // Unknown types still fall back to the ToE getter, never to get_pvp.
  assert.strictEqual(battleConfigFor("ga_wall"), "get_titanPvpManual");
});

test("battleConfigFor ignores Object.prototype members", () => {
  // An object-literal alias table would resolve these to functions and throw
  // on ``value.includes``; the Map keeps them ordinary unknown types.
  assert.strictEqual(battleConfigFor("toString"), "get_titanPvpManual");
  assert.strictEqual(battleConfigFor("constructor"), "get_titanPvpManual");
});
test("formatLiveDiag reports visibility, controller capture and Auto state", () => {
  const diag = formatLiveDiag({
    visibility: "hidden",
    visibilityAtStart: "visible",
    controllerCaptured: true,
    autoPatchInstalled: true,
    autoApplied: false,
    autoForced: true,
    battleStarted: true,
  });
  assert.match(diag, /vis=hidden\(start=visible\)/);
  assert.match(diag, /bc=1/);
  assert.match(diag, /patch=1/);
  assert.match(diag, /auto=0/);
  assert.match(diag, /forced=1/);
  assert.match(diag, /start=1/);

  const drifted = formatLiveDiag({
    visibility: "visible",
    visibilityAtStart: "visible",
    controllerCaptured: false,
    autoPatchInstalled: false,
    autoApplied: false,
    autoForced: false,
    battleStarted: false,
  });
  assert.match(drifted, /bc=0 patch=0 auto=0 forced=0 start=0/);
});

test("resolveToeModel reads GameModel.F().player.cl and the x7 command list", async () => {
  __resetBridgeForTests();
  const toe = { WJl() {} };
  const x7 = { kBo() {} };
  const model = { player: { cl: toe }, Ka: { x7 } };
  function GameModel() {}
  GameModel.F = () => model;
  storeCapturedClass("GameModel", GameModel);

  assert.deepStrictEqual(resolveToeModel(), { toe, commands: x7, commandKey: "x7", commandRoot: model.Ka });
  assert.deepStrictEqual(await waitForToeModel(100), {
    toe,
    commands: x7,
    commandKey: "x7",
    commandRoot: model.Ka,
  });
  __resetBridgeForTests();

  // v302-late build: y7 wins over a lingering x7.
  const y7 = { DBo() {} };
  function NewGameModel() {}
  NewGameModel.F = () => ({ player: { cl: toe }, Ka: { y7, x7 } });
  storeCapturedClass("GameModel", NewGameModel);
  assert.deepStrictEqual(resolveToeModel(), {
    toe,
    commands: y7,
    commandKey: "y7",
    commandRoot: { y7, x7 },
  });
  __resetBridgeForTests();

  // Fresh page still booting: classes captured but the ToE model is not ready.
  function LoadingGameModel() {}
  LoadingGameModel.F = () => ({ player: {}, Ka: {} });
  storeCapturedClass("GameModel", LoadingGameModel);
  assert.strictEqual(resolveToeModel(), null);
  assert.strictEqual(await waitForToeModel(0), null);
  __resetBridgeForTests();
});

test("waitForRival clears the rival list exactly once on the first refresh, then rebuilds", async () => {
  __resetBridgeForTests();
  const stale = { G: () => "stale" };
  const rival = { G: () => "-42" };
  const nulled = [];
  let refreshes = 0;
  const toe = new Proxy(
    {
      Vge: { day: 1 },
      Dtd: [stale],
      W5b() {
        return this.Dtd || [];
      },
      mKl() {
        refreshes += 1;
        // The rebuild after the one-time clear.
        this.Dtd = [rival];
      },
    },
    {
      set(target, prop, value) {
        if ((prop === "Vge" || prop === "Dtd") && value === null) nulled.push(prop);
        target[prop] = value;
        return true;
      },
    },
  );

  assert.strictEqual(await waitForRival(toe, "-42", 2000), rival);
  assert.deepStrictEqual(nulled, ["Vge", "Dtd"], "Vge/Dtd are nulled exactly once");
  assert.strictEqual(refreshes, 1, "the rebuild refresh runs once");
  assert.deepStrictEqual(toe.Dtd, [rival], "the rebuilt list is kept");
  __resetBridgeForTests();
});

test("waitForRival keeps a successful rebuild at timeout even without the wanted rival", async () => {
  __resetBridgeForTests();
  const oldWalls = [{ G: () => "old" }];
  const newWalls = [{ G: () => "-901" }];
  const toe = {
    Vge: { day: 1 },
    Dtd: oldWalls,
    W5b() {
      return this.Dtd;
    },
    mKl() {
      this.Dtd = newWalls;
    },
  };
  const prevNow = Date.now;
  let now = 1_000_000;
  Date.now = () => (now += 1000);
  const origSetTimeout = globalThis.setTimeout;
  globalThis.setTimeout = (fn) => {
    fn();
    return 0;
  };
  try {
    assert.strictEqual(await waitForRival(toe, "missing", 3000), null);
  } finally {
    globalThis.setTimeout = origSetTimeout;
    Date.now = prevNow;
    __resetBridgeForTests();
  }
  // The rebuilt wall list is newer than the pre-clear one: keep it.
  assert.strictEqual(toe.Dtd, newWalls);
});

test("waitForRival keeps the rival list when the refresh method is unavailable", async () => {
  __resetBridgeForTests();
  const stale = { G: () => "stale" };
  const nulled = [];
  const toe = new Proxy(
    { Vge: { day: 1 }, Dtd: [stale], W5b() { return this.Dtd; } },
    {
      set(target, prop, value) {
        if ((prop === "Vge" || prop === "Dtd") && value === null) nulled.push(prop);
        target[prop] = value;
        return true;
      },
    },
  );
  const prevNow = Date.now;
  let now = 1_000_000;
  Date.now = () => (now += 1000);
  const origSetTimeout = globalThis.setTimeout;
  globalThis.setTimeout = (fn) => {
    fn();
    return 0;
  };
  try {
    assert.strictEqual(await waitForRival(toe, "missing", 3000), null);
  } finally {
    globalThis.setTimeout = origSetTimeout;
    Date.now = prevNow;
    __resetBridgeForTests();
  }
  // Resolve-before-clear: with no refresh method, the clear must never run.
  assert.deepStrictEqual(nulled, [], "Vge/Dtd must not be nulled without a refresh");
  assert.deepStrictEqual(toe.Dtd, [stale]);
  assert.deepStrictEqual(toe.Vge, { day: 1 });
});

test("waitForRival retries/refreshes until the rival list is ready", async () => {
  const rival = { G: () => "-900002" };
  let refreshes = 0;
  let calls = 0;
  const toe = {
    V5b: () => {
      calls += 1;
      return calls >= 2 ? [rival] : [];
    },
    WJl: () => {
      refreshes += 1;
    },
  };
  assert.strictEqual(await waitForRival(toe, "-900002", 2000), rival);
  assert.ok(refreshes >= 1, "an empty list must trigger a status refresh");
  assert.strictEqual(await waitForRival(toe, "-999", 30), null);
});

test("toeDataReady requires a populated in-page rival list (post-reload gate)", () => {
  __resetBridgeForTests();
  const toe = { WJl() {}, V5b: () => [] };
  function GameModel() {}
  GameModel.F = () => ({ player: { cl: toe }, Ka: { x7: {} } });
  storeCapturedClass("GameModel", GameModel);

  assert.strictEqual(toeDataReady(), false);
  toe.V5b = () => [{ G: () => "1" }];
  assert.strictEqual(toeDataReady(), true);
  __resetBridgeForTests();
});

function installFakeWebStorage(initial = {}) {
  const store = new Map(Object.entries(initial));
  const api = {
    getItem: (key) => (store.has(key) ? store.get(key) : null),
    setItem: (key, value) => {
      store.set(key, String(value));
    },
    removeItem: (key) => {
      store.delete(key);
    },
  };
  globalThis.localStorage = api;
  globalThis.sessionStorage = api;
  return store;
}

test("tick schedules the tier-transition reload and claims no further job", async () => {
  __resetBridgeForTests();
  __setToeEnabledForTests(true);
  const prevWindow = globalThis.window;
  const prevLocation = globalThis.location;
  const prevFetch = globalThis.fetch;
  const prevSetTimeout = globalThis.setTimeout;
  const reloads = [];
  const timeouts = [];
  globalThis.window = {
    Game: { BattlePresets: function () {}, BattleInstantPlay: function () {}, DataStorage: {} },
  };
  installFakeWebStorage();
  globalThis.location = { reload: () => reloads.push(Date.now()) };
  let claims = 0;
  let submitted = false;
  globalThis.fetch = async (url) => {
    const u = String(url);
    if (u.includes("/toe/next")) {
      claims += 1;
      return {
        ok: true,
        status: 200,
        json: async () => ({ id: `j${claims}`, account: "Alice", kind: "live", action: "reload" }),
      };
    }
    if (u.includes("/result")) {
      submitted = true;
      return { ok: true, status: 200 };
    }
    return { ok: false, status: 404 };
  };
  globalThis.setTimeout = (fn, ms) => {
    timeouts.push({ fn, ms });
    return timeouts.length;
  };
  try {
    await tick("Alice", "http://127.0.0.1:1", 4);
    assert.strictEqual(claims, 1, "exactly one reload job is claimed");
    assert.strictEqual(reloads.length, 0, "reload is delayed, not immediate");
    assert.ok(submitted, "the reload result must be acknowledged before navigating");
    const reloadTimer = timeouts.find((t) => t.ms === 1500);
    assert.ok(reloadTimer, "a 1.5s reload timer must be scheduled");
    reloadTimer.fn();
    assert.strictEqual(reloads.length, 1);

    // The still-live pre-reload page must not claim the next job.
    await tick("Alice", "http://127.0.0.1:1", 4);
    assert.strictEqual(claims, 1, "no job is claimed while the reload is pending");

    // If the navigation never happens, the watchdog releases the gate.
    const watchdog = timeouts.find((t) => t.ms === 10000);
    assert.ok(watchdog, "a reload watchdog must be scheduled");
    watchdog.fn();
    await tick("Alice", "http://127.0.0.1:1", 4);
    assert.strictEqual(claims, 2, "the watchdog lets polling resume");
  } finally {
    globalThis.fetch = prevFetch;
    globalThis.setTimeout = prevSetTimeout;
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
    if (prevLocation === undefined) delete globalThis.location;
    else globalThis.location = prevLocation;
    __resetBridgeForTests();
  }
});

test("tick gates claims on ToE data after a reload and then clears the flag", async () => {
  __resetBridgeForTests();
  __setToeEnabledForTests(true);
  const prevWindow = globalThis.window;
  const prevFetch = globalThis.fetch;
  const prevLocalStorage = globalThis.localStorage;
  const prevSessionStorage = globalThis.sessionStorage;
  installFakeWebStorage();
  globalThis.window = {
    Game: { BattlePresets: function () {}, BattleInstantPlay: function () {}, DataStorage: {} },
  };
  const toe = { WJl() {}, V5b: () => [] };
  function GameModel() {}
  GameModel.F = () => ({ player: { cl: toe }, Ka: { x7: {} } });
  storeCapturedClass("GameModel", GameModel);
  // A fresh page right after the reload: the sessionStorage flag survives.
  globalThis.sessionStorage.setItem(RELOAD_PENDING_KEY, String(Date.now()));

  let claims = 0;
  globalThis.fetch = async (url) => {
    const u = String(url);
    if (u.includes("/toe/next")) {
      claims += 1;
      return {
        ok: true,
        status: 200,
        json: async () => ({ id: "jg", account: "Alice", battle: { type: "titan_arena" } }),
      };
    }
    if (u.includes("/result")) {
      return { ok: true, status: 200 };
    }
    return { ok: false, status: 404 };
  };
  try {
    // ToE data not loaded yet: no claim and the gate flag stays set.
    await tick("Alice", "http://127.0.0.1:1", 1);
    assert.strictEqual(claims, 0);
    assert.ok(globalThis.sessionStorage.getItem(RELOAD_PENDING_KEY));

    // Data ready: the gate clears and the next poll claims a job.
    toe.V5b = () => [{ G: () => "1" }];
    await tick("Alice", "http://127.0.0.1:1", 1);
    assert.strictEqual(claims, 1);
    assert.strictEqual(globalThis.sessionStorage.getItem(RELOAD_PENDING_KEY), null);
  } finally {
    globalThis.fetch = prevFetch;
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
    if (prevLocalStorage === undefined) delete globalThis.localStorage;
    else globalThis.localStorage = prevLocalStorage;
    if (prevSessionStorage === undefined) delete globalThis.sessionStorage;
    else globalThis.sessionStorage = prevSessionStorage;
    __resetBridgeForTests();
  }
});

test("live battle wraps the old-name kBo command and returns the EndBattle result", async () => {
  __resetBridgeForTests();
  __setToeEnabledForTests(true);
  const prevWindow = globalThis.window;
  const prevFetch = globalThis.fetch;
  const prevSetTimeout = globalThis.setTimeout;
  const prevSetInterval = globalThis.setInterval;
  const prevLocalStorage = globalThis.localStorage;
  const prevSessionStorage = globalThis.sessionStorage;
  const origSetTimeout = globalThis.setTimeout;

  installFakeWebStorage({ "hwgenie-x-auth-user-id": "Alice" });
  globalThis.window = {
    Game: { BattlePresets: function () {}, BattleInstantPlay: function () {}, DataStorage: {} },
  };

  const response = {
    c7a: () => null,
    MI: () => true,
    zk: () => ({ ag: () => ({ win: true, stars: 2 }) }),
  };
  const prevKbo = () => ({ cc: (cb) => cb(response) });
  const x7 = { kBo: prevKbo };
  const toe = {
    WJl() {},
    V5b: () => [{ G: () => "7" }],
    bmc() {
      const cmd = x7.kBo();
      cmd.cc((res) => res);
    },
  };
  function GameModel() {}
  GameModel.F = () => ({ player: { cl: toe }, Ka: { x7 } });
  storeCapturedClass("GameModel", GameModel);
  function BattleController() {}
  BattleController.prototype.start = function () {};
  storeCapturedClass("BattleController", BattleController);

  let submittedBody = null;
  globalThis.fetch = async (url, opts = {}) => {
    const u = String(url);
    if (u.includes("/toe/next")) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          id: "jb",
          account: "Alice",
          kind: "live",
          action: "battle",
          rivalId: "7",
          titans: [1, 2, 3, 4, 5],
        }),
      };
    }
    if (u.includes("/result")) {
      submittedBody = JSON.parse(String(opts.body ?? "{}"));
      return { ok: true, status: 200 };
    }
    return { ok: false, status: 404 };
  };
  // Short timers (the 2s post-battle settle) run immediately; the 180s battle
  // timeout and the 15s realm diag are captured but never fired.
  globalThis.setTimeout = (fn, ms, ...rest) => (ms <= 2000 ? origSetTimeout(fn, 0, ...rest) : 1);
  globalThis.setInterval = () => 1;
  let stop = null;
  try {
    stop = installToeBridge({ authServerUrl: "http://127.0.0.1:1" });
    await tick("Alice", "http://127.0.0.1:1", 1);
    assert.ok(submittedBody, "the live result must be submitted");
    assert.strictEqual(submittedBody.result.ok, true);
    assert.deepStrictEqual(submittedBody.result.result, { win: true, stars: 2 });
    assert.strictEqual(x7.kBo, prevKbo, "kBo must be restored after the battle");
  } finally {
    if (stop) stop();
    globalThis.fetch = prevFetch;
    globalThis.setTimeout = prevSetTimeout;
    globalThis.setInterval = prevSetInterval;
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
    if (prevLocalStorage === undefined) delete globalThis.localStorage;
    else globalThis.localStorage = prevLocalStorage;
    if (prevSessionStorage === undefined) delete globalThis.sessionStorage;
    else globalThis.sessionStorage = prevSessionStorage;
    __resetBridgeForTests();
  }
});

test("live job rejects an empty or mismatched own-tab account", async () => {
  __resetBridgeForTests();
  __setToeEnabledForTests(true);
  const prevWindow = globalThis.window;
  const prevFetch = globalThis.fetch;
  const prevSetTimeout = globalThis.setTimeout;
  const prevSetInterval = globalThis.setInterval;
  const prevLocalStorage = globalThis.localStorage;
  const prevSessionStorage = globalThis.sessionStorage;
  const origSetTimeout = globalThis.setTimeout;

  // No stored auth id: readAccount() is empty, so the job account cannot be
  // used as a fallback.
  installFakeWebStorage({});
  globalThis.window = {
    Game: { BattlePresets: function () {}, BattleInstantPlay: function () {}, DataStorage: {} },
  };
  let submittedBody = null;
  globalThis.fetch = async (url, opts = {}) => {
    const u = String(url);
    if (u.includes("/toe/next")) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          id: "jm",
          account: "Bob",
          kind: "live",
          action: "battle",
          rivalId: "7",
          titans: [1, 2, 3, 4, 5],
        }),
      };
    }
    if (u.includes("/result")) {
      submittedBody = JSON.parse(String(opts.body ?? "{}"));
      return { ok: true, status: 200 };
    }
    return { ok: false, status: 404 };
  };
  globalThis.setTimeout = (fn, ms, ...rest) => (ms <= 2000 ? origSetTimeout(fn, 0, ...rest) : 1);
  globalThis.setInterval = () => 1;
  let stop = null;
  try {
    stop = installToeBridge({ authServerUrl: "http://127.0.0.1:1" });
    await tick("", "http://127.0.0.1:1", 1);
    assert.ok(submittedBody);
    assert.strictEqual(submittedBody.result.ok, false);
    assert.match(submittedBody.result.error, /account mismatch/);
  } finally {
    if (stop) stop();
    globalThis.fetch = prevFetch;
    globalThis.setTimeout = prevSetTimeout;
    globalThis.setInterval = prevSetInterval;
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
    if (prevLocalStorage === undefined) delete globalThis.localStorage;
    else globalThis.localStorage = prevLocalStorage;
    if (prevSessionStorage === undefined) delete globalThis.sessionStorage;
    else globalThis.sessionStorage = prevSessionStorage;
    __resetBridgeForTests();
  }
});

test("installToeBridge claims nothing while the tab is hidden (all job kinds)", async () => {
  __resetBridgeForTests();
  __setToeEnabledForTests(true);
  const prevWindow = globalThis.window;
  const prevDocument = globalThis.document;
  const prevFetch = globalThis.fetch;
  const prevSetInterval = globalThis.setInterval;
  const prevSetTimeout = globalThis.setTimeout;
  const prevLog = console.log;
  globalThis.window = {
    Game: { BattlePresets: function () {}, BattleInstantPlay: function () {}, DataStorage: {} },
  };
  globalThis.document = { hidden: true, visibilityState: "hidden" };
  let nextCalls = 0;
  globalThis.fetch = async (url) => {
    if (String(url).includes("/toe/next")) nextCalls += 1;
    return { ok: false, status: 204 };
  };
  let tickCallback = null;
  globalThis.setInterval = (cb) => {
    tickCallback = cb;
    return 1;
  };
  globalThis.setTimeout = () => 1;
  const logs = [];
  console.log = (...a) => logs.push(a.join(" "));
  let stop = null;
  try {
    stop = installToeBridge({ authServerUrl: "http://127.0.0.1:1" });
    tickCallback();
    tickCallback();
    assert.strictEqual(nextCalls, 0, "a hidden tab must not claim any job");
    const hiddenLogs = logs.filter((l) => l.includes("tab hidden; not claiming"));
    assert.strictEqual(hiddenLogs.length, 1, "the hidden log is throttled, not per-poll");
  } finally {
    if (stop) stop();
    console.log = prevLog;
    globalThis.fetch = prevFetch;
    globalThis.setInterval = prevSetInterval;
    globalThis.setTimeout = prevSetTimeout;
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
    if (prevDocument === undefined) delete globalThis.document;
    else globalThis.document = prevDocument;
    __resetBridgeForTests();
  }
});

test("live battle wraps y7.DBo (new name) and restores it", async () => {
  __resetBridgeForTests();
  __setToeEnabledForTests(true);
  const prevWindow = globalThis.window;
  const prevFetch = globalThis.fetch;
  const prevSetTimeout = globalThis.setTimeout;
  const prevSetInterval = globalThis.setInterval;
  const prevLocalStorage = globalThis.localStorage;
  const prevSessionStorage = globalThis.sessionStorage;
  const origSetTimeout = globalThis.setTimeout;

  installFakeWebStorage({ "hwgenie-x-auth-user-id": "Alice" });
  globalThis.window = {
    Game: { BattlePresets: function () {}, BattleInstantPlay: function () {}, DataStorage: {} },
  };

  const response = {
    c7a: () => null,
    MI: () => true,
    zk: () => ({ ag: () => ({ win: true, stars: 2 }) }),
  };
  let dboCalls = 0;
  const prevDbo = () => {
    dboCalls += 1;
    return { cc: (cb) => cb(response) };
  };
  const y7 = { DBo: prevDbo };
  const toe = {
    mKl() {},
    W5b: () => [{ G: () => "7" }],
    cmc() {
      const cmd = y7.DBo();
      cmd.cc((res) => res);
    },
  };
  function GameModel() {}
  GameModel.F = () => ({ player: { cl: toe }, Ka: { y7 } });
  storeCapturedClass("GameModel", GameModel);
  function BattleController() {}
  BattleController.prototype.start = function () {};
  storeCapturedClass("BattleController", BattleController);

  let submittedBody = null;
  globalThis.fetch = async (url, opts = {}) => {
    const u = String(url);
    if (u.includes("/toe/next")) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          id: "jbnew",
          account: "Alice",
          kind: "live",
          action: "battle",
          rivalId: "7",
          titans: [1, 2, 3, 4, 5],
        }),
      };
    }
    if (u.includes("/result")) {
      submittedBody = JSON.parse(String(opts.body ?? "{}"));
      return { ok: true, status: 200 };
    }
    return { ok: false, status: 404 };
  };
  globalThis.setTimeout = (fn, ms, ...rest) => (ms <= 2000 ? origSetTimeout(fn, 0, ...rest) : 1);
  globalThis.setInterval = () => 1;
  let stop = null;
  try {
    stop = installToeBridge({ authServerUrl: "http://127.0.0.1:1" });
    await tick("Alice", "http://127.0.0.1:1", 1);
    assert.ok(submittedBody, "the live result must be submitted");
    assert.strictEqual(submittedBody.result.ok, true);
    assert.deepStrictEqual(submittedBody.result.result, { win: true, stars: 2 });
    assert.strictEqual(dboCalls, 1, "the new-name DBo command must drive the battle");
    assert.strictEqual(y7.DBo, prevDbo, "DBo must be restored after the battle");
    assert.strictEqual("kBo" in y7, false, "no old-name command is touched");
  } finally {
    if (stop) stop();
    globalThis.fetch = prevFetch;
    globalThis.setTimeout = prevSetTimeout;
    globalThis.setInterval = prevSetInterval;
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
    if (prevLocalStorage === undefined) delete globalThis.localStorage;
    else globalThis.localStorage = prevLocalStorage;
    if (prevSessionStorage === undefined) delete globalThis.sessionStorage;
    else globalThis.sessionStorage = prevSessionStorage;
    __resetBridgeForTests();
  }
});

test("live job reports start method unavailable when neither cmc nor bmc exists", async () => {
  __resetBridgeForTests();
  __setToeEnabledForTests(true);
  const prevWindow = globalThis.window;
  const prevFetch = globalThis.fetch;
  const prevSetTimeout = globalThis.setTimeout;
  const prevSetInterval = globalThis.setInterval;
  const prevLocalStorage = globalThis.localStorage;
  const prevSessionStorage = globalThis.sessionStorage;
  const origSetTimeout = globalThis.setTimeout;

  installFakeWebStorage({ "hwgenie-x-auth-user-id": "Alice" });
  globalThis.window = {
    Game: { BattlePresets: function () {}, BattleInstantPlay: function () {}, DataStorage: {} },
  };
  const prevDbo = () => ({ cc: () => {} });
  const y7 = { DBo: prevDbo };
  const toe = { mKl() {}, W5b: () => [{ G: () => "7" }] };
  function GameModel() {}
  GameModel.F = () => ({ player: { cl: toe }, Ka: { y7 } });
  storeCapturedClass("GameModel", GameModel);
  function BattleController() {}
  BattleController.prototype.start = function () {};
  storeCapturedClass("BattleController", BattleController);

  let submittedBody = null;
  globalThis.fetch = async (url, opts = {}) => {
    const u = String(url);
    if (u.includes("/toe/next")) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          id: "jbstart",
          account: "Alice",
          kind: "live",
          action: "battle",
          rivalId: "7",
          titans: [1, 2, 3, 4, 5],
        }),
      };
    }
    if (u.includes("/result")) {
      submittedBody = JSON.parse(String(opts.body ?? "{}"));
      return { ok: true, status: 200 };
    }
    return { ok: false, status: 404 };
  };
  globalThis.setTimeout = (fn, ms, ...rest) => (ms <= 2000 ? origSetTimeout(fn, 0, ...rest) : 1);
  globalThis.setInterval = () => 1;
  let stop = null;
  try {
    stop = installToeBridge({ authServerUrl: "http://127.0.0.1:1" });
    await tick("Alice", "http://127.0.0.1:1", 1);
    assert.ok(submittedBody);
    assert.strictEqual(submittedBody.result.ok, false);
    assert.match(submittedBody.result.error, /start method unavailable/);
    assert.strictEqual(y7.DBo, prevDbo, "DBo must be restored even on the failure path");
  } finally {
    if (stop) stop();
    globalThis.fetch = prevFetch;
    globalThis.setTimeout = prevSetTimeout;
    globalThis.setInterval = prevSetInterval;
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
    if (prevLocalStorage === undefined) delete globalThis.localStorage;
    else globalThis.localStorage = prevLocalStorage;
    if (prevSessionStorage === undefined) delete globalThis.sessionStorage;
    else globalThis.sessionStorage = prevSessionStorage;
    __resetBridgeForTests();
  }
});

test("live job reports endbattle unavailable and leaves y7 untouched when no DBo/kBo exists", async () => {
  __resetBridgeForTests();
  __setToeEnabledForTests(true);
  const prevWindow = globalThis.window;
  const prevFetch = globalThis.fetch;
  const prevSetTimeout = globalThis.setTimeout;
  const prevSetInterval = globalThis.setInterval;
  const prevLocalStorage = globalThis.localStorage;
  const prevSessionStorage = globalThis.sessionStorage;
  const origSetTimeout = globalThis.setTimeout;

  installFakeWebStorage({ "hwgenie-x-auth-user-id": "Alice" });
  globalThis.window = {
    Game: { BattlePresets: function () {}, BattleInstantPlay: function () {}, DataStorage: {} },
  };
  const y7 = {};
  const toe = { mKl() {}, W5b: () => [{ G: () => "7" }], cmc() {} };
  function GameModel() {}
  GameModel.F = () => ({ player: { cl: toe }, Ka: { y7 } });
  storeCapturedClass("GameModel", GameModel);

  let submittedBody = null;
  globalThis.fetch = async (url, opts = {}) => {
    const u = String(url);
    if (u.includes("/toe/next")) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          id: "jbend",
          account: "Alice",
          kind: "live",
          action: "battle",
          rivalId: "7",
          titans: [1, 2, 3, 4, 5],
        }),
      };
    }
    if (u.includes("/result")) {
      submittedBody = JSON.parse(String(opts.body ?? "{}"));
      return { ok: true, status: 200 };
    }
    return { ok: false, status: 404 };
  };
  globalThis.setTimeout = (fn, ms, ...rest) => (ms <= 2000 ? origSetTimeout(fn, 0, ...rest) : 1);
  globalThis.setInterval = () => 1;
  let stop = null;
  try {
    stop = installToeBridge({ authServerUrl: "http://127.0.0.1:1" });
    await tick("Alice", "http://127.0.0.1:1", 1);
    assert.ok(submittedBody);
    assert.strictEqual(submittedBody.result.ok, false);
    assert.match(submittedBody.result.error, /endbattle method unavailable/);
    assert.strictEqual("kBo" in y7, false, "the failure path must not create an own kBo");
    assert.strictEqual("DBo" in y7, false, "the failure path must not create an own DBo");
    assert.deepStrictEqual(Object.keys(y7), [], "no wrapper is added to the command list");
  } finally {
    if (stop) stop();
    globalThis.fetch = prevFetch;
    globalThis.setTimeout = prevSetTimeout;
    globalThis.setInterval = prevSetInterval;
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
    if (prevLocalStorage === undefined) delete globalThis.localStorage;
    else globalThis.localStorage = prevLocalStorage;
    if (prevSessionStorage === undefined) delete globalThis.sessionStorage;
    else globalThis.sessionStorage = prevSessionStorage;
    __resetBridgeForTests();
  }
});

test("live rival-not-found writes the safe diagnostic and restores the rival list", async () => {
  __resetBridgeForTests();
  __setToeEnabledForTests(true);
  const prevWindow = globalThis.window;
  const prevDocument = globalThis.document;
  const prevLocation = globalThis.location;
  const prevFetch = globalThis.fetch;
  const prevSetTimeout = globalThis.setTimeout;
  const prevSetInterval = globalThis.setInterval;
  const prevLocalStorage = globalThis.localStorage;
  const prevSessionStorage = globalThis.sessionStorage;
  const prevNow = Date.now;

  const storage = installFakeWebStorage({ "hwgenie-x-auth-user-id": "Alice" });
  globalThis.window = {
    Game: { BattlePresets: function () {}, BattleInstantPlay: function () {}, DataStorage: {} },
  };
  globalThis.document = { hidden: false, visibilityState: "visible" };
  globalThis.location = {
    origin: "https://game.example",
    pathname: "/game",
    href: "https://game.example/game?token=secret",
    reload: () => {},
  };
  const rivals = Array.from({ length: 15 }, (_, i) => ({ G: () => `-${i}` }));
  const toe = {
    Dtd: rivals,
    Vge: { day: 3 },
    W5b() {
      return this.Dtd;
    },
    mKl() {},
    cmc() {},
  };
  const y7 = { DBo() {} };
  function GameModel() {}
  GameModel.F = () => ({ player: { cl: toe }, Ka: { y7 } });
  storeCapturedClass("GameModel", GameModel);

  let submittedBody = null;
  globalThis.fetch = async (url, opts = {}) => {
    const u = String(url);
    if (u.includes("/toe/next")) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          id: "jbdiag",
          account: "Alice",
          kind: "live",
          action: "battle",
          rivalId: "wanted",
          titans: [1, 2, 3, 4, 5],
        }),
      };
    }
    if (u.includes("/result")) {
      submittedBody = JSON.parse(String(opts.body ?? "{}"));
      return { ok: true, status: 200 };
    }
    return { ok: false, status: 404 };
  };
  let now = 0;
  Date.now = () => (now += 1000);
  globalThis.setTimeout = (fn, ms, ...rest) => {
    if (ms >= 10000) return 1;
    fn(...rest);
    return 1;
  };
  globalThis.setInterval = () => 1;
  let stop = null;
  try {
    stop = installToeBridge({ authServerUrl: "http://127.0.0.1:1" });
    await tick("Alice", "http://127.0.0.1:1", 1);
    assert.ok(submittedBody);
    assert.strictEqual(submittedBody.result.ok, false);
    assert.match(submittedBody.result.error, /rival not found.*want=wanted/);

    const raw = storage.get(TOE_DIAG_KEY);
    assert.ok(raw, "the diagnostic must be written under the exported key");
    const diag = JSON.parse(raw);
    assert.strictEqual(diag.want, "wanted");
    assert.strictEqual(diag.have.length, 12, "have is bounded to 12 entries");
    assert.strictEqual(diag.have[0], "-0");
    assert.strictEqual(diag.commandKey, "y7");
    assert.strictEqual(diag.y7, "object");
    assert.strictEqual(diag.x7, "undefined");
    assert.strictEqual(diag.cmc, "function");
    assert.strictEqual(diag.dtd, 15);
    assert.strictEqual(diag.vge, "object", "vge is serialized as a type, never a raw object");
    assert.strictEqual(diag.href, "https://game.example/game", "href drops the query string");
    assert.ok(!raw.includes("token=secret"));
    // The one-time clear is undone on timeout so later jobs still see walls.
    assert.strictEqual(toe.Dtd, rivals);
  } finally {
    if (stop) stop();
    Date.now = prevNow;
    globalThis.fetch = prevFetch;
    globalThis.setTimeout = prevSetTimeout;
    globalThis.setInterval = prevSetInterval;
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
    if (prevDocument === undefined) delete globalThis.document;
    else globalThis.document = prevDocument;
    if (prevLocation === undefined) delete globalThis.location;
    else globalThis.location = prevLocation;
    if (prevLocalStorage === undefined) delete globalThis.localStorage;
    else globalThis.localStorage = prevLocalStorage;
    if (prevSessionStorage === undefined) delete globalThis.sessionStorage;
    else globalThis.sessionStorage = prevSessionStorage;
    __resetBridgeForTests();
  }
});

test("waitForRival binds this when calling the rivals getter", async () => {
  __resetBridgeForTests();
  // Regression: extracting W5b into a local and calling it unbound loses
  // `this.Dtd`, so the rival list looked empty even though it was populated.
  const rival = { G: () => "-1" };
  const toe = {
    Dtd: [rival],
    W5b() {
      return this.Dtd;
    },
  };
  assert.strictEqual(await waitForRival(toe, "-1", 200), rival);
  __resetBridgeForTests();
});
