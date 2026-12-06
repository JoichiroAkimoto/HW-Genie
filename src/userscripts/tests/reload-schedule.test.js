// Regression tests for scheduled reload evaluation (reload-schedule.ts).
//
// These drive the PRODUCTION code directly with fixed epochs so the timing
// rules are deterministic.

import { test } from "node:test";
import assert from "node:assert";
import {
  DAY_SECONDS,
  MAX_EPOCH_SECONDS,
  evaluateScheduledReload,
  nextOccurrence,
  parseReloadSchedule,
  previousOccurrence,
} from "../reload-schedule.ts";

const BASE = 1_800_000_000; // arbitrary fixed epoch seconds

function schedule(overrides = {}) {
  return {
    game_day_reset_at: BASE + 3600,
    event_update_at: BASE + 7200,
    margin_seconds: 90,
    server_now: BASE,
    ...overrides,
  };
}

test("定数が仕様値である", () => {
  assert.strictEqual(DAY_SECONDS, 86400);
  assert.strictEqual(MAX_EPOCH_SECONDS, 4102444800);
});

test("parseReloadSchedule: 正しい値をそのまま返す", () => {
  assert.deepStrictEqual(parseReloadSchedule(schedule()), schedule());
});

test("parseReloadSchedule: game_day_reset_at は null / 欠落を許可する", () => {
  assert.deepStrictEqual(
    parseReloadSchedule(schedule({ game_day_reset_at: null })),
    schedule({ game_day_reset_at: null }),
  );
  const { game_day_reset_at, ...withoutReset } = schedule();
  assert.deepStrictEqual(parseReloadSchedule(withoutReset), {
    ...withoutReset,
    game_day_reset_at: null,
  });
});

test("parseReloadSchedule: 不正値を拒否する", () => {
  assert.strictEqual(parseReloadSchedule(null), null);
  assert.strictEqual(parseReloadSchedule({}), null);
  assert.strictEqual(parseReloadSchedule({ event_update_at: 0, margin_seconds: 0 }), null);
  assert.strictEqual(parseReloadSchedule({ event_update_at: BASE, margin_seconds: -1 }), null);
  assert.strictEqual(parseReloadSchedule({ event_update_at: BASE, margin_seconds: 1.5 }), null);
  assert.strictEqual(
    parseReloadSchedule({ event_update_at: BASE, margin_seconds: 0, game_day_reset_at: "x" }),
    null,
  );
  assert.strictEqual(
    parseReloadSchedule({ event_update_at: BASE, margin_seconds: 0, server_now: -1 }),
    null,
  );
});

test("parseReloadSchedule: server_now の null は欠落として扱う", () => {
  const parsed = parseReloadSchedule(schedule({ server_now: null }));
  const expected = schedule();
  delete expected.server_now;
  assert.deepStrictEqual(parsed, expected);
});

test("parseReloadSchedule: 上限を超える epoch を拒否する", () => {
  assert.strictEqual(
    parseReloadSchedule(
      schedule({ event_update_at: MAX_EPOCH_SECONDS + 1 }),
    ),
    null,
  );
  assert.strictEqual(
    parseReloadSchedule(
      schedule({ game_day_reset_at: MAX_EPOCH_SECONDS + 1 }),
    ),
    null,
  );
  assert.strictEqual(
    parseReloadSchedule(schedule({ server_now: MAX_EPOCH_SECONDS + 1 })),
    null,
  );
});

test("evaluate: pageLoadedAtMs=0 は now として扱い、未来 base で前日分を reload しない", () => {
  const decision = evaluateScheduledReload(
    schedule({ game_day_reset_at: null, event_update_at: BASE + 3600 }),
    BASE * 1000,
    0,
    false,
    0,
  );
  assert.strictEqual(decision.action, "skip");
});

test("evaluate: 境界 0.5 秒後に開いたページは catch-up しない", () => {
  const boundary = BASE + 100;
  const s = schedule({ game_day_reset_at: null, event_update_at: boundary });
  const decision = evaluateScheduledReload(
    s,
    (boundary + s.margin_seconds + 10) * 1000,
    0,
    false,
    boundary * 1000 + 500,
  );
  assert.strictEqual(decision.action, "skip");
});

test("evaluate: 境界 0.5 秒前に開いたページは catch-up する", () => {
  const boundary = BASE + 100;
  const s = schedule({ game_day_reset_at: null, event_update_at: boundary });
  const decision = evaluateScheduledReload(
    s,
    (boundary + s.margin_seconds + 10) * 1000,
    0,
    false,
    boundary * 1000 - 500,
  );
  assert.strictEqual(decision.action, "reload");
  assert.strictEqual(decision.boundary, boundary);
});

test("nextOccurrence: 未来の境界はそのまま", () => {
  assert.strictEqual(nextOccurrence(BASE + 10, BASE * 1000), BASE + 10);
});

test("nextOccurrence: ちょうどの境界はそのまま", () => {
  assert.strictEqual(nextOccurrence(BASE, BASE * 1000), BASE);
});

test("nextOccurrence: 過去の境界は次の日に進む", () => {
  assert.strictEqual(nextOccurrence(BASE - 10, BASE * 1000), BASE - 10 + DAY_SECONDS);
  assert.strictEqual(
    nextOccurrence(BASE - DAY_SECONDS, BASE * 1000),
    BASE,
  );
});

test("previousOccurrence: 未来の境界は前日の同時刻", () => {
  assert.strictEqual(
    previousOccurrence(BASE + 10, BASE * 1000),
    BASE + 10 - DAY_SECONDS,
  );
  assert.strictEqual(
    previousOccurrence(BASE + DAY_SECONDS, BASE * 1000),
    BASE,
  );
});

test("previousOccurrence: ちょうどの境界はそのまま", () => {
  assert.strictEqual(previousOccurrence(BASE, BASE * 1000), BASE);
});

test("previousOccurrence: 過去の直近境界を返す", () => {
  assert.strictEqual(previousOccurrence(BASE - 10, BASE * 1000), BASE - 10);
  assert.strictEqual(
    previousOccurrence(BASE - DAY_SECONDS, BASE * 1000),
    BASE,
  );
});

test("evaluate: 境界前は skip", () => {
  const decision = evaluateScheduledReload(
    schedule({ game_day_reset_at: null }),
    (BASE + 100) * 1000,
    0,
    false,
    (BASE - 10) * 1000,
  );
  assert.strictEqual(decision.action, "skip");
  assert.strictEqual(decision.boundary, BASE + 7200);
});

test("evaluate: margin 前は skip、margin 後は reload", () => {
  const s = schedule({ game_day_reset_at: null });
  const boundary = BASE + 7200;
  const before = evaluateScheduledReload(
    s,
    (boundary + s.margin_seconds - 1) * 1000,
    0,
    false,
    BASE * 1000,
  );
  assert.strictEqual(before.action, "skip");
  const after = evaluateScheduledReload(
    s,
    (boundary + s.margin_seconds) * 1000,
    0,
    false,
    BASE * 1000,
  );
  assert.strictEqual(after.action, "reload");
  assert.strictEqual(after.boundary, boundary);
});

test("evaluate: ゲームデイとイベントの早い方を選ぶ", () => {
  const early = BASE + 1000;
  const s = schedule({ game_day_reset_at: early, event_update_at: BASE + 7200 });
  const decision = evaluateScheduledReload(
    s,
    (early + s.margin_seconds) * 1000,
    0,
    false,
    BASE * 1000,
  );
  assert.strictEqual(decision.action, "reload");
  assert.strictEqual(decision.boundary, early);
  assert.strictEqual(decision.next.reason, "game_day_reset");
});

test("evaluate: 同時刻なら1回だけ reload 対象になる", () => {
  const same = BASE + 1000;
  const s = schedule({ game_day_reset_at: same, event_update_at: same });
  const decision = evaluateScheduledReload(
    s,
    (same + s.margin_seconds) * 1000,
    0,
    false,
    BASE * 1000,
  );
  assert.strictEqual(decision.action, "reload");
  assert.strictEqual(decision.boundary, same);
  assert.strictEqual(decision.next.reason, "event_update");
});

test("evaluate: 処理済み境界は再リロードしない", () => {
  const s = schedule({ game_day_reset_at: null });
  const boundary = BASE + 7200;
  const decision = evaluateScheduledReload(
    s,
    (boundary + s.margin_seconds + 10) * 1000,
    boundary,
    false,
    BASE * 1000,
  );
  assert.strictEqual(decision.action, "skip");
  assert.strictEqual(decision.boundary, boundary + DAY_SECONDS);
});

test("evaluate: このページで取得したスケジュールなら、境界を過ぎても1回は catch-up する", () => {
  const s = schedule({ game_day_reset_at: null });
  const boundary = BASE + 7200;
  const decision = evaluateScheduledReload(
    s,
    (boundary + s.margin_seconds + 600) * 1000,
    0,
    false,
    BASE * 1000,
  );
  assert.strictEqual(decision.action, "reload");
  assert.strictEqual(decision.boundary, boundary);
});

test("evaluate: ページロード前の古いキャッシュでは catch-up しない", () => {
  const s = schedule({ game_day_reset_at: null });
  const boundary = BASE + 7200;
  const decision = evaluateScheduledReload(
    s,
    (boundary + s.margin_seconds + 600) * 1000,
    0,
    false,
    (boundary + 1) * 1000, // page loaded after the boundary
  );
  assert.strictEqual(decision.action, "skip");
  assert.strictEqual(decision.boundary, boundary + DAY_SECONDS);
});

test("evaluate: server_now が無くても、ページロード後に跨いだ境界は catch-up する", () => {
  const s = schedule({ game_day_reset_at: null, server_now: undefined });
  const boundary = BASE + 7200;
  const decision = evaluateScheduledReload(
    s,
    (boundary + s.margin_seconds + 600) * 1000,
    0,
    false,
    BASE * 1000,
  );
  assert.strictEqual(decision.action, "reload");
  assert.strictEqual(decision.boundary, boundary);
});

test("evaluate: server base が既に翌日の境界でも、前日の境界を catch-up する", () => {
  const boundary = BASE + 100;
  // nextDayTs has already rolled to tomorrow when the page loads before 05:00.
  const s = schedule({
    game_day_reset_at: boundary + DAY_SECONDS,
    event_update_at: BASE + 7200,
  });
  const decision = evaluateScheduledReload(
    s,
    (boundary + s.margin_seconds + 10) * 1000,
    0,
    false,
    (boundary - 10) * 1000,
  );
  assert.strictEqual(decision.action, "reload");
  assert.strictEqual(decision.boundary, boundary);
  assert.strictEqual(decision.next.reason, "game_day_reset");
});

test("evaluate: event update の base が翌日でも前日の境界を catch-up する", () => {
  const boundary = BASE + 100;
  const s = schedule({
    game_day_reset_at: null,
    event_update_at: boundary + DAY_SECONDS,
  });
  const decision = evaluateScheduledReload(
    s,
    (boundary + s.margin_seconds + 10) * 1000,
    0,
    false,
    (boundary - 10) * 1000,
  );
  assert.strictEqual(decision.action, "reload");
  assert.strictEqual(decision.boundary, boundary);
  assert.strictEqual(decision.next.reason, "event_update");
});

test("evaluate: kill-switch 中は reload しない", () => {
  const s = schedule({ game_day_reset_at: null });
  const decision = evaluateScheduledReload(
    s,
    (BASE + 7200 + s.margin_seconds) * 1000,
    0,
    true,
    BASE * 1000,
  );
  assert.strictEqual(decision.action, "skip");
});

test("evaluate: スケジュール無しは skip", () => {
  const decision = evaluateScheduledReload(null, Date.now(), 0, false, 0);
  assert.strictEqual(decision.action, "skip");
  assert.strictEqual(decision.next, null);
});
