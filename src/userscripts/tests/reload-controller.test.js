// Regression tests for the scheduled-reload storage/wiring layer
// (reload-controller.ts). The controller is driven directly with injected
// storage, clock, and reload functions.
import { test } from "node:test";
import assert from "node:assert";
import {
  ACTIVE_SCHEDULE_USER_KEY,
  LAST_HANDLED_STORAGE_PREFIX,
  SCHEDULE_STORAGE_PREFIX,
  createReloadController,
} from "../reload-controller.ts";
import { DAY_SECONDS, MAX_EPOCH_SECONDS } from "../reload-schedule.ts";
import { DISABLE_KEY } from "../auth-recovery.ts";

const BASE = 1_800_000_000; // arbitrary fixed epoch seconds

function memoryStorage(initial = {}) {
  const map = new Map(Object.entries(initial));
  return {
    map,
    getItem(key) {
      return map.has(key) ? map.get(key) : null;
    },
    setItem(key, value) {
      map.set(key, String(value));
    },
  };
}

function schedule(overrides = {}) {
  return {
    game_day_reset_at: null,
    event_update_at: BASE + 100,
    margin_seconds: 90,
    ...overrides,
  };
}

function makeController({
  local = memoryStorage(),
  session = memoryStorage(),
  now = () => BASE * 1000,
  pageLoadedAtMs = BASE * 1000,
  reload,
  log,
} = {}) {
  let reloads = 0;
  const logs = [];
  const controller = createReloadController({
    local,
    session,
    now,
    pageLoadedAtMs,
    reload: reload ?? (() => {
      reloads += 1;
    }),
    log: (message) => {
      logs.push(message);
      if (log) {
        log(message);
      }
    },
  });
  return {
    controller,
    local,
    session,
    logs,
    reloads: () => reloads,
  };
}

test("applySchedule: スケジュールとアクティブユーザーを永続化し、復元できる", () => {
  const local = memoryStorage();
  const session = memoryStorage();
  const first = makeController({ local, session });
  first.controller.applySchedule("u1", schedule(), true);

  assert.strictEqual(
    session.getItem(ACTIVE_SCHEDULE_USER_KEY),
    "u1",
  );
  assert.deepStrictEqual(
    JSON.parse(local.getItem(SCHEDULE_STORAGE_PREFIX + "u1")),
    schedule(),
  );

  const second = makeController({ local, session });
  second.controller.restoreCachedSchedule();
  assert.ok(
    second.logs.some((line) => line.includes("Restored cached reload schedule")),
  );
});

test("check: 境界 + margin を過ぎたら1回だけ reload し、処理済み境界を記録する", () => {
  const local = memoryStorage();
  const session = memoryStorage();
  const now = (BASE + 100 + 90 + 10) * 1000;
  const env = makeController({ local, session, now: () => now });
  env.controller.applySchedule("u1", schedule(), true);

  env.controller.check();
  assert.strictEqual(env.reloads(), 1);
  assert.strictEqual(env.controller.isReloading(), true);
  assert.strictEqual(
    session.getItem(LAST_HANDLED_STORAGE_PREFIX + "u1"),
    String(BASE + 100),
  );

  // 同じ境界は、新しいページ（新しいコントローラ）でも再リロードしない。
  const next = makeController({ local, session, now: () => now });
  next.controller.restoreCachedSchedule();
  next.controller.check();
  assert.strictEqual(next.reloads(), 0);
});

test("check: ページロード後に跨いだ境界は1回 catch-up する", () => {
  const now = (BASE + 100 + 90 + 10) * 1000;
  const env = makeController({ now: () => now, pageLoadedAtMs: BASE * 1000 });
  env.controller.applySchedule("u1", schedule(), false);

  env.controller.check();
  assert.strictEqual(env.reloads(), 1);
});

test("check: ページロード前に過ぎた境界は catch-up しない", () => {
  const boundary = BASE + 100;
  const env = makeController({
    now: () => (boundary + 90 + 10) * 1000,
    pageLoadedAtMs: (boundary + 1) * 1000,
  });
  env.controller.applySchedule("u1", schedule({ event_update_at: boundary }), false);

  env.controller.check();
  assert.strictEqual(env.reloads(), 0);
});

test("kill-switch: 値が 1 なら reload しない", () => {
  const local = memoryStorage({ [DISABLE_KEY]: "1" });
  const env = makeController({
    local,
    now: () => (BASE + 100 + 90 + 10) * 1000,
  });
  env.controller.applySchedule("u1", schedule(), false);

  env.controller.check();
  assert.strictEqual(env.reloads(), 0);
});

test("kill-switch: localStorage 読み取り失敗時は fail-closed で reload しない", () => {
  const local = {
    getItem() {
      throw new Error("localStorage unavailable");
    },
    setItem() {},
  };
  const env = makeController({
    local,
    now: () => (BASE + 100 + 90 + 10) * 1000,
  });
  env.controller.applySchedule("u1", schedule(), false);

  env.controller.check();
  assert.strictEqual(env.reloads(), 0);
});

test("storage 不調: sessionStorage 読み取り失敗時は suppress する", () => {
  const session = {
    getItem(key) {
      if (key === ACTIVE_SCHEDULE_USER_KEY) {
        return null;
      }
      throw new Error("sessionStorage unavailable");
    },
    setItem() {},
  };
  const env = makeController({
    session,
    now: () => (BASE + 100 + 90 + 10) * 1000,
  });
  env.controller.applySchedule("u1", schedule(), false);

  env.controller.check();
  assert.strictEqual(env.reloads(), 0);
  assert.ok(
    env.logs.some((line) => line.includes("sessionStorage unavailable")),
  );
});

test("storage 不調: 処理済み境界を書けない場合は reload しない", () => {
  const session = {
    getItem() {
      return null;
    },
    setItem() {
      throw new Error("quota exceeded");
    },
  };
  const env = makeController({
    session,
    now: () => (BASE + 100 + 90 + 10) * 1000,
  });
  env.controller.applySchedule("u1", schedule(), false);

  env.controller.check();
  assert.strictEqual(env.reloads(), 0);
  assert.ok(
    env.logs.some((line) => line.includes("cannot persist handled boundary")),
  );
});

test("時計補正: server 時刻が境界前なら、クライアント時計が進んでいても skip", () => {
  const serverNow = BASE;
  const clientNow = (BASE + 3600) * 1000;
  const boundary = BASE + 100; // still in the future on the server clock
  // Corrected page load is just after yesterday's boundary, before today's.
  // Without the offset, the client time would place today's boundary after
  // page load and reload.
  const pageLoadedAtMs = (boundary - DAY_SECONDS + 3600 + 1) * 1000;
  const env = makeController({
    now: () => clientNow,
    pageLoadedAtMs,
  });
  env.controller.applySchedule(
    "u1",
    schedule({ event_update_at: boundary, server_now: serverNow }),
    true,
  );

  env.controller.check();
  assert.strictEqual(env.reloads(), 0);
});

test("時計補正: キャッシュ済みスケジュールの server_now は補正に使わない", () => {
  const clientNow = (BASE + 3600) * 1000;
  const local = memoryStorage({
    [SCHEDULE_STORAGE_PREFIX + "u1"]: JSON.stringify(
      schedule({ event_update_at: BASE + 100, server_now: BASE }),
    ),
  });
  const session = memoryStorage({ [ACTIVE_SCHEDULE_USER_KEY]: "u1" });
  const env = makeController({
    local,
    session,
    now: () => clientNow,
    pageLoadedAtMs: BASE * 1000,
  });

  env.controller.restoreCachedSchedule();
  env.controller.check();
  assert.strictEqual(env.reloads(), 1);
});

test("壊れた境界値でもログで例外を投げず、reload を実行する", () => {
  const now = (MAX_EPOCH_SECONDS + 3 * DAY_SECONDS) * 1000;
  const env = makeController({ now: () => now, pageLoadedAtMs: 0 });
  env.controller.applySchedule(
    "u1",
    schedule({ event_update_at: MAX_EPOCH_SECONDS, margin_seconds: 0 }),
    false,
  );

  assert.doesNotThrow(() => env.controller.check());
  assert.strictEqual(env.reloads(), 1);
  assert.strictEqual(env.controller.isReloading(), true);
  assert.ok(env.logs.some((line) => line.includes("invalid(")));
});

test("restoreCachedSchedule: 壊れたキャッシュ JSON は無視して例外を投げない", () => {
  const local = memoryStorage({
    [SCHEDULE_STORAGE_PREFIX + "u1"]: "{not valid json",
  });
  const session = memoryStorage({ [ACTIVE_SCHEDULE_USER_KEY]: "u1" });
  const env = makeController({
    local,
    session,
    now: () => (BASE + 100 + 90 + 10) * 1000,
  });

  assert.doesNotThrow(() => env.controller.restoreCachedSchedule());
  env.controller.check();
  assert.strictEqual(env.reloads(), 0);
});

test("applySchedule: localStorage 書き込み失敗でもメモリ上のスケジュールで動く", () => {
  const local = {
    getItem() {
      return null;
    },
    setItem() {
      throw new Error("localStorage write failed");
    },
  };
  const session = memoryStorage();
  const env = makeController({
    local,
    session,
    now: () => (BASE + 100 + 90 + 10) * 1000,
  });

  assert.doesNotThrow(() => {
    env.controller.applySchedule("u1", schedule(), true);
  });
  env.controller.check();
  assert.strictEqual(env.reloads(), 1);
});

test("applySchedule: sessionStorage のアクティブユーザー書き込み失敗でも動く", () => {
  const session = {
    getItem() {
      return null;
    },
    setItem(key) {
      if (key === ACTIVE_SCHEDULE_USER_KEY) {
        throw new Error("sessionStorage write failed");
      }
    },
  };
  const env = makeController({
    session,
    now: () => (BASE + 100 + 90 + 10) * 1000,
  });

  assert.doesNotThrow(() => {
    env.controller.applySchedule("u1", schedule(), true);
  });
  env.controller.check();
  assert.strictEqual(env.reloads(), 1);
});

test("kill-switch: applySchedule 後に切り替えても reload しない", () => {
  const local = memoryStorage();
  const env = makeController({
    local,
    now: () => (BASE + 100 + 90 + 10) * 1000,
  });
  env.controller.applySchedule("u1", schedule(), false);
  local.setItem(DISABLE_KEY, "1");

  env.controller.check();
  assert.strictEqual(env.reloads(), 0);
});

test("log が例外を投げても reload を実行し、reloading を維持する", () => {
  const env = makeController({
    now: () => (BASE + 100 + 90 + 10) * 1000,
    log: (message) => {
      if (message.includes("Scheduled reload")) {
        throw new Error("log sink failed");
      }
    },
  });
  env.controller.applySchedule("u1", schedule(), false);

  assert.doesNotThrow(() => env.controller.check());
  assert.strictEqual(env.reloads(), 1);
  assert.strictEqual(env.controller.isReloading(), true);
});

test("reload が例外を投げても reloading を解除する", () => {
  let attempts = 0;
  const env = makeController({
    now: () => (BASE + 100 + 90 + 10) * 1000,
    reload: () => {
      attempts += 1;
      throw new Error("reload failed");
    },
  });
  env.controller.applySchedule("u1", schedule(), false);

  assert.doesNotThrow(() => env.controller.check());
  assert.strictEqual(attempts, 1);
  assert.strictEqual(env.controller.isReloading(), false);
  assert.ok(
    env.logs.some((line) => line.includes("Scheduled reload failed")),
  );
});

test("lastHandled: 上限を超える値は 0 として reload する", () => {
  const session = memoryStorage({
    [LAST_HANDLED_STORAGE_PREFIX + "u1"]: "9999999999",
  });
  const env = makeController({
    session,
    now: () => (BASE + 100 + 90 + 10) * 1000,
  });
  env.controller.applySchedule("u1", schedule(), false);

  env.controller.check();
  assert.strictEqual(env.reloads(), 1);
  assert.ok(env.logs.some((line) => line.includes("out-of-range")));
});

test("lastHandled: 未来の値は 0 として reload する", () => {
  const session = memoryStorage({
    [LAST_HANDLED_STORAGE_PREFIX + "u1"]: String(BASE + DAY_SECONDS),
  });
  const env = makeController({
    session,
    now: () => (BASE + 100 + 90 + 10) * 1000,
  });
  env.controller.applySchedule("u1", schedule(), false);

  env.controller.check();
  assert.strictEqual(env.reloads(), 1);
});

test("storage 不調ログはコントローラごとに1回だけ出す（読み取り）", () => {
  const session = {
    getItem() {
      throw new Error("sessionStorage unavailable");
    },
    setItem() {},
  };
  const env = makeController({
    session,
    now: () => (BASE + 100 + 90 + 10) * 1000,
  });
  env.controller.applySchedule("u1", schedule(), false);

  env.controller.check();
  env.controller.check();
  assert.strictEqual(
    env.logs.filter((line) => line.includes("sessionStorage unavailable"))
      .length,
    1,
  );
});

test("storage 不調ログはコントローラごとに1回だけ出す（書き込み）", () => {
  const session = {
    getItem() {
      return null;
    },
    setItem() {
      throw new Error("quota exceeded");
    },
  };
  const env = makeController({
    session,
    now: () => (BASE + 100 + 90 + 10) * 1000,
  });
  env.controller.applySchedule("u1", schedule(), false);

  env.controller.check();
  env.controller.check();
  assert.strictEqual(
    env.logs.filter((line) => line.includes("cannot persist handled boundary"))
      .length,
    1,
  );
});

test("restoreCachedScheduleFor: 新規タブでユーザーIDから復元し、繰り返さない", () => {
  const local = memoryStorage({
    [SCHEDULE_STORAGE_PREFIX + "u1"]: JSON.stringify(schedule()),
  });
  const session = memoryStorage();
  const env = makeController({
    local,
    session,
    now: () => (BASE + 100 + 90 + 10) * 1000,
  });

  env.controller.restoreCachedScheduleFor("u1");
  env.controller.restoreCachedScheduleFor("u1");
  assert.strictEqual(
    env.logs.filter((line) => line.includes("Restored cached reload schedule"))
      .length,
    1,
  );
  assert.strictEqual(session.getItem(ACTIVE_SCHEDULE_USER_KEY), "u1");

  env.controller.check();
  assert.strictEqual(env.reloads(), 1);
});

test("restoreCachedScheduleFor: キャッシュの無いアカウント切替では旧スケジュールを使わない", () => {
  const env = makeController({
    now: () => (BASE + 100 + 90 + 10) * 1000,
  });
  env.controller.applySchedule("u1", schedule(), false);

  env.controller.restoreCachedScheduleFor("u2");
  env.controller.check();
  assert.strictEqual(env.reloads(), 0);
  assert.strictEqual(env.session.getItem(ACTIVE_SCHEDULE_USER_KEY), "u2");
});

test("restoreCachedScheduleFor: A→B（キャッシュ無し）→A で A を再適用する", () => {
  const local = memoryStorage({
    [SCHEDULE_STORAGE_PREFIX + "A"]: JSON.stringify(schedule()),
  });
  const session = memoryStorage();
  const env = makeController({
    local,
    session,
    now: () => (BASE + 100 + 90 + 10) * 1000,
  });

  env.controller.restoreCachedScheduleFor("A");
  env.controller.restoreCachedScheduleFor("B");
  env.controller.restoreCachedScheduleFor("A");
  env.controller.check();
  assert.strictEqual(env.reloads(), 1);
  assert.strictEqual(session.getItem(ACTIVE_SCHEDULE_USER_KEY), "A");
});
