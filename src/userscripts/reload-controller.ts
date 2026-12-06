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
  let serverOffsetMs = 0;
  let reloading = false;

  function applySchedule(
    userId: string,
    schedule: ReloadSchedule,
    persist: boolean,
  ): void {
    currentUserId = userId;
    currentSchedule = schedule;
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
    log(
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
    let raw: string | null = null;
    try {
      raw = deps.local.getItem(SCHEDULE_STORAGE_PREFIX + userId);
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
      const raw = deps.session.getItem(LAST_HANDLED_STORAGE_PREFIX + userId);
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
    const lastHandled = readLastHandled(userId);
    if (lastHandled === null) {
      log("Scheduled reload suppressed: sessionStorage unavailable.");
      return;
    }
    const decision = evaluateScheduledReload(
      currentSchedule,
      deps.now() + serverOffsetMs,
      lastHandled,
      false,
      deps.pageLoadedAtMs + serverOffsetMs,
    );
    if (decision.action !== "reload" || decision.boundary === null) {
      return;
    }
    if (!writeLastHandled(userId, decision.boundary)) {
      log("Scheduled reload suppressed: cannot persist handled boundary.");
      return;
    }
    const reason = decision.next?.reason ?? "unknown";
    reloading = true;
    // A throwing log sink must not skip the reload.
    try {
      log(
        `Scheduled reload (${reason}) for boundary ${formatBoundary(
          decision.boundary,
        )}. Reloading...`,
      );
    } catch {}
    deps.reload();
  }

  return {
    applySchedule,
    restoreCachedSchedule,
    check,
    isReloading: () => reloading,
  };
}
