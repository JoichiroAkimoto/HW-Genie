// Scheduled reload evaluation for the HW-Genie userscript.
//
// The auth server returns a reload schedule per account. This module keeps the
// timing rules pure so they can be tested without a browser. The userscript
// supplies storage, the clock, and location.reload().

export const DAY_SECONDS = 86400;
export const DEFAULT_MARGIN_SECONDS = 90;

export interface ReloadSchedule {
  game_day_reset_at: number | null;
  event_update_at: number;
  margin_seconds: number;
  /**
   * Server time when the schedule was produced. Used to distinguish a
   * boundary that passed while the tab was open (catch up once) from a page
   * that was loaded after the boundary (already fresh).
   */
  server_now?: number;
}

export type ReloadReason = "game_day_reset" | "event_update";

export interface NextReload {
  /** Unix seconds of the boundary. */
  at: number;
  reason: ReloadReason;
}

export interface ReloadDecision {
  action: "reload" | "skip";
  next: NextReload | null;
  boundary: number | null;
}

function isInteger(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value) && Number.isInteger(value);
}

/**
 * Validate the ``reload_schedule`` object returned by ``/auth``.
 *
 * Returns null for anything that cannot be scheduled. The auth success itself
 * is not affected: the userscript simply skips scheduled reloads.
 */
export function parseReloadSchedule(raw: unknown): ReloadSchedule | null {
  if (typeof raw !== "object" || raw === null) {
    return null;
  }
  const data = raw as Record<string, unknown>;
  if (!isInteger(data.event_update_at) || data.event_update_at <= 0) {
    return null;
  }
  if (!isInteger(data.margin_seconds) || data.margin_seconds < 0) {
    return null;
  }
  const reset = data.game_day_reset_at;
  if (reset !== null && reset !== undefined && (!isInteger(reset) || reset <= 0)) {
    return null;
  }
  const serverNow = data.server_now;
  if (serverNow !== undefined && (!isInteger(serverNow) || serverNow <= 0)) {
    return null;
  }

  const schedule: ReloadSchedule = {
    game_day_reset_at:
      reset === undefined || reset === null ? null : (reset as number),
    event_update_at: data.event_update_at,
    margin_seconds: data.margin_seconds,
  };
  if (serverNow !== undefined) {
    schedule.server_now = serverNow as number;
  }
  return schedule;
}

/**
 * The first occurrence of ``baseSeconds`` at or after ``nowMs``.
 *
 * ``baseSeconds`` is normally a future boundary from the server. Advancing by
 * whole days keeps a stale schedule usable without another auth round trip.
 */
export function nextOccurrence(
  baseSeconds: number,
  nowMs: number,
  stepSeconds: number = DAY_SECONDS,
): number {
  const nowSeconds = Math.floor(nowMs / 1000);
  if (baseSeconds >= nowSeconds) {
    return baseSeconds;
  }
  const steps = Math.ceil((nowSeconds - baseSeconds) / stepSeconds);
  return baseSeconds + steps * stepSeconds;
}

/** The most recent occurrence of ``baseSeconds`` at or before ``nowMs``. */
export function previousOccurrence(
  baseSeconds: number,
  nowMs: number,
  stepSeconds: number = DAY_SECONDS,
): number | null {
  const nowSeconds = Math.floor(nowMs / 1000);
  if (baseSeconds > nowSeconds) {
    return null;
  }
  const steps = Math.floor((nowSeconds - baseSeconds) / stepSeconds);
  return baseSeconds + steps * stepSeconds;
}

/**
 * Decide whether the tab should reload now.
 *
 * - ``lastHandledAtSeconds`` is the boundary already handled by this tab
 *   (sessionStorage). A boundary is handled once, even across reloads.
 * - A boundary that passed while this page was open is caught up once. A
 *   schedule fetched by a previous page does not trigger a catch-up, because
 *   that page load already refreshed the game.
 * - When the event update and the game-day reset coincide, only the earlier
 *   boundary is returned; one reload covers both.
 */
export function evaluateScheduledReload(
  schedule: ReloadSchedule | null,
  nowMs: number,
  lastHandledAtSeconds: number = 0,
  disabled: boolean = false,
  pageLoadedAtMs: number = 0,
): ReloadDecision {
  if (disabled || schedule === null) {
    return { action: "skip", next: null, boundary: null };
  }

  const candidates: NextReload[] = [];

  const addCandidates = (baseSeconds: number, reason: ReloadReason) => {
    if (!Number.isFinite(baseSeconds) || baseSeconds <= 0) {
      return;
    }
    const next = nextOccurrence(baseSeconds, nowMs);
    if (next > lastHandledAtSeconds) {
      candidates.push({ at: next, reason });
    }
    const previous = previousOccurrence(baseSeconds, nowMs);
    if (
      previous !== null &&
      previous > lastHandledAtSeconds &&
      schedule.server_now !== undefined &&
      schedule.server_now * 1000 >= pageLoadedAtMs &&
      schedule.server_now < previous
    ) {
      candidates.push({ at: previous, reason });
    }
  };

  if (schedule.game_day_reset_at !== null) {
    addCandidates(schedule.game_day_reset_at, "game_day_reset");
  }
  addCandidates(schedule.event_update_at, "event_update");

  if (candidates.length === 0) {
    return { action: "skip", next: null, boundary: null };
  }

  candidates.sort(
    (a, b) => a.at - b.at || (a.reason === "event_update" ? -1 : 1),
  );
  const chosen = candidates[0];
  const reloadAtMs = (chosen.at + schedule.margin_seconds) * 1000;
  return {
    action: nowMs >= reloadAtMs ? "reload" : "skip",
    next: chosen,
    boundary: chosen.at,
  };
}
