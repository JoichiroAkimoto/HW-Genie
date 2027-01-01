// Web Gift link bridge: pulls valid gift links from the local auth server,
// shows them in a small panel, and (in DEV builds, opt-in) applies them via
// route A (navigate/reload the game tab with the gift URL). The in-page XHR
// interceptor supplies registration/mailGetAll observations so the final
// claimed/already status is reported back to POST /gifts/result.
//
// Normal builds only pull and present links (no automatic navigation).
// DEV builds enable route A when the user opts in with localStorage
// `hw-genie-gift-auto-claim = "1"`. Auto-claim additionally requires a visible
// tab, no pause flag, no active claim, and the shared auto-reload budget from
// auth-recovery.ts (so it cannot chain reloads).

import {
  DEFAULT_AUTH_SERVER_URL,
  extractErrorDetail,
  fetchWithTimeout,
  readBodyWithTimeout,
} from "./auth-client";
import {
  DISABLE_KEY,
  STORAGE_KEY as RELOAD_STORAGE_KEY,
  consumeReloadBudget,
  defaultReloadState,
} from "./auth-recovery";
import { AUTH_USER_ID_STORAGE_KEY } from "./toe-bridge";

const REQUEST_TIMEOUT_MS = 5000;
const CLAIM_TIMEOUT_MS = 30000;
const CHECK_INTERVAL_MS = 60_000;

export const PLAYER_NAME_STORAGE_KEY = "hwgenie-player-name";
export const GIFT_AUTO_CLAIM_KEY = "hw-genie-gift-auto-claim";
export const GIFT_PAUSE_KEY = "hw-genie-gift-auto-claim-paused";
export const GIFT_ACTIVE_CLAIM_KEY = "hw-genie-gift-active-claim";
export const GIFT_PULL_MINUTES_KEY = "hw-genie-gift-pull-minutes";
export const GIFT_MAIL_BASELINE_PREFIX = "hw-genie-gift-mail-baseline:";
export const GIFT_PANEL_DISMISSED_KEY = "hw-genie-gift-panel-dismissed";
export const GIFT_PENDING_RESULTS_KEY = "hw-genie-gift-pending-results";
export const DEFAULT_PULL_MINUTES = 60;
export const ALLOWED_PULL_MINUTES = [30, 60] as const;

// Build variant sentinel (same rewrite mechanism as toe-bridge.ts).
// Normal builds ship NORMAL; `build.sh --dev` rewrites it to DEV.
const GIFT_VARIANT: string = "__GIFT_VARIANT_NORMAL__";
const GIFT_VARIANT_DEV: string = "__GIFT_VARIANT_DEV__";

export let GIFT_AUTO_CLAIM_ENABLED: boolean = GIFT_VARIANT === GIFT_VARIANT_DEV;

/** Test-only seam. テスト専用。本番コードからは呼ばないこと。 */
export function __setGiftAutoClaimEnabledForTests(value: boolean): void {
  GIFT_AUTO_CLAIM_ENABLED = value;
}

export interface StorageLike {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem?(key: string): void;
}

export interface GiftReward {
  code?: string | null;
  name?: string | null;
  amount?: number | null;
}

export interface GiftLink {
  gift_id: string;
  platform?: string;
  url: string;
  expires_at: string;
  is_valid: boolean;
  remaining_seconds: number;
  reward?: GiftReward[];
  source?: string;
}

export interface ActiveGiftClaim {
  account: string;
  userId?: string;
  platform: string;
  gift_id: string;
  url: string;
  started_at: number;
  baseline: string[] | null;
  origin?: "auto" | "manual" | "url" | "registration";
}

export function safeLocalStorage(): StorageLike | null {
  try {
    return typeof localStorage !== "undefined"
      ? (localStorage as unknown as StorageLike)
      : null;
  } catch {
    return null;
  }
}

export function safeSessionStorage(): StorageLike | null {
  try {
    return typeof sessionStorage !== "undefined"
      ? (sessionStorage as unknown as StorageLike)
      : null;
  } catch {
    return null;
  }
}

export function sourceForOrigin(
  origin: ActiveGiftClaim["origin"],
): string {
  if (origin === "registration") return "registration";
  if (origin === "url") return "url";
  return "result";
}

function log(msg: string, ...args: unknown[]): void {
  console.log(`[HW-Genie/Gift] ${msg}`, ...args);
}

function safeGet(storage: StorageLike | null | undefined, key: string): string | null {
  if (!storage) return null;
  try {
    return storage.getItem(key);
  } catch {
    return null;
  }
}

function safeSet(storage: StorageLike | null | undefined, key: string, value: string): boolean {
  if (!storage) return false;
  try {
    storage.setItem(key, value);
    return true;
  } catch {
    return false;
  }
}

function safeRemove(storage: StorageLike | null | undefined, key: string): void {
  if (!storage) return;
  try {
    if (typeof storage.removeItem === "function") {
      storage.removeItem(key);
    } else {
      storage.setItem(key, "");
    }
  } catch {}
}

interface BoundPlayerName {
  userId: string;
  name: string;
}

function parseBoundPlayerName(raw: string | null): BoundPlayerName | null {
  if (!raw) return null;
  try {
    const parsed = JSON.parse(raw) as unknown;
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      return null;
    }
    const record = parsed as Record<string, unknown>;
    const rawUserId = record.userId ?? record.user_id;
    const rawName = record.name ?? record.playerName;
    const userId = typeof rawUserId === "string" ? rawUserId.trim() : "";
    const name = typeof rawName === "string" ? rawName.trim() : "";
    if (!userId || !name) return null;
    return { userId, name };
  } catch {
    return null;
  }
}

/**
 * Store the /auth player name together with the current x-auth-user-id.
 *
 * Empty names or user ids are not stored; an empty name also removes a stale
 * binding for a different user id.
 */
export function storeGiftPlayerName(
  storage: StorageLike | null | undefined,
  userId: string | null | undefined,
  playerName: string | null | undefined,
): boolean {
  const uid = typeof userId === "string" ? userId.trim() : "";
  const name = typeof playerName === "string" ? playerName.trim() : "";
  if (!uid) return false;
  if (!name) {
    invalidateGiftPlayerNameForUser(storage, uid);
    return false;
  }
  return safeSet(
    storage,
    PLAYER_NAME_STORAGE_KEY,
    JSON.stringify({ userId: uid, name }),
  );
}

/**
 * Invalidate the stored player name when the live user id no longer matches.
 */
export function invalidateGiftPlayerNameForUser(
  storage: StorageLike | null | undefined,
  userId: string | null | undefined,
): void {
  const uid = typeof userId === "string" ? userId.trim() : "";
  if (!uid) return;
  const raw = safeGet(storage, PLAYER_NAME_STORAGE_KEY);
  if (!raw) return;
  const bound = parseBoundPlayerName(raw);
  if (!bound || bound.userId !== uid) {
    safeRemove(storage, PLAYER_NAME_STORAGE_KEY);
  }
}

export function storeGiftPlayerNameForCurrentUser(
  storage: StorageLike | null | undefined,
  expectedUserId: string | null | undefined,
  playerName: string | null | undefined,
): boolean {
  const uid = typeof expectedUserId === "string" ? expectedUserId.trim() : "";
  if (!uid || currentGiftUserId(storage) !== uid) return false;
  return storeGiftPlayerName(storage, uid, playerName);
}

export function invalidateGiftPlayerNameIfCurrentUser(
  storage: StorageLike | null | undefined,
  expectedUserId: string | null | undefined,
): void {
  const uid = typeof expectedUserId === "string" ? expectedUserId.trim() : "";
  if (!uid || currentGiftUserId(storage) !== uid) return;
  invalidateGiftPlayerNameForUser(storage, uid);
}

/**
 * Resolve the auth-server account alias for this tab.
 *
 * Uses the player name received from /auth only when its bound user id matches
 * the live x-auth-user-id written by auth capture; otherwise falls back to the
 * live user id.
 */
export function resolveGiftAccount(storage: StorageLike | null | undefined): string {
  const userId = (safeGet(storage, AUTH_USER_ID_STORAGE_KEY) ?? "").trim();
  if (userId) {
    const bound = parseBoundPlayerName(safeGet(storage, PLAYER_NAME_STORAGE_KEY));
    if (bound && bound.userId === userId) return bound.name;
  }
  return userId;
}

function currentGiftUserId(storage: StorageLike | null | undefined): string {
  return (safeGet(storage, AUTH_USER_ID_STORAGE_KEY) ?? "").trim();
}

export function activeClaimMatchesCurrentUser(
  claim: ActiveGiftClaim,
  storage: StorageLike | null | undefined,
): boolean {
  if (!claim.userId) return true;
  const currentUserId = currentGiftUserId(storage);
  return currentUserId !== "" && claim.userId === currentUserId;
}

export function normalizePullMinutes(raw: string | null | undefined): number {
  if (raw === null || raw === undefined) return DEFAULT_PULL_MINUTES;
  const parsed = Number(String(raw).trim());
  if (ALLOWED_PULL_MINUTES.some((minutes) => minutes === parsed)) return parsed;
  return DEFAULT_PULL_MINUTES;
}

export function pullIntervalMs(minutes: number): number {
  const normalized = normalizePullMinutes(String(minutes));
  return normalized * 60_000;
}

export function shouldPullNow(opts: {
  now: number;
  lastPullAt: number;
  intervalMs: number;
  visibilityState: string;
}): boolean {
  if (opts.visibilityState !== "visible") return false;
  if (!Number.isFinite(opts.lastPullAt) || opts.lastPullAt <= 0) return true;
  if (!Number.isFinite(opts.now)) return false;
  return opts.now - opts.lastPullAt >= opts.intervalMs;
}

export function formatRemaining(seconds: number): string {
  const safe = Math.max(0, Math.floor(Number(seconds) || 0));
  const days = Math.floor(safe / 86400);
  const hours = Math.floor((safe % 86400) / 3600);
  const minutes = Math.floor((safe % 3600) / 60);
  if (days > 0) return `${days}d ${hours}h`;
  if (hours > 0) return `${hours}h ${minutes}m`;
  return `${minutes}m`;
}

export function formatExpiry(expiresAt: string): string {
  const ms = Date.parse(expiresAt);
  if (!Number.isFinite(ms)) return typeof expiresAt === "string" && expiresAt ? expiresAt : "-";
  const date = new Date(ms);
  const pad = (value: number): string => String(value).padStart(2, "0");
  return (
    `${date.getUTCFullYear()}-${pad(date.getUTCMonth() + 1)}-${pad(date.getUTCDate())} ` +
    `${pad(date.getUTCHours())}:${pad(date.getUTCMinutes())} UTC`
  );
}

export function formatReward(reward: GiftReward[] | null | undefined): string {
  if (!Array.isArray(reward) || reward.length === 0) return "内容未確認";
  const parts: string[] = [];
  for (const item of reward) {
    if (!item || typeof item !== "object") continue;
    const name =
      typeof item.name === "string" && item.name.trim()
        ? item.name.trim()
        : "内容未確認";
    const amount =
      typeof item.amount === "number" && Number.isFinite(item.amount)
        ? item.amount
        : null;
    parts.push(amount === null ? name : `${name} x${amount}`);
  }
  return parts.length ? parts.join(", ") : "内容未確認";
}

const ALLOWED_GIFT_URL_HOSTS = ["www.hero-wars.com", "www.facebook.com"] as const;
const PLATFORM_GIFT_HOSTS: Record<string, string> = {
  web: "www.hero-wars.com",
  facebook: "www.facebook.com",
};
const GIFT_ID_PATTERN = /^[A-Za-z0-9_-]{1,128}$/;

export function isValidGiftId(value: unknown): value is string {
  return typeof value === "string" && GIFT_ID_PATTERN.test(value);
}

function isValidGiftUrlForId(url: unknown, giftId: unknown, platform?: unknown): boolean {
  if (!isValidGiftId(giftId)) return false;
  if (!isAllowedGiftUrl(url, platform)) return false;
  return giftIdFromLocation({ href: url as string }) === giftId;
}

export function isAllowedGiftUrl(url: unknown, platform?: unknown): boolean {
  if (typeof url !== "string" || !url) return false;
  if (url.length > 1024) return false;
  if (/[\s\u0000-\u001f\u007f-\u009f\\]/.test(url)) return false;
  if (/\p{Cf}/u.test(url)) return false;
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    return false;
  }
  if (parsed.protocol !== "https:") return false;
  if (parsed.username || parsed.password) return false;
  const schemeSeparator = url.indexOf("://");
  if (schemeSeparator !== 5 || url.slice(0, schemeSeparator + 3).toLowerCase() !== "https://") {
    return false;
  }
  const afterScheme = url.slice(schemeSeparator + 3);
  const authority = afterScheme.split(/[/?#\\]/, 1)[0] ?? "";
  if (!authority || authority.includes("@")) return false;
  if (parsed.port && parsed.port !== "443") return false;
  const host = parsed.hostname.toLowerCase();
  if (!(ALLOWED_GIFT_URL_HOSTS as readonly string[]).includes(host)) return false;
  if (typeof platform === "string" && platform.trim()) {
    const expected = PLATFORM_GIFT_HOSTS[platform.trim().toLowerCase()];
    if (!expected || host !== expected) return false;
  }
  return true;
}

export function normalizeGiftPlatform(platform?: unknown): string {
  return typeof platform === "string" && platform.trim()
    ? platform.trim().toLowerCase()
    : "web";
}

function giftPanelKey(platform: unknown, giftId: string): string {
  return `${normalizeGiftPlatform(platform)}:${giftId}`;
}

export function filterPanelGifts(
  gifts: GiftLink[],
  opts: {
    urlGiftId?: string | null;
    urlPlatform?: string | null;
    activeGiftId?: string | null;
    activePlatform?: string | null;
  },
): GiftLink[] {
  const excluded = new Set<string>();
  if (opts.urlGiftId) {
    excluded.add(giftPanelKey(opts.urlPlatform, opts.urlGiftId));
  }
  if (opts.activeGiftId) {
    excluded.add(giftPanelKey(opts.activePlatform, opts.activeGiftId));
  }
  if (excluded.size === 0) return gifts;
  return gifts.filter(
    (gift) => !excluded.has(giftPanelKey(gift.platform, gift.gift_id)),
  );
}

export function isGiftPresentable(gift: unknown, nowMs: number): gift is GiftLink {
  if (!gift || typeof gift !== "object") return false;
  const g = gift as GiftLink;
  if (!isValidGiftId(g.gift_id)) return false;
  if (typeof g.url !== "string" || !g.url) return false;
  if (!isValidGiftUrlForId(g.url, g.gift_id, g.platform)) return false;
  if (g.is_valid !== true) return false;
  if (typeof g.expires_at !== "string" || !g.expires_at.trim()) return false;
  const expires = Date.parse(g.expires_at);
  if (!Number.isFinite(expires) || expires <= nowMs) return false;
  if (
    g.remaining_seconds !== undefined &&
    (typeof g.remaining_seconds !== "number" ||
      !Number.isFinite(g.remaining_seconds) ||
      g.remaining_seconds <= 0)
  ) {
    return false;
  }
  return true;
}

export function filterPresentableGifts(gifts: unknown, nowMs: number): GiftLink[] {
  if (!Array.isArray(gifts)) return [];
  return gifts.filter((gift): gift is GiftLink => isGiftPresentable(gift, nowMs));
}

function giftIdsFromParsedUrl(parsed: URL): string[] {
  const ids: string[] = [];
  for (const value of parsed.searchParams.getAll("gift_id")) {
    ids.push(value);
  }
  if (parsed.hostname.toLowerCase() === "www.facebook.com") {
    for (const rawPayload of parsed.searchParams.getAll("payload")) {
      try {
        const payload = JSON.parse(rawPayload) as { gift_id?: unknown };
        if (
          payload &&
          typeof payload === "object" &&
          typeof payload.gift_id === "string"
        ) {
          ids.push(payload.gift_id);
        }
      } catch {}
    }
  }
  return ids;
}

export function giftIdFromUrlString(urlString: string): string | null {
  let parsed: URL;
  try {
    parsed = new URL(urlString);
  } catch {
    return null;
  }
  const ids = giftIdsFromParsedUrl(parsed);
  if (ids.length !== 1) return null;
  return isValidGiftId(ids[0]) ? ids[0] : null;
}

export function giftIdFromLocation(
  locationLike: { search?: string; href?: string } | null | undefined,
): string | null {
  if (!locationLike) return null;
  const href = typeof locationLike.href === "string" ? locationLike.href : "";
  if (href) {
    const value = giftIdFromUrlString(href);
    if (value) return value;
  }
  const search = typeof locationLike.search === "string" ? locationLike.search : "";
  if (search) {
    try {
      const normalized = search.startsWith("?") ? search : `?${search}`;
      const parsed = new URL(normalized, "https://www.hero-wars.com/");
      const value = giftIdFromUrlString(parsed.toString());
      if (value) return value;
    } catch {}
  }
  return null;
}

export function observeUrlForGift(
  locationLike: { search?: string; href?: string } | null | undefined,
  giftId: string,
): string {
  if (!isValidGiftId(giftId)) return "";
  const href = typeof locationLike?.href === "string" ? locationLike.href : "";
  if (href && isAllowedGiftUrl(href, "web")) {
    const hrefGift = giftIdFromLocation({ href });
    if (hrefGift === giftId) {
      return href;
    }
  }
  return `https://www.hero-wars.com/?nx_source=group_posting&gift_id=${encodeURIComponent(giftId)}`;
}

export function platformForObserveUrl(url: string): string {
  try {
    if (new URL(url).hostname.toLowerCase() === "www.facebook.com") return "facebook";
  } catch {}
  return "web";
}

export interface GiftObserveRequest {
  baseUrl: string;
  account: string;
  giftId: string;
  platform?: string;
  url: string;
  source?: string;
  fetchImpl?: typeof fetch;
  timeoutMs?: number;
}

export type GiftObserveOutcome = "ok" | "retry" | "drop";

export async function observeGiftOutcome(
  opts: GiftObserveRequest,
): Promise<GiftObserveOutcome> {
  const base = opts.baseUrl.replace(/\/+$/, "");
  const platform = opts.platform || platformForObserveUrl(opts.url);
  if (!isValidGiftUrlForId(opts.url, opts.giftId, platform)) return "drop";
  const payload = {
    account: opts.account,
    platform,
    gift_id: opts.giftId,
    url: opts.url,
    source: opts.source || "userscript",
  };
  try {
    const res = await fetchWithTimeout(
      `${base}/gifts/observe`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      },
      opts.timeoutMs ?? REQUEST_TIMEOUT_MS,
      opts.fetchImpl ?? fetch,
    );
    if (res && res.ok) return "ok";
    const status = typeof res?.status === "number" ? res.status : 0;
    if (status === 408 || status === 429 || status >= 500) return "retry";
    if (status >= 400 && status < 500) return "drop";
    return "retry";
  } catch {
    return "retry";
  }
}

export type GiftAction =
  | { kind: "auto-claim"; gift: GiftLink }
  | { kind: "present"; gifts: GiftLink[] }
  | { kind: "none" };

export function decideGiftAction(input: {
  autoClaimEnabled: boolean;
  optIn: boolean;
  visibilityState: string;
  paused: boolean;
  hasActiveClaim: boolean;
  gifts: GiftLink[];
  nowMs: number;
}): GiftAction {
  const gifts = filterPresentableGifts(input.gifts, input.nowMs);
  if (gifts.length === 0) return { kind: "none" };
  if (
    input.autoClaimEnabled &&
    input.optIn &&
    input.visibilityState === "visible" &&
    !input.paused &&
    !input.hasActiveClaim
  ) {
    return { kind: "auto-claim", gift: gifts[0] };
  }
  return { kind: "present", gifts };
}

export function readActiveClaim(session: StorageLike | null | undefined): ActiveGiftClaim | null {
  const raw = safeGet(session, GIFT_ACTIVE_CLAIM_KEY);
  if (!raw) return null;
  try {
    const parsed = JSON.parse(raw) as Partial<ActiveGiftClaim>;
    if (
      typeof parsed.account === "string" &&
      typeof parsed.gift_id === "string" &&
      typeof parsed.url === "string" &&
      typeof parsed.started_at === "number"
    ) {
      return {
        account: parsed.account,
        userId:
          typeof parsed.userId === "string" && parsed.userId.trim()
            ? parsed.userId.trim()
            : undefined,
        platform: typeof parsed.platform === "string" ? parsed.platform : "web",
        gift_id: parsed.gift_id,
        url: parsed.url,
        started_at: parsed.started_at,
        baseline: Array.isArray(parsed.baseline)
          ? parsed.baseline.filter((v): v is string => typeof v === "string")
          : null,
        origin:
          parsed.origin === "auto" ||
          parsed.origin === "manual" ||
          parsed.origin === "url" ||
          parsed.origin === "registration"
            ? parsed.origin
            : undefined,
      };
    }
  } catch {}
  return null;
}

export function writeActiveClaim(session: StorageLike | null | undefined, claim: ActiveGiftClaim): void {
  safeSet(session, GIFT_ACTIVE_CLAIM_KEY, JSON.stringify(claim));
}

export function clearActiveClaim(session: StorageLike | null | undefined): void {
  safeRemove(session, GIFT_ACTIVE_CLAIM_KEY);
}

export function mailBaselineKey(account: string): string {
  return GIFT_MAIL_BASELINE_PREFIX + account;
}

export function readMailBaseline(
  local: StorageLike | null | undefined,
  account: string,
): string[] | null {
  const raw = safeGet(local, mailBaselineKey(account));
  if (raw === null) return null;
  try {
    const parsed = JSON.parse(raw);
    if (Array.isArray(parsed)) {
      return parsed.filter((v): v is string => typeof v === "string");
    }
  } catch {}
  return null;
}

export function writeMailBaseline(
  local: StorageLike | null | undefined,
  account: string,
  keys: string[],
): void {
  safeSet(local, mailBaselineKey(account), JSON.stringify(keys));
}

/**
 * Consume the same sessionStorage reload budget used by auth-recovery.ts.
 * Returns true when a reload/navigation is allowed; suppresses within the
 * cooldown/limit or when the kill-switch / storage is unavailable.
 */
export function consumeSharedReloadBudget(deps: {
  local?: StorageLike | null;
  session?: StorageLike | null;
  now?: () => number;
  log?: (message: string) => void;
}): boolean {
  if (!deps.local) {
    (deps.log ?? (() => {}))(
      "Gift auto-claim reload suppressed (localStorage unavailable).",
    );
    return false;
  }
  return consumeReloadBudget({
    readDisabledValue: () => {
      if (!deps.local) throw new Error("localStorage unavailable");
      return deps.local.getItem(DISABLE_KEY);
    },
    readStorage: () => {
      if (!deps.session) throw new Error("sessionStorage unavailable");
      return deps.session.getItem(RELOAD_STORAGE_KEY);
    },
    writeStorage: (raw) => {
      if (!deps.session) throw new Error("sessionStorage unavailable");
      deps.session.setItem(RELOAD_STORAGE_KEY, raw);
    },
    now: deps.now,
    log: deps.log,
    messagePrefix: "Gift auto-claim ",
  });
}

export function beginGiftClaim(
  gift: GiftLink,
  deps: {
    local?: StorageLike | null;
    session?: StorageLike | null;
    now?: () => number;
    navigate: (url: string) => void;
    log?: (message: string) => void;
  },
  account: string,
  origin: "auto" | "manual" = "manual",
): boolean {
  const nowFn = deps.now ?? Date.now;
  if (!gift || !isValidGiftId(gift.gift_id)) return false;
  const platform =
    typeof gift.platform === "string" && gift.platform.trim()
      ? gift.platform
      : platformForObserveUrl(gift.url);
  if (!isValidGiftUrlForId(gift.url, gift.gift_id, platform)) return false;
  let existingClaim = readActiveClaim(deps.session);
  if (existingClaim && !activeClaimMatchesCurrentUser(existingClaim, deps.local)) {
    clearActiveClaim(deps.session);
    existingClaim = null;
  }
  if (existingClaim && existingClaim.gift_id !== gift.gift_id) {
    (deps.log ?? (() => {}))(
      `Gift ${gift.gift_id}: active claim for ${existingClaim.gift_id} exists; refusing to overwrite`,
    );
    return false;
  }
  let previousReloadBudget: string | null | undefined;
  if (origin === "auto") {
    if (deps.session) {
      try {
        previousReloadBudget = deps.session.getItem(RELOAD_STORAGE_KEY);
      } catch {
        previousReloadBudget = undefined;
      }
    }
    if (!consumeSharedReloadBudget({ ...deps, now: nowFn })) {
      return false;
    }
  }
  const baseline = readMailBaseline(deps.local, account);
  writeActiveClaim(deps.session, {
    account,
    userId: currentGiftUserId(deps.local),
    platform,
    gift_id: gift.gift_id,
    url: gift.url,
    started_at: nowFn(),
    baseline,
    origin,
  });
  try {
    deps.navigate(gift.url);
  } catch {
    clearActiveClaim(deps.session);
    if (
      origin === "auto" &&
      deps.session &&
      previousReloadBudget !== undefined
    ) {
      try {
        if (previousReloadBudget === null) {
          if (typeof deps.session.removeItem === "function") {
            deps.session.removeItem(RELOAD_STORAGE_KEY);
          } else {
            deps.session.setItem(
              RELOAD_STORAGE_KEY,
              JSON.stringify(defaultReloadState()),
            );
          }
        } else {
          deps.session.setItem(RELOAD_STORAGE_KEY, previousReloadBudget);
        }
      } catch {}
    }
    return false;
  }
  return true;
}

export type GiftReportOutcome = "ok" | "retry" | "drop";

export async function reportGiftResultOutcome(opts: {
  baseUrl: string;
  account: string;
  giftId: string;
  platform?: string;
  status: string;
  error?: string | null;
  fetchImpl?: typeof fetch;
  timeoutMs?: number;
}): Promise<GiftReportOutcome> {
  const base = opts.baseUrl.replace(/\/+$/, "");
  const payload: Record<string, unknown> = {
    account: opts.account,
    platform: opts.platform || "web",
    gift_id: opts.giftId,
    status: opts.status,
  };
  if (opts.error) payload.error = opts.error;
  try {
    const res = await fetchWithTimeout(
      `${base}/gifts/result`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      },
      opts.timeoutMs ?? REQUEST_TIMEOUT_MS,
      opts.fetchImpl ?? fetch,
    );
    if (res && res.ok) return "ok";
    const status = typeof res?.status === "number" ? res.status : 0;
    if (status === 408 || status === 429 || status >= 500) return "retry";
    if (status >= 400 && status < 500) return "drop";
    return "retry";
  } catch {
    return "retry";
  }
}

export interface PendingGiftResult {
  account: string;
  platform: string;
  giftId: string;
  status: string;
  error?: string;
  url?: string;
  source?: string;
}

function isPendingGiftResult(value: unknown): value is PendingGiftResult {
  if (!value || typeof value !== "object") return false;
  const item = value as Partial<PendingGiftResult>;
  return (
    typeof item.account === "string" &&
    item.account.length > 0 &&
    typeof item.platform === "string" &&
    item.platform.length > 0 &&
    typeof item.giftId === "string" &&
    item.giftId.length > 0 &&
    typeof item.status === "string" &&
    item.status.length > 0 &&
    (item.error === undefined || typeof item.error === "string") &&
    (item.url === undefined || typeof item.url === "string") &&
    (item.source === undefined || typeof item.source === "string")
  );
}

export function readPendingGiftResults(
  local: StorageLike | null | undefined,
): PendingGiftResult[] {
  const raw = safeGet(local, GIFT_PENDING_RESULTS_KEY);
  if (!raw) return [];
  try {
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.filter(isPendingGiftResult);
  } catch {
    return [];
  }
}

export function writePendingGiftResults(
  local: StorageLike | null | undefined,
  items: PendingGiftResult[],
): boolean {
  if (items.length === 0) {
    if (!local) return false;
    try {
      if (typeof local.removeItem === "function") {
        local.removeItem(GIFT_PENDING_RESULTS_KEY);
      } else {
        local.setItem(GIFT_PENDING_RESULTS_KEY, "");
      }
      return true;
    } catch {
      return false;
    }
  }
  return safeSet(local, GIFT_PENDING_RESULTS_KEY, JSON.stringify(items));
}

export function enqueuePendingGiftResult(
  local: StorageLike | null | undefined,
  entry: PendingGiftResult,
): boolean {
  const pending = readPendingGiftResults(local).filter(
    (item) =>
      !(
        item.account === entry.account &&
        item.platform === entry.platform &&
        item.giftId === entry.giftId
      ),
  );
  pending.push(entry);
  const capped = pending.slice(-100);
  return writePendingGiftResults(local, capped);
}

// ---------------------------------------------------------------------------
// XHR response observation (registration / mailGetAll)
// ---------------------------------------------------------------------------

interface ApiCallInfo {
  name: string;
  args: Record<string, unknown>;
  ident?: string;
}

export interface GiftObservation {
  registration?: {
    giftId: string | null;
    ok: boolean;
    errorName: string | null;
  };
  mails?: unknown[];
}

function parseJsonObject(text: string | null | undefined): Record<string, unknown> | null {
  if (typeof text !== "string" || !text.trim()) return null;
  try {
    const parsed = JSON.parse(text);
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      return parsed as Record<string, unknown>;
    }
  } catch {}
  return null;
}

function extractCalls(body: string | null | undefined): ApiCallInfo[] {
  const payload = parseJsonObject(body);
  if (!payload || !Array.isArray(payload.calls)) return [];
  const calls: ApiCallInfo[] = [];
  for (const raw of payload.calls) {
    if (!raw || typeof raw !== "object") continue;
    const call = raw as Record<string, unknown>;
    if (typeof call.name !== "string") continue;
    calls.push({
      name: call.name,
      args:
        call.args && typeof call.args === "object" && !Array.isArray(call.args)
          ? (call.args as Record<string, unknown>)
          : {},
      ident: typeof call.ident === "string" ? call.ident : undefined,
    });
  }
  return calls;
}

function resultForCall(
  calls: ApiCallInfo[],
  results: unknown[],
  call: ApiCallInfo,
  callIndex: number,
): Record<string, unknown> | null {
  if (call.ident) {
    for (const item of results) {
      if (
        item &&
        typeof item === "object" &&
        (item as Record<string, unknown>).ident === call.ident
      ) {
        return item as Record<string, unknown>;
      }
    }
  }
  const positional = results[callIndex];
  if (positional && typeof positional === "object") {
    return positional as Record<string, unknown>;
  }
  return calls.length === 1 && results.length === 1
    ? (results[0] as Record<string, unknown>)
    : null;
}

const MAIL_LIST_KEYS = ["mail", "mails", "messages", "list", "letters"] as const;
const MAIL_OBJECT_KEYS = ["id", "type", "senderId", "ctime", "reward"] as const;

function isMailObject(item: unknown): boolean {
  if (!item || typeof item !== "object" || Array.isArray(item)) return false;
  const record = item as Record<string, unknown>;
  const hasMailKey = MAIL_OBJECT_KEYS.some((key) => key in record);
  return hasMailKey && !("result" in record) && !("ident" in record);
}

interface MailListScan {
  found: unknown[] | null;
  empty: boolean;
  malformed: boolean;
}

function scanMailList(node: unknown, depth: number): MailListScan {
  if (node === null || node === undefined) {
    return { found: null, empty: false, malformed: false };
  }
  if (typeof node !== "object") {
    return { found: null, empty: false, malformed: false };
  }
  if (depth > 6) {
    return { found: null, empty: false, malformed: false };
  }
  if (Array.isArray(node)) {
    let empty = false;
    let malformed = false;
    for (const item of node) {
      const result = scanMailList(item, depth + 1);
      if (result.found) {
        return { found: result.found, empty: false, malformed: false };
      }
      empty = empty || result.empty;
      malformed = malformed || result.malformed;
    }
    return { found: null, empty, malformed };
  }
  const obj = node as Record<string, unknown>;
  let empty = false;
  let malformed = false;
  const seenKeys = new Set<string>();
  for (const key of MAIL_LIST_KEYS) {
    if (!(key in obj)) continue;
    seenKeys.add(key);
    const value = obj[key];
    if (value === null || value === undefined) continue;
    if (!Array.isArray(value)) {
      const result = scanMailList(value, depth + 1);
      if (result.found) return { found: result.found, empty: false, malformed: false };
      malformed = malformed || result.malformed;
      if (result.empty) {
        empty = true;
        continue;
      }
      malformed = true;
      continue;
    }
    if (value.length === 0) {
      empty = true;
      continue;
    }
    const nonNull = value.filter((item) => item !== null && item !== undefined);
    if (nonNull.length === 0) {
      empty = true;
      continue;
    }
    if (nonNull.every(isMailObject)) {
      return { found: nonNull, empty: false, malformed: false };
    }
    malformed = true;
    const result = scanMailList(value, depth + 1);
    if (result.found) return { found: result.found, empty: false, malformed: false };
    empty = empty || result.empty;
    malformed = malformed || result.malformed;
  }
  for (const [key, value] of Object.entries(obj)) {
    if (seenKeys.has(key)) continue;
    const result = scanMailList(value, depth + 1);
    if (result.found) return { found: result.found, empty: false, malformed: false };
    empty = empty || result.empty;
    malformed = malformed || result.malformed;
  }
  return { found: null, empty, malformed };
}

function findMailList(node: unknown): unknown[] | null {
  const scan = scanMailList(node, 0);
  if (scan.found) return scan.found;
  if (scan.malformed) return null;
  if (scan.empty) return [];
  return null;
}

export function extractGiftObservation(
  responseText: string,
  requestBody: string | null | undefined,
): GiftObservation | null {
  const calls = extractCalls(requestBody);
  if (calls.length === 0) return null;
  if (
    !calls.some(
      (call) => call.name === "registration" || call.name === "mailGetAll",
    )
  ) {
    return null;
  }
  const response = parseJsonObject(responseText);
  if (!response) return null;
  const results = Array.isArray(response.results)
    ? response.results
    : "result" in response || "response" in response || "error" in response
      ? [response]
      : [];
  if (results.length === 0) return null;

  const observation: GiftObservation = {};
  for (let i = 0; i < calls.length; i += 1) {
    const call = calls[i];
    if (call.name !== "registration" && call.name !== "mailGetAll") continue;
    let item = resultForCall(calls, results, call, i);
    if (!item) continue;
    if (call.name === "registration") {
      const args = call.args;
      const rawGiftId = args.giftId ?? args.gift_id;
      const giftId =
        typeof rawGiftId === "string" && rawGiftId.trim()
          ? rawGiftId.trim()
          : null;
      const rawItem = item as Record<string, unknown>;
      const unwrapped =
        "result" in rawItem &&
        rawItem.result !== null &&
        typeof rawItem.result === "object" &&
        !Array.isArray(rawItem.result)
          ? (rawItem.result as Record<string, unknown>)
          : rawItem;
      const error = unwrapped.error ?? rawItem.error;
      let errorName: string | null = null;
      let hasError = false;
      if (error !== undefined && error !== null) {
        hasError = true;
        if (typeof error === "string") {
          errorName = error.trim() || "registration error";
        } else if (error && typeof error === "object") {
          const name = (error as Record<string, unknown>).name;
          errorName =
            typeof name === "string"
              ? name.trim() || "registration error"
              : "registration error";
        } else {
          errorName = "registration error";
        }
      }
      observation.registration = {
        giftId,
        ok: !hasError,
        errorName,
      };
    } else {
      const candidate = "result" in item ? item.result : item;
      const mails = findMailList(candidate);
      if (mails) observation.mails = mails;
    }
  }
  if (!observation.registration && !observation.mails) return null;
  return observation;
}

function isFreebieMail(mail: unknown): boolean {
  if (!mail || typeof mail !== "object") return false;
  const m = mail as Record<string, unknown>;
  if (typeof m.type === "string" && m.type.toLowerCase() === "freebie") return true;
  if (m.senderId === -306 || m.senderId === "-306") return true;
  return false;
}

export function mailKey(mail: unknown): string {
  if (!mail || typeof mail !== "object") return "";
  const m = mail as Record<string, unknown>;
  if (m.id !== undefined && m.id !== null && String(m.id)) return `id:${String(m.id)}`;
  const ctime = m.ctime === undefined || m.ctime === null ? "" : String(m.ctime);
  const reward = JSON.stringify(m.reward ?? null);
  return `ctime:${ctime}:${reward}`;
}

export function freebieMailKeys(mails: unknown[]): string[] {
  return mails.filter(isFreebieMail).map(mailKey).filter(Boolean);
}

function freebieCtimes(mails: unknown[]): number[] {
  const values: number[] = [];
  for (const mail of mails) {
    if (!isFreebieMail(mail)) continue;
    const raw = (mail as Record<string, unknown>).ctime;
    const value = typeof raw === "number" ? raw : Number(raw);
    if (Number.isFinite(value)) values.push(value);
  }
  return values;
}

export interface GiftObserver {
  handleApiResponse(
    status: number,
    responseText: string,
    request?: { method?: string; url?: string; body?: string | null },
  ): void;
  checkTimeout(nowMs?: number): void;
}

export function createGiftObserver(deps: {
  local?: StorageLike | null;
  session?: StorageLike | null;
  location?: { search?: string; href?: string } | null;
  getAccount: () => string;
  now?: () => number;
  report: (payload: {
    giftId: string;
    status: "claimed" | "already" | "error";
    error?: string;
    platform: string;
    account: string;
    url?: string;
    source?: string;
  }) => void | Promise<void>;
  observe?: (payload: {
    giftId: string;
    platform: string;
    url: string;
    source: string;
    account?: string;
  }) => void;
  log?: (message: string) => void;
  claimTimeoutMs?: number;
  onActiveClaimChange?: () => void;
}): GiftObserver {
  const nowFn = deps.now ?? Date.now;
  const logFn = deps.log ?? (() => {});
  const timeoutMs = deps.claimTimeoutMs ?? CLAIM_TIMEOUT_MS;
  let sawActiveRegistration = false;
  let batchDepth = 0;
  let pendingActiveClaimChange = false;

  const emitActiveClaimChange = (): void => {
    pendingActiveClaimChange = false;
    try {
      deps.onActiveClaimChange?.();
    } catch {}
  };
  const notifyActiveClaimChange = (): void => {
    if (batchDepth > 0) {
      pendingActiveClaimChange = true;
      return;
    }
    emitActiveClaimChange();
  };
  const runBatched = (fn: () => void): void => {
    batchDepth += 1;
    try {
      fn();
    } finally {
      batchDepth -= 1;
      if (batchDepth === 0 && pendingActiveClaimChange) {
        emitActiveClaimChange();
      }
    }
  };
  const writeActiveClaimAndNotify = (claim: ActiveGiftClaim): void => {
    writeActiveClaim(deps.session, claim);
    notifyActiveClaimChange();
  };
  const clearActiveClaimAndNotify = (): void => {
    clearActiveClaim(deps.session);
    notifyActiveClaimChange();
  };

  function resolveActiveClaim(
    claim: ActiveGiftClaim,
    mails: unknown[],
  ): void {
    const account = claim.account || deps.getAccount();
    const keys = freebieMailKeys(mails);
    const baseline =
      claim.baseline !== null
        ? claim.baseline
        : readMailBaseline(deps.local, account);
    let claimed: boolean;
    if (baseline !== null) {
      const known = new Set(baseline);
      claimed = keys.some((key) => !known.has(key));
    } else {
      const cutoff = claim.started_at / 1000 - 5;
      claimed = freebieCtimes(mails).some((ctime) => ctime >= cutoff);
    }
    const status = claimed ? "claimed" : "already";
    const platform = claim.platform || "web";
    clearActiveClaim(deps.session);
    writeMailBaseline(deps.local, account, keys);
    sawActiveRegistration = false;
    logFn(`Gift ${claim.gift_id}: ${status}`);
    const source = sourceForOrigin(claim.origin);
    try {
      void deps.report({
        giftId: claim.gift_id,
        status,
        platform,
        account,
        url: claim.url,
        source,
      });
    } catch {}
    notifyActiveClaimChange();
  }

  return {
    handleApiResponse(_status, responseText, request) {
      runBatched(() => {
        sawActiveRegistration = false;
        try {
          const observation = extractGiftObservation(responseText, request?.body);
          if (!observation) return;
          let active = readActiveClaim(deps.session);
          if (active && !activeClaimMatchesCurrentUser(active, deps.local)) {
            clearActiveClaimAndNotify();
            active = null;
          }
          if (observation.registration) {
            const reg = observation.registration;
            const regGiftId =
              reg.giftId && isValidGiftId(reg.giftId) ? reg.giftId : null;
            if (!reg.ok && active) {
              if (!regGiftId || regGiftId === active.gift_id) {
                const err = reg.errorName || "registration error";
                const errorAccount = active.account || deps.getAccount();
                const errorPlatform = active.platform || "web";
                const errorSource = sourceForOrigin(active.origin);
                clearActiveClaimAndNotify();
                sawActiveRegistration = false;
                logFn(`Gift ${active.gift_id}: error (${err})`);
                try {
                  void deps.report({
                    giftId: active.gift_id,
                    status: "error",
                    error: err,
                    platform: errorPlatform,
                    account: errorAccount,
                    url: active.url,
                    source: errorSource,
                  });
                } catch {}
                return;
              }
            }
            if (
              reg.ok &&
              regGiftId &&
              (active === null || active.gift_id !== regGiftId)
            ) {
              const account = deps.getAccount();
              if (account) {
                const url = observeUrlForGift(deps.location, regGiftId);
                const platform = platformForObserveUrl(url);
                active = {
                  account,
                  userId: currentGiftUserId(deps.local),
                  platform,
                  gift_id: regGiftId,
                  url,
                  started_at: nowFn(),
                  baseline: readMailBaseline(deps.local, account),
                  origin: "registration",
                };
                writeActiveClaimAndNotify(active);
                try {
                  deps.observe?.({
                    giftId: regGiftId,
                    platform,
                    url,
                    source: "registration",
                    account,
                  });
                } catch {}
              }
            }
            if (active && regGiftId && regGiftId === active.gift_id) {
              sawActiveRegistration = true;
            }
          }
          if (observation.mails) {
            if (active) {
              const rawRegGift = observation.registration?.giftId ?? null;
              const regGift =
                rawRegGift && isValidGiftId(rawRegGift) ? rawRegGift : null;
              if (
                regGift === null ||
                regGift === active.gift_id ||
                sawActiveRegistration
              ) {
                resolveActiveClaim(active, observation.mails);
              }
            } else {
              const account = deps.getAccount();
              if (account) {
                writeMailBaseline(deps.local, account, freebieMailKeys(observation.mails));
              }
            }
          }
        } catch (e) {
          logFn(`Gift observation ignored: ${String(e)}`);
        }
      });
    },
    checkTimeout(nowMs) {
      runBatched(() => {
        const active = readActiveClaim(deps.session);
        if (!active) return;
        if (!activeClaimMatchesCurrentUser(active, deps.local)) {
          clearActiveClaimAndNotify();
          sawActiveRegistration = false;
          return;
        }
        const now = nowMs ?? nowFn();
        if (now - active.started_at < timeoutMs) return;
        const account = active.account || deps.getAccount();
        const platform = active.platform || "web";
        clearActiveClaimAndNotify();
        sawActiveRegistration = false;
        logFn(`Gift ${active.gift_id}: observation timed out`);
        const source = sourceForOrigin(active.origin);
        try {
          void deps.report({
            giftId: active.gift_id,
            status: "error",
            error: "gift result observation timed out",
            platform,
            account,
            url: active.url,
            source,
          });
        } catch {}
      });
    },
  };
}

// ---------------------------------------------------------------------------
// Panel + polling wiring
// ---------------------------------------------------------------------------

export interface GiftBridgeController {
  stop(): void;
  pull(): Promise<void>;
  handleApiResponse(
    status: number,
    responseText: string,
    request?: { method?: string; url?: string; body?: string | null },
  ): void;
  checkTimeout(): void;
}

export function installGiftBridge(
  opts: {
    authServerUrl?: string;
    now?: () => number;
    fetchImpl?: typeof fetch;
    local?: StorageLike | null;
    session?: StorageLike | null;
    document?: { visibilityState?: string; body?: unknown } | null;
    location?: { search?: string; href?: string } | null;
    navigate?: (url: string) => void;
    renderPanel?: (gifts: GiftLink[], open: (gift: GiftLink) => void) => void;
    log?: (message: string) => void;
  } = {},
): GiftBridgeController {
  const baseUrl = (opts.authServerUrl ?? DEFAULT_AUTH_SERVER_URL).replace(/\/+$/, "");
  const nowFn = opts.now ?? Date.now;
  const logFn = opts.log ?? log;
  const doc =
    opts.document !== undefined
      ? opts.document
      : typeof document !== "undefined"
        ? (document as unknown as { visibilityState?: string; body?: unknown })
        : null;
  const local =
    opts.local !== undefined ? opts.local : safeLocalStorage();
  const session =
    opts.session !== undefined ? opts.session : safeSessionStorage();
  const loc =
    opts.location !== undefined
      ? opts.location
      : typeof location !== "undefined"
        ? { search: location.search, href: location.href }
        : null;
  const visibility = (): string => doc?.visibilityState ?? "visible";
  const navigate =
    opts.navigate ??
    ((url: string) => {
      if (typeof location !== "undefined") location.href = url;
    });

  let stopped = false;
  let pulling = false;
  let lastPullAt = 0;
  let panelDismissed = false;
  let lastPresentableGifts: GiftLink[] = [];
  let timer: ReturnType<typeof setInterval> | null = null;
  let claimTimer: ReturnType<typeof setTimeout> | null = null;
  let flushPromise: Promise<void> | null = null;

  const MAX_TRACKED_KEYS = 200;
  function rememberBounded(set: Set<string>, key: string): void {
    if (set.has(key)) return;
    set.add(key);
    while (set.size > MAX_TRACKED_KEYS) {
      const oldest = set.values().next().value;
      if (oldest === undefined) break;
      set.delete(oldest);
    }
  }

  const adoptedUrlGiftIds = new Set<string>();
  const completedReportKeys = new Set<string>();
  const memoryPendingResults: PendingGiftResult[] = [];
  const observePromises = new Map<string, Promise<GiftObserveOutcome>>();
  const observePayloads = new Map<
    string,
    {
      giftId: string;
      platform: string;
      url: string;
      source: string;
      account: string;
    }
  >();
  // Page-lifetime Sets (no 200-entry cap): README/SKILL promise one observe
  // per gift per page load for successes and permanent 4xx drops.
  // adoptedUrlGiftIds / completedReportKeys / observePayloads stay bounded
  // (200-entry FIFO via rememberBounded / MAX_TRACKED_KEYS).
  const observedGiftKeys = new Set<string>();
  const observeDroppedKeys = new Set<string>();

  function observeKey(account: string, platform: string, giftId: string): string {
    return `${account}:${platform}:${giftId}`;
  }

  function pendingResultKey(entry: PendingGiftResult): string {
    return JSON.stringify([
      entry.account,
      entry.platform,
      entry.giftId,
      entry.status,
      entry.error ?? "",
    ]);
  }

  function samePendingTarget(
    a: PendingGiftResult,
    b: PendingGiftResult,
  ): boolean {
    return (
      a.account === b.account &&
      a.platform === b.platform &&
      a.giftId === b.giftId
    );
  }

  function pendingForFlush(): PendingGiftResult[] {
    const stored = readPendingGiftResults(local);
    if (memoryPendingResults.length === 0) return stored;
    const merged = stored.slice();
    for (const mem of memoryPendingResults) {
      const idx = merged.findIndex((item) => samePendingTarget(item, mem));
      if (idx >= 0) merged[idx] = mem;
      else merged.push(mem);
    }
    return merged;
  }

  function removePendingEntry(
    entry: PendingGiftResult,
    fromMemory: boolean,
  ): boolean {
    if (fromMemory) {
      const memIdx = memoryPendingResults.findIndex((item) =>
        samePendingTarget(item, entry),
      );
      if (memIdx >= 0) memoryPendingResults.splice(memIdx, 1);
      const latest = readPendingGiftResults(local);
      const filtered = latest.filter(
        (item) => !samePendingTarget(item, entry),
      );
      if (filtered.length === latest.length) return true;
      return writePendingGiftResults(local, filtered);
    }
    const latest = readPendingGiftResults(local);
    const idx = latest.findIndex(
      (item) => pendingResultKey(item) === pendingResultKey(entry),
    );
    if (idx < 0) return true;
    latest.splice(idx, 1);
    return writePendingGiftResults(local, latest);
  }

  // Observe is best-effort: retryable failures stay eligible for a later
  // attempt, permanent 4xx drops are ignored (never block result reporting or
  // the pending-result queue).
  function observeGiftOnce(payload: {
    giftId: string;
    platform?: string;
    url?: string;
    source: string;
    account?: string;
  }): Promise<GiftObserveOutcome> {
    const account = payload.account || resolveGiftAccount(local);
    if (!account) return Promise.resolve("drop");
    if (!isValidGiftId(payload.giftId)) return Promise.resolve("drop");
    const candidateUrl = payload.url || observeUrlForGift(loc, payload.giftId);
    const candidatePlatform =
      payload.platform || platformForObserveUrl(candidateUrl);
    const url = isValidGiftUrlForId(
      candidateUrl,
      payload.giftId,
      candidatePlatform,
    )
      ? candidateUrl
      : observeUrlForGift(loc, payload.giftId);
    const platform = payload.platform || platformForObserveUrl(url);
    if (!isValidGiftUrlForId(url, payload.giftId, platform)) {
      return Promise.resolve("drop");
    }
    const key = observeKey(account, platform, payload.giftId);
    if (observedGiftKeys.has(key)) return Promise.resolve("ok");
    if (observeDroppedKeys.has(key)) return Promise.resolve("drop");
    const existing = observePromises.get(key);
    if (existing) return existing;
    const request = {
      giftId: payload.giftId,
      platform,
      url,
      source: payload.source,
      account,
    };
    if (observePayloads.has(key)) observePayloads.delete(key);
    observePayloads.set(key, request);
    while (observePayloads.size > MAX_TRACKED_KEYS) {
      const oldest = observePayloads.keys().next().value;
      if (oldest === undefined) break;
      observePayloads.delete(oldest);
    }
    const promise = observeGiftOutcome({
      baseUrl,
      account,
      giftId: request.giftId,
      platform: request.platform,
      url: request.url,
      source: request.source,
      fetchImpl: opts.fetchImpl,
    })
      .then((outcome) => {
        observePromises.delete(key);
        if (outcome === "ok") {
          observedGiftKeys.add(key);
          observeDroppedKeys.delete(key);
          observePayloads.delete(key);
        } else if (outcome === "drop") {
          observeDroppedKeys.add(key);
          observePayloads.delete(key);
          logFn(`Gift ${request.giftId}: observe dropped; ignoring failure`);
        } else {
          logFn(`Gift ${request.giftId}: observe failed; will retry later`);
        }
        return outcome;
      })
      .catch(() => {
        observePromises.delete(key);
        logFn(`Gift ${request.giftId}: observe failed; will retry later`);
        return "retry" as const;
      });
    observePromises.set(key, promise);
    return promise;
  }

  function flushPendingGiftResults(): Promise<void> {
    if (flushPromise) return flushPromise;
    if (stopped) return Promise.resolve();
    let finished = false;
    const run = (async () => {
      try {
        while (true) {
          if (stopped) return;
          const pending = pendingForFlush();
          if (pending.length === 0) return;
          const entry = pending[0];
          const entryKey = pendingResultKey(entry);
          if (completedReportKeys.has(entryKey)) {
            const fromMemory = memoryPendingResults.some(
              (item) => pendingResultKey(item) === entryKey,
            );
            const removed = removePendingEntry(entry, fromMemory);
            if (!removed && !fromMemory) return;
            continue;
          }
          const key = observeKey(entry.account, entry.platform, entry.giftId);
          let observeRequest = observePayloads.get(key);
          if (
            !observeRequest &&
            entry.url &&
            !observedGiftKeys.has(key) &&
            !observeDroppedKeys.has(key) &&
            isValidGiftUrlForId(entry.url, entry.giftId, entry.platform)
          ) {
            observeRequest = {
              giftId: entry.giftId,
              platform: entry.platform,
              url: entry.url,
              source: entry.source || "result",
              account: entry.account,
            };
          }
          if (observeRequest) {
            let observed = await observeGiftOnce(observeRequest);
            if (stopped) return;
            if (observed === "retry") {
              observed = await observeGiftOnce(observeRequest);
              if (stopped) return;
            }
            if (observed === "retry") {
              logFn(`Gift ${entry.giftId}: pending result retry postponed`);
              return;
            }
            // "drop" (permanent 4xx) is ignored: proceed to report the result.
          }
          const latestBefore = pendingForFlush();
          if (!latestBefore.some((item) => pendingResultKey(item) === entryKey)) {
            continue;
          }
          const outcome = await reportGiftResultOutcome({
            baseUrl,
            account: entry.account,
            giftId: entry.giftId,
            platform: entry.platform,
            status: entry.status,
            error: entry.error,
            fetchImpl: opts.fetchImpl,
          });
          if (stopped) return;
          if (outcome === "retry") {
            logFn(`Gift ${entry.giftId}: pending result retry postponed`);
            return;
          }
          rememberBounded(completedReportKeys, entryKey);
          const fromMemory = memoryPendingResults.some(
            (item) => pendingResultKey(item) === entryKey,
          );
          const removed = removePendingEntry(entry, fromMemory);
          if (!removed && !fromMemory) return;
        }
      } finally {
        finished = true;
      }
    })();
    if (finished) return run;
    flushPromise = run;
    void run.then(
      () => {
        if (flushPromise === run) flushPromise = null;
      },
      () => {
        if (flushPromise === run) flushPromise = null;
      },
    );
    return run;
  }

  const observer = createGiftObserver({
    local,
    session,
    location: loc,
    getAccount: () => resolveGiftAccount(local),
    now: nowFn,
    log: logFn,
    observe: (payload) => observeGiftOnce(payload),
    onActiveClaimChange: () => {
      if (!stopped) refreshPanel();
    },
    report: (payload) => {
      if (stopped) return;
      const platform = normalizeGiftPlatform(payload.platform);
      if (payload.status === "claimed" || payload.status === "already") {
        lastPresentableGifts = lastPresentableGifts.filter(
          (gift) =>
            !(
              gift.gift_id === payload.giftId &&
              normalizeGiftPlatform(gift.platform) === platform
            ),
        );
      }
      const account = payload.account || resolveGiftAccount(local);
      if (!account) return;
      const key = observeKey(account, platform, payload.giftId);
      const observeRequest = observePayloads.get(key);
      const entry: PendingGiftResult = {
        account,
        platform,
        giftId: payload.giftId,
        status: payload.status,
        error: payload.error,
        url: payload.url || observeRequest?.url,
        source: payload.source || observeRequest?.source,
      };
      completedReportKeys.delete(pendingResultKey(entry));
      const memIdx = memoryPendingResults.findIndex((item) =>
        samePendingTarget(item, entry),
      );
      if (memIdx >= 0) memoryPendingResults.splice(memIdx, 1);
      if (!enqueuePendingGiftResult(local, entry)) {
        logFn(
          `Gift ${entry.giftId}: failed to persist pending result; retrying in memory`,
        );
        memoryPendingResults.push(entry);
        while (memoryPendingResults.length > 100) {
          memoryPendingResults.shift();
        }
      }
      void flushPendingGiftResults();
    },
  });

  function renderDefaultPanel(gifts: GiftLink[], open: (gift: GiftLink) => void): void {
    if (typeof document === "undefined") return;
    const body = (doc as { body?: { appendChild?: (el: unknown) => void } } | null)?.body;
    if (!body || typeof body.appendChild !== "function" || typeof document.createElement !== "function") return;
    if (
      panelDismissed ||
      safeGet(session, GIFT_PANEL_DISMISSED_KEY) === "1" ||
      gifts.length === 0
    ) {
      document.getElementById("hw-genie-gift-panel")?.remove();
      return;
    }
    let panel = document.getElementById("hw-genie-gift-panel");
    if (!panel) {
      panel = document.createElement("div");
      panel.id = "hw-genie-gift-panel";
      (panel as HTMLElement).style.cssText =
        "position:fixed;right:8px;bottom:8px;z-index:2147483647;background:#111;color:#eee;padding:6px 8px;border-radius:6px;font:11px/1.3 system-ui,sans-serif;max-width:min(300px,calc(100vw - 16px));box-shadow:0 2px 8px rgba(0,0,0,.35);";
      body.appendChild(panel);
    }
    panel.textContent = "";
    const header = document.createElement("div");
    header.style.display = "flex";
    header.style.justifyContent = "space-between";
    header.style.alignItems = "center";
    header.style.marginBottom = "2px";
    header.style.gap = "8px";
    const title = document.createElement("div");
    title.textContent = `Web Gifts (${gifts.length})`;
    title.style.fontWeight = "600";
    const close = document.createElement("button");
    close.textContent = "×";
    close.title = "Hide Web Gift panel for this tab session";
    close.setAttribute?.("aria-label", "Hide Web Gift panel");
    close.style.cursor = "pointer";
    close.style.background = "transparent";
    close.style.border = "none";
    close.style.color = "#bbb";
    close.style.font = "12px/1 system-ui,sans-serif";
    close.style.padding = "0 2px";
    close.addEventListener("click", () => {
      panelDismissed = true;
      safeSet(session, GIFT_PANEL_DISMISSED_KEY, "1");
      panel?.remove();
    });
    header.appendChild(title);
    header.appendChild(close);
    panel.appendChild(header);
    for (const gift of gifts) {
      const row = document.createElement("div");
      row.style.display = "flex";
      row.style.alignItems = "center";
      row.style.gap = "6px";
      row.style.marginTop = "2px";
      row.style.minWidth = "0";
      const remaining = formatRemaining(gift.remaining_seconds);
      const reward = formatReward(gift.reward);
      const info = document.createElement("div");
      info.textContent = `${gift.gift_id} · ${remaining} left · ${reward}`;
      info.title = `${gift.gift_id} | ${remaining} left | ${formatExpiry(gift.expires_at)} | ${reward}`;
      info.style.flex = "1";
      info.style.minWidth = "0";
      info.style.overflow = "hidden";
      info.style.textOverflow = "ellipsis";
      info.style.whiteSpace = "nowrap";
      row.appendChild(info);
      const button = document.createElement("button");
      button.textContent = "開く";
      button.title = "このタブで開く";
      button.setAttribute?.("aria-label", "このタブで開く");
      button.style.flex = "none";
      button.style.padding = "1px 6px";
      button.style.font = "11px/1.4 system-ui,sans-serif";
      button.style.cursor = "pointer";
      button.addEventListener("click", () => open(gift));
      row.appendChild(button);
      panel.appendChild(row);
    }
  }

  const renderPanel = opts.renderPanel ?? renderDefaultPanel;

  function panelGifts(gifts: GiftLink[]): GiftLink[] {
    const active = readActiveClaim(session);
    const activeClaim =
      active && activeClaimMatchesCurrentUser(active, local) ? active : null;
    const locHref = typeof loc?.href === "string" ? loc.href : "";
    return filterPanelGifts(gifts, {
      urlGiftId: giftIdFromLocation(loc),
      urlPlatform: locHref ? platformForObserveUrl(locHref) : "web",
      activeGiftId: activeClaim ? activeClaim.gift_id : null,
      activePlatform: activeClaim ? activeClaim.platform : null,
    });
  }

  function refreshPanel(gifts?: GiftLink[]): void {
    if (gifts) lastPresentableGifts = gifts;
    renderPanel(panelGifts(lastPresentableGifts), openGift);
  }

  function openGift(gift: GiftLink): void {
    const account = resolveGiftAccount(local);
    if (!account) return;
    const beforeClaim = readActiveClaim(session);
    const started = beginGiftClaim(
      gift,
      { local, session, now: nowFn, navigate, log: logFn },
      account,
      "manual",
    );
    const afterClaim = readActiveClaim(session);
    const claimChanged =
      (beforeClaim?.account ?? null) !== (afterClaim?.account ?? null) ||
      (beforeClaim?.userId ?? null) !== (afterClaim?.userId ?? null) ||
      (beforeClaim?.platform ?? null) !== (afterClaim?.platform ?? null) ||
      (beforeClaim?.gift_id ?? null) !== (afterClaim?.gift_id ?? null);
    if (started || claimChanged) refreshPanel();
  }

  function adoptCurrentUrlGift(): void {
    const giftId = giftIdFromLocation(loc);
    if (!giftId || adoptedUrlGiftIds.has(giftId)) return;
    let existing = readActiveClaim(session);
    if (existing && !activeClaimMatchesCurrentUser(existing, local)) {
      clearActiveClaim(session);
      existing = null;
    }
    const account = resolveGiftAccount(local);
    if (existing && existing.gift_id === giftId) {
      rememberBounded(adoptedUrlGiftIds, giftId);
      refreshPanel();
      const observeAccount = existing.account || account;
      if (!observeAccount) return;
      const url = observeUrlForGift(loc, giftId);
      const platform = platformForObserveUrl(url);
      observeGiftOnce({ giftId, platform, url, source: "url", account: observeAccount });
      logFn(`Gift ${giftId}: adopted existing active claim from current URL`);
      return;
    }
    if (!account) return;
    rememberBounded(adoptedUrlGiftIds, giftId);
    const url = observeUrlForGift(loc, giftId);
    const platform = platformForObserveUrl(url);
    writeActiveClaim(session, {
      account,
      userId: currentGiftUserId(local),
      platform,
      gift_id: giftId,
      url,
      started_at: nowFn(),
      baseline: readMailBaseline(local, account),
      origin: "url",
    });
    refreshPanel();
    observeGiftOnce({ giftId, platform, url, source: "url", account });
    logFn(`Gift ${giftId}: detected in current URL`);
  }

  function scheduleClaimWatch(): void {
    if (stopped || claimTimer !== null) return;
    const active = readActiveClaim(session);
    if (!active) return;
    claimTimer = setTimeout(() => {
      claimTimer = null;
      if (stopped) return;
      observer.checkTimeout(nowFn());
      scheduleClaimWatch();
    }, 1000);
    if (typeof (claimTimer as { unref?: () => void }).unref === "function") {
      (claimTimer as { unref?: () => void }).unref?.();
    }
  }

  async function pull(): Promise<void> {
    if (stopped || pulling) return;
    pulling = true;
    let fetched = false;
    try {
      await flushPendingGiftResults();
      if (stopped) return;
      const intervalMs = pullIntervalMs(
        normalizePullMinutes(safeGet(local, GIFT_PULL_MINUTES_KEY)),
      );
      if (
        !shouldPullNow({
          now: nowFn(),
          lastPullAt,
          intervalMs,
          visibilityState: visibility(),
        })
      ) {
        return;
      }
      const account = resolveGiftAccount(local);
      if (!account) return;
      adoptCurrentUrlGift();
      if (stopped) return;
      fetched = true;
      lastPullAt = nowFn();
      const res = await fetchWithTimeout(
        `${baseUrl}/gifts/latest?account=${encodeURIComponent(account)}`,
        {},
        REQUEST_TIMEOUT_MS,
        opts.fetchImpl ?? fetch,
      );
      if (stopped) return;
      if (!res) return;
      if (!res.ok) {
        let detail: string | undefined;
        try {
          const errorBody = await readBodyWithTimeout(res, REQUEST_TIMEOUT_MS);
          detail = extractErrorDetail(errorBody);
        } catch {}
        if (!stopped) {
          logFn(
            `Gift pull failed: HTTP ${res.status}${detail ? `: ${detail}` : ""}`,
          );
        }
        return;
      }
      const body = await readBodyWithTimeout(res, REQUEST_TIMEOUT_MS);
      if (stopped) return;
      const data = JSON.parse(body) as { gifts?: unknown };
      const rawGifts = Array.isArray(data.gifts) ? data.gifts : [];
      lastPullAt = nowFn();
      const gifts = filterPresentableGifts(rawGifts, nowFn());
      if (stopped) return;
      refreshPanel(gifts);
      if (stopped) return;
      const active = readActiveClaim(session);
      const action = decideGiftAction({
        autoClaimEnabled: GIFT_AUTO_CLAIM_ENABLED,
        optIn: safeGet(local, GIFT_AUTO_CLAIM_KEY) === "1",
        visibilityState: visibility(),
        paused: safeGet(local, GIFT_PAUSE_KEY) === "1",
        hasActiveClaim: active !== null,
        gifts,
        nowMs: nowFn(),
      });
      if (action.kind === "auto-claim") {
        if (stopped) return;
        const started = beginGiftClaim(
          action.gift,
          { local, session, now: nowFn, navigate, log: logFn },
          account,
          "auto",
        );
        if (started) refreshPanel();
      }
    } catch (e) {
      if (!stopped) logFn(`Gift pull failed: ${String(e)}`);
    } finally {
      pulling = false;
      if (!stopped && fetched) scheduleClaimWatch();
    }
  }

  if (typeof setInterval === "function") {
    timer = setInterval(() => {
      if (stopped) return;
      void flushPendingGiftResults();
      observer.checkTimeout(nowFn());
      if (visibility() === "visible") {
        void pull();
      }
    }, CHECK_INTERVAL_MS);
    if (typeof (timer as { unref?: () => void }).unref === "function") {
      (timer as { unref?: () => void }).unref?.();
    }
  }
  type VisibilityTarget = {
    addEventListener?: (type: string, fn: () => void) => void;
    removeEventListener?: (type: string, fn: () => void) => void;
  };
  const visibilityHandler = () => {
    if (!stopped && visibility() === "visible") void pull();
  };
  const visibilityTarget = doc as VisibilityTarget | null;
  if (
    visibilityTarget &&
    typeof visibilityTarget.addEventListener === "function"
  ) {
    visibilityTarget.addEventListener("visibilitychange", visibilityHandler);
  }

  adoptCurrentUrlGift();
  void pull();
  scheduleClaimWatch();

  return {
    stop() {
      stopped = true;
      if (timer !== null) clearInterval(timer);
      if (claimTimer !== null) clearTimeout(claimTimer);
      timer = null;
      claimTimer = null;
      if (
        visibilityTarget &&
        typeof visibilityTarget.removeEventListener === "function"
      ) {
        visibilityTarget.removeEventListener("visibilitychange", visibilityHandler);
      }
    },
    pull,
    handleApiResponse(status, responseText, request) {
      if (stopped) return;
      observer.handleApiResponse(status, responseText, request);
      scheduleClaimWatch();
    },
    checkTimeout() {
      observer.checkTimeout(nowFn());
    },
  };
}
