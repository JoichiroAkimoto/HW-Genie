// Storage and wiring layer for the scheduled reload feature.
//
// The auth server returns a per-account reload schedule and the userscript
// reloads the tab when a boundary passes. This module owns persistence,
// kill-switch handling, clock-offset correction, and duplicate-boundary
// prevention so the browser wiring in index.ts stays thin and the behaviour
// can be tested without a DOM.

import { DISABLE_KEY, isAutoReloadDisabled } from "./auth-recovery";
import {
  MAX_EPOCH_SECONDS,
  evaluateScheduledReload,
  parseReloadSchedule,
} from "./reload-schedule";
import type { ReloadSchedule } from "./reload-schedule";

export const SCHEDULE_STORAGE_PREFIX = "hw-genie-reload-schedule:";
export const LAST_HANDLED_STORAGE_PREFIX = "hw-genie-reload-last-handled:";
export const ACTIVE_SCHEDULE_USER_KEY = "hw-genie-reload-user-id";

/** Minimal Web Storage surface used by the controller (injectable in tests). */
export interface ReloadStorage {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
}

export interface ReloadControllerDeps {
  /** localStorage-like storage for per-user schedules. */
  local: ReloadStorage;
  /** sessionStorage-like storage for the active user and handled boundaries. */
  session: ReloadStorage;
  /** Current client time in milliseconds. */
  now: () => number;
  /** Reload the tab (e.g. () => location.reload()). */
  reload: () => void;
  /** When this page loaded (ms); boundaries before this are already refreshed. */
  pageLoadedAtMs: number;
  /** Log sink. Defaults to no output. */
  log?: (message: string) => void;
}

export interface ReloadController {
  applySchedule(userId: string, schedule: ReloadSchedule, persist: boolean): void;
  restoreCachedSchedule(): void;
  restoreCachedScheduleFor(userId: string): void;
  check(): void;
  /** True once a reload has been triggered (used by tests). */
  isReloading(): boolean;
}

function formatBoundary(seconds: number): string {
  try {
    if (
      !Number.isFinite(seconds) ||
      seconds <= 0 ||
      seconds > MAX_EPOCH_SECONDS
    ) {
      return `invalid(${String(seconds)})`;
    }
    return new Date(seconds * 1000).toISOString();
  } catch {
    return "invalid";
  }
}

export function createReloadController(
  deps: ReloadControllerDeps,
): ReloadController {
  const log = deps.log ?? (() => {});
  let currentSchedule: ReloadSchedule | null = null;
  let currentUserId: string | null = null;
  let lastCapturedUserId: string | null = null;
  let serverOffsetMs = 0;
  let reloading = false;
  let lastHandledWarned = false;
  let storageUnavailableLogged = false;
  let persistBoundaryLogged = false;
  const restoredUsers = new Set<string>();

  function safeLog(message: string): void {
    try {
      log(message);
    } catch {}
  }

  function applySchedule(
    userId: string,
    schedule: ReloadSchedule,
    persist: boolean,
  ): void {
    currentUserId = userId;
    currentSchedule = schedule;
    lastCapturedUserId = userId;
    // A cached schedule's server_now is not its receipt time, so it must not
    // drive skew correction (it would pin the clock in the past). Only a fresh
    // schedule from the auth server carries a usable offset.
    serverOffsetMs =
      persist && schedule.server_now !== undefined
        ? schedule.server_now * 1000 - deps.now()
        : 0;
    if (persist) {
      try {
        deps.local.setItem(
          SCHEDULE_STORAGE_PREFIX + userId,
          JSON.stringify(schedule),
        );
      } catch {}
      try {
        deps.session.setItem(ACTIVE_SCHEDULE_USER_KEY, userId);
      } catch {}
    }
    const reset =
      schedule.game_day_reset_at !== null
        ? formatBoundary(schedule.game_day_reset_at)
        : "none";
    safeLog(
      `Reload schedule: game_day=${reset}, event=${formatBoundary(
        schedule.event_update_at,
      )}, margin=${schedule.margin_seconds}s`,
    );
  }

  function restoreCachedSchedule(): void {
    let userId: string | null = null;
    try {
      userId = deps.session.getItem(ACTIVE_SCHEDULE_USER_KEY);
    } catch {
      return;
    }
    if (!userId) {
      return;
    }
    restoreCachedScheduleFor(userId);
  }

  function restoreCachedScheduleFor(userId: string): void {
    const switchedAccount =
      (lastCapturedUserId !== null && lastCapturedUserId !== userId) ||
      (currentUserId !== null && currentUserId !== userId);
    if (switchedAccount) {
      // Switching accounts must not keep using the previous account's
      // in-memory schedule while the auth server is down. Allow the returning
      // account to re-read its cache later.
      restoredUsers.delete(userId);
      currentSchedule = null;
      currentUserId = null;
      serverOffsetMs = 0;
    }
    lastCapturedUserId = userId;
    if (restoredUsers.has(userId)) {
      return;
    }
    let raw: string | null = null;
    try {
      raw = deps.local.getItem(SCHEDULE_STORAGE_PREFIX + userId);
    } catch {
      // A failed read is retryable on the next capture.
      return;
    }
    restoredUsers.add(userId);
    try {
      deps.session.setItem(ACTIVE_SCHEDULE_USER_KEY, userId);
    } catch {}
    if (!raw) {
      return;
    }
    try {
      const schedule = parseReloadSchedule(JSON.parse(raw));
      if (!schedule) {
        return;
      }
      applySchedule(userId, schedule, false);
      // Remember the user so a later page load (new tab) can reuse the cache.
      safeLog("Restored cached reload schedule.");
    } catch {}
  }

  function readLastHandled(
    userId: string,
    nowSeconds: number,
  ): number | null {
    try {
      const raw = deps.session.getItem(LAST_HANDLED_STORAGE_PREFIX + userId);
      if (raw === null) {
        return 0;
      }
      const value = Number(raw);
      if (!Number.isFinite(value) || value < 0) {
        return 0;
      }
      const floored = Math.floor(value);
      if (floored > MAX_EPOCH_SECONDS || floored > nowSeconds) {
        if (!lastHandledWarned) {
          lastHandledWarned = true;
          safeLog(
            "Ignoring out-of-range handled boundary; treating it as 0.",
          );
        }
        return 0;
      }
      return floored;
    } catch {
      return null;
    }
  }

  function writeLastHandled(userId: string, boundary: number): boolean {
    try {
      deps.session.setItem(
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
      return isAutoReloadDisabled(deps.local.getItem(DISABLE_KEY));
    } catch {
      // Unreadable localStorage means "stop" (same fail-closed rule as the
      // session-expiry reload).
      return true;
    }
  }

  function check(): void {
    if (reloading || currentSchedule === null || currentUserId === null) {
      return;
    }
    if (isScheduledReloadDisabled()) {
      return;
    }
    const userId = currentUserId;
    const nowMs = deps.now() + serverOffsetMs;
    const lastHandled = readLastHandled(userId, Math.floor(nowMs / 1000));
    if (lastHandled === null) {
      if (!storageUnavailableLogged) {
        storageUnavailableLogged = true;
        safeLog("Scheduled reload suppressed: sessionStorage unavailable.");
      }
      return;
    }
    const decision = evaluateScheduledReload(
      currentSchedule,
      nowMs,
      lastHandled,
      false,
      deps.pageLoadedAtMs + serverOffsetMs,
    );
    if (decision.action !== "reload" || decision.boundary === null) {
      return;
    }
    if (!writeLastHandled(userId, decision.boundary)) {
      if (!persistBoundaryLogged) {
        persistBoundaryLogged = true;
        safeLog("Scheduled reload suppressed: cannot persist handled boundary.");
      }
      return;
    }
    const reason = decision.next?.reason ?? "unknown";
    reloading = true;
    safeLog(
      `Scheduled reload (${reason}) for boundary ${formatBoundary(
        decision.boundary,
      )}. Reloading...`,
    );
    try {
      deps.reload();
    } catch (err) {
      // Keep the handled boundary so a failed reload is not retried forever.
      reloading = false;
      safeLog(`Scheduled reload failed: ${String(err)}`);
    }
  }

  return {
    applySchedule,
    restoreCachedSchedule,
    restoreCachedScheduleFor,
    check,
    isReloading: () => reloading,
  };
}
