import apiClient from "@/lib/api";

/**
 * =============================================================
 * USER INTERACTION TRACKER (fire-and-forget)
 * =============================================================
 * Sends real, successfully-performed browser actions to
 * `POST /api/interactions` through the shared API client
 * (which attaches the auth token automatically).
 *
 * Design rules:
 * - Never throws and never blocks UI: all failures resolve to `null`.
 * - Only browser-reportable actions are allowed here. Booking,
 *   favorite and cancellation events are recorded server-side.
 * - Identity: authenticated users are identified by the backend from
 *   the JWT; guests send a random, validated `anonymous_id`.
 * - Demo/mock entries are never tracked.
 * - Short client-side dedupe window + `trackOncePerSession` prevent
 *   double-firing from re-renders and repeated clicks.
 */

export const CLIENT_TRACKABLE_ACTIONS = Object.freeze([
  "restaurant_view",
  "restaurant_card_click",
  "restaurant_details_open",
  "restaurant_search",
  "search_filter_apply",
  "menu_item_view",
]);

const ANON_ID_STORAGE_KEY = "bmt_anonymous_id";
const DEFAULT_DEDUPE_WINDOW_MS = 1500;
const MAX_RECENT_EVENTS = 100;
const ANON_ID_PATTERN = /^[A-Za-z0-9_-]{8,64}$/;

const SAFE_METADATA_KEY_PATTERN = /^[A-Za-z][A-Za-z0-9_]{0,49}$/;
const FORBIDDEN_METADATA_KEY_PATTERN =
  /(pass|token|secret|email|phone|card|payment|authorization|password|otp|cvv)/i;
const MAX_METADATA_KEYS = 25;
const MAX_METADATA_STRING_LENGTH = 300;

const ID_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-";

// In-memory fallbacks for environments where Web Storage is unavailable/blocked
let memoryAnonymousId = null;
const memorySessionKeys = new Set();
const recentEvents = new Map();

const randomToken = (length) => {
  let out = "";
  try {
    const cryptoObj = typeof globalThis !== "undefined" ? globalThis.crypto : undefined;
    if (cryptoObj && typeof cryptoObj.getRandomValues === "function") {
      const bytes = new Uint8Array(length);
      cryptoObj.getRandomValues(bytes);
      for (let i = 0; i < length; i += 1) {
        out += ID_ALPHABET[bytes[i] % ID_ALPHABET.length];
      }
      return out;
    }
  } catch {
    // fall through to Math.random
  }
  for (let i = 0; i < length; i += 1) {
    out += ID_ALPHABET[Math.floor(Math.random() * ID_ALPHABET.length)];
  }
  return out;
};

const readStorage = (key) => {
  try {
    if (typeof window === "undefined") return null;
    const value = window.localStorage?.getItem(key) || window.sessionStorage?.getItem(key);
    return value || null;
  } catch {
    return null;
  }
};

const writeStorage = (key, value) => {
  try {
    if (typeof window === "undefined") return;
    window.localStorage?.setItem(key, value);
  } catch {
    // localStorage may be blocked; sessionStorage is a best-effort fallback
    try {
      window.sessionStorage?.setItem(key, value);
    } catch {
      // ignore — in-memory value is still returned for this page lifetime
    }
  }
};

/**
 * Returns a stable anonymous browser id matching /^[A-Za-z0-9_-]{8,64}$/.
 * Persisted in localStorage (shared across tabs) with a sessionStorage
 * fallback, and memoized in memory as a last resort.
 */
export function getAnonymousId() {
  const stored = readStorage(ANON_ID_STORAGE_KEY);
  if (stored && ANON_ID_PATTERN.test(stored)) {
    memoryAnonymousId = stored;
    return stored;
  }
  if (memoryAnonymousId && ANON_ID_PATTERN.test(memoryAnonymousId)) {
    return memoryAnonymousId;
  }
  const generated = `anon_${randomToken(24)}`;
  memoryAnonymousId = generated;
  writeStorage(ANON_ID_STORAGE_KEY, generated);
  return generated;
}

const toRefString = (value, maxLength = 128) => {
  if (typeof value !== "string" && typeof value !== "number") return undefined;
  const trimmed = String(value).trim();
  if (!trimmed || trimmed.length > maxLength) return undefined;
  return trimmed;
};

/**
 * Keeps only flat, safe primitive metadata (mirrors backend validation so
 * bad keys are dropped instead of causing the whole event to be rejected).
 */
const sanitizeMetadata = (metadata) => {
  if (!metadata || typeof metadata !== "object" || Array.isArray(metadata)) return undefined;
  const clean = {};
  let count = 0;
  for (const [key, raw] of Object.entries(metadata)) {
    if (count >= MAX_METADATA_KEYS) break;
    if (!SAFE_METADATA_KEY_PATTERN.test(key) || FORBIDDEN_METADATA_KEY_PATTERN.test(key)) continue;
    if (raw === undefined || raw === null) continue;
    if (typeof raw === "string") {
      const trimmed = raw.trim();
      if (!trimmed) continue;
      clean[key] = trimmed.slice(0, MAX_METADATA_STRING_LENGTH);
    } else if (typeof raw === "number") {
      if (!Number.isFinite(raw)) continue;
      clean[key] = raw;
    } else if (typeof raw === "boolean") {
      clean[key] = raw;
    } else {
      continue;
    }
    count += 1;
  }
  return Object.keys(clean).length > 0 ? clean : undefined;
};

const pruneRecentEvents = (now) => {
  if (recentEvents.size <= MAX_RECENT_EVENTS) return;
  for (const [key, ts] of recentEvents.entries()) {
    if (now - ts > 60_000) recentEvents.delete(key);
  }
};

/**
 * Builds the request body. Only API-accepted fields are forwarded; any
 * identity/source/timestamp fields passed by callers are ignored.
 */
export function buildInteractionRequestBody(action, payload = {}) {
  const body = {
    action,
    anonymous_id: getAnonymousId(),
    client_event_id: `evt_${randomToken(20)}`,
  };

  const restaurantId = toRefString(payload?.restaurant_id);
  if (restaurantId) body.restaurant_id = restaurantId;

  const menuItemId = toRefString(payload?.menu_item_id, 24);
  if (menuItemId) body.menu_item_id = menuItemId;

  const searchQuery = toRefString(payload?.search_query, 150);
  if (searchQuery) body.search_query = searchQuery;

  const metadata = sanitizeMetadata(payload?.metadata);
  if (metadata) body.metadata = metadata;

  return body;
}

/**
 * Track a real browser interaction. Fire-and-forget: returns a promise that
 * always resolves (to the server's `data` payload, or `null` when skipped or
 * failed) and never rejects.
 *
 * @param {string} action one of CLIENT_TRACKABLE_ACTIONS
 * @param {object} payload { restaurant_id?, menu_item_id?, search_query?, metadata?, isDemo? }
 * @param {object} options { dedupeWindowMs?: number }
 */
export function trackInteraction(action, payload = {}, options = {}) {
  try {
    if (!CLIENT_TRACKABLE_ACTIONS.includes(action)) return Promise.resolve(null);
    if (payload?.isDemo) return Promise.resolve(null);

    const now = Date.now();
    const dedupeWindowMs = Number.isFinite(options?.dedupeWindowMs)
      ? options.dedupeWindowMs
      : DEFAULT_DEDUPE_WINDOW_MS;

    const dedupeKey = [
      action,
      payload?.restaurant_id ?? "",
      payload?.menu_item_id ?? "",
      payload?.search_query ?? "",
      payload?.metadata?.filter_type ?? "",
      payload?.metadata?.filter_value ?? "",
      payload?.metadata?.tab ?? "",
    ].join("|");

    const lastSeen = recentEvents.get(dedupeKey);
    if (dedupeWindowMs > 0 && lastSeen !== undefined && now - lastSeen < dedupeWindowMs) {
      return Promise.resolve(null);
    }

    recentEvents.set(dedupeKey, now);
    pruneRecentEvents(now);

    const body = buildInteractionRequestBody(action, payload);

    return Promise.resolve(apiClient.post("/interactions", body, { timeout: 5000 }))
      .then((response) => response?.data?.data ?? null)
      .catch(() => null);
  } catch {
    return Promise.resolve(null);
  }
}

/**
 * Track an event at most once per browser session for a given scope (for
 * example: one `restaurant_view` per restaurant, or the first time the
 * Overview tab is opened).
 *
 * @param {string} action
 * @param {string} scopeKey unique key within the action (e.g. restaurant id)
 * @param {object} payload
 */
export function trackOncePerSession(action, scopeKey, payload = {}) {
  try {
    if (!CLIENT_TRACKABLE_ACTIONS.includes(action)) return Promise.resolve(null);
    if (payload?.isDemo) return Promise.resolve(null);

    const storageKey = `bmt_tracked:${action}:${scopeKey ?? ""}`;
    if (memorySessionKeys.has(storageKey)) return Promise.resolve(null);

    try {
      if (typeof window !== "undefined" && window.sessionStorage?.getItem(storageKey)) {
        memorySessionKeys.add(storageKey);
        return Promise.resolve(null);
      }
    } catch {
      // sessionStorage unavailable — rely on the in-memory set
    }

    memorySessionKeys.add(storageKey);
    try {
      if (typeof window !== "undefined") window.sessionStorage?.setItem(storageKey, "1");
    } catch {
      // ignore
    }

    return trackInteraction(action, payload, { dedupeWindowMs: 0 });
  } catch {
    return Promise.resolve(null);
  }
}

/**
 * Clears in-memory dedupe/session state. Intended for tests only.
 */
export function resetInteractionTracker() {
  memoryAnonymousId = null;
  memorySessionKeys.clear();
  recentEvents.clear();
}

export default {
  trackInteraction,
  trackOncePerSession,
  getAnonymousId,
  buildInteractionRequestBody,
  resetInteractionTracker,
  CLIENT_TRACKABLE_ACTIONS,
};
