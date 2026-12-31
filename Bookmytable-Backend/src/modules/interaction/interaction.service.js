import UserInteraction from "../../models/userInteraction.model.js";
import {
  ANONYMOUS_ID_PATTERN,
  CLIENT_INTERACTION_ACTIONS,
  sanitizeInteractionMetadata,
} from "./interaction.joi.js";

const OBJECT_ID_PATTERN = /^[a-f0-9]{24}$/i;

const isDuplicateKeyError = (err) =>
  Boolean(err && (err.code === 11000 || err.code === 11001));

const asObjectIdString = (value) => {
  if (!value) return null;
  const raw = typeof value === "object" && value._id ? value._id : value;
  const str = String(raw);
  return OBJECT_ID_PATTERN.test(str) ? str : null;
};

const makeError = (message, status = 400, code = "INVALID_INTERACTION") => {
  const err = new Error(message);
  err.status = status;
  err.statusCode = status;
  err.code = code;
  return err;
};

/**
 * Persist a single interaction event.
 * - Duplicate `dedupe_key` hits are treated as success (idempotent).
 * - Any other error is thrown so callers can decide whether to isolate it.
 */
export const recordInteraction = async (payload) => {
  const doc = {
    action: payload.action,
    user_id: asObjectIdString(payload.user_id),
    anonymous_id: payload.anonymous_id || null,
    restaurant_id: payload.restaurant_id ? String(payload.restaurant_id).trim() : null,
    menu_item_id: payload.menu_item_id ? String(payload.menu_item_id).trim() : null,
    search_query: payload.search_query ? String(payload.search_query).trim() : null,
    source: payload.source === "server" ? "server" : "web",
    timestamp: payload.timestamp instanceof Date ? payload.timestamp : new Date(),
  };

  if (payload.metadata && Object.keys(payload.metadata).length > 0) {
    doc.metadata = payload.metadata;
  }

  if (payload.dedupe_key) {
    doc.dedupe_key = String(payload.dedupe_key);
  }

  try {
    const created = await UserInteraction.create(doc);
    return {
      recorded: true,
      duplicate: false,
      id: created?._id ? String(created._id) : null,
    };
  } catch (err) {
    if (isDuplicateKeyError(err)) {
      return { recorded: false, duplicate: true, id: null };
    }
    throw err;
  }
};

/**
 * Fire-and-forget wrapper: NEVER throws.
 * Tracking failures are logged and swallowed so primary user actions
 * (favorites, bookings, payments, page interactions) are never broken.
 */
export const recordInteractionSafe = async (payload, context = "interaction") => {
  try {
    return await recordInteraction(payload);
  } catch (err) {
    console.warn(
      `⚠️ [Interaction Tracking] Failed to record "${payload?.action || context}": ${err?.message || err}`
    );
    return { recorded: false, duplicate: false, failed: true, error: err?.message || "unknown error" };
  }
};

/**
 * Build the server-trusted event document for a browser request.
 * - `user_id` comes ONLY from the verified JWT (`req.user.id`).
 * - `source` is always "web".
 * - `timestamp` is always server UTC time.
 * - Anonymous events require a well-formed anonymous id (body or `x-anonymous-id`).
 */
export const buildClientInteractionPayload = ({ body = {}, user = null, headers = {} } = {}) => {
  const action = body.action;
  if (!CLIENT_INTERACTION_ACTIONS.includes(action)) {
    throw makeError("Unsupported or server-only interaction action", 400, "INVALID_ACTION");
  }

  const userId = asObjectIdString(user?.id);
  const rawAnonymousId = body.anonymous_id ?? headers["x-anonymous-id"];
  const anonymousId = typeof rawAnonymousId === "string" ? rawAnonymousId.trim() : undefined;

  if (anonymousId !== undefined && anonymousId !== "" && !ANONYMOUS_ID_PATTERN.test(anonymousId)) {
    throw makeError(
      "anonymous_id must be 8-64 characters of [A-Za-z0-9_-]",
      400,
      "INVALID_ANONYMOUS_ID"
    );
  }

  if (!userId && !anonymousId) {
    throw makeError(
      "anonymous_id is required for unauthenticated tracking",
      400,
      "ANONYMOUS_ID_REQUIRED"
    );
  }

  const metadata = sanitizeInteractionMetadata(body.metadata);
  const identityKey = userId ? `u:${userId}` : `a:${anonymousId}`;

  return {
    action,
    user_id: userId,
    anonymous_id: anonymousId || null,
    restaurant_id: body.restaurant_id ? String(body.restaurant_id).trim() : null,
    menu_item_id: body.menu_item_id ? String(body.menu_item_id).trim() : null,
    search_query: body.search_query ? String(body.search_query).trim() : null,
    source: "web",
    timestamp: new Date(),
    metadata,
    dedupe_key: body.client_event_id ? `client:${identityKey}:${body.client_event_id}` : undefined,
  };
};

/* =========================================================
 * SERVER-SIDE TRUSTED TRACKING HOOKS
 * All of these are fire-and-forget (never throw / reject).
 * ========================================================= */

export const trackFavoriteAdded = ({ userId, restaurantId, favoriteId }) => {
  const uid = asObjectIdString(userId);
  if (!uid || !favoriteId) return Promise.resolve({ recorded: false, skipped: true });
  return recordInteractionSafe({
    action: "favorite_add",
    user_id: uid,
    restaurant_id: restaurantId ? String(restaurantId) : null,
    source: "server",
    dedupe_key: `favorite_add:${String(favoriteId)}`,
    metadata: { favorite_id: String(favoriteId) },
  });
};

export const trackFavoriteRemoved = ({ userId, restaurantId, favoriteId }) => {
  const uid = asObjectIdString(userId);
  if (!uid || !favoriteId) return Promise.resolve({ recorded: false, skipped: true });
  return recordInteractionSafe({
    action: "favorite_remove",
    user_id: uid,
    restaurant_id: restaurantId ? String(restaurantId) : null,
    source: "server",
    dedupe_key: `favorite_remove:${String(favoriteId)}`,
    metadata: { favorite_id: String(favoriteId) },
  });
};

export const trackBookingComplete = ({ booking, method } = {}) => {
  if (!booking || !booking._id) return Promise.resolve({ recorded: false, skipped: true });
  const metadata = {
    booking_id: String(booking._id),
  };
  if (Number.isFinite(Number(booking.grandTotal))) metadata.grand_total = Number(booking.grandTotal);
  if (booking.currency) metadata.currency = String(booking.currency);
  const resolvedMethod = method || booking.paymentMethod;
  if (resolvedMethod) metadata.method = String(resolvedMethod);
  if (Array.isArray(booking.tables) && booking.tables.length > 0) {
    metadata.table_count = booking.tables.length;
  }

  return recordInteractionSafe({
    action: "booking_complete",
    user_id: asObjectIdString(booking.userId),
    restaurant_id: booking.restaurantId ? String(booking.restaurantId) : null,
    source: "server",
    dedupe_key: `booking_complete:${String(booking._id)}`,
    metadata,
  });
};

export const trackBookingCancel = ({ booking, cancelledBy = "customer" } = {}) => {
  if (!booking || !booking._id) return Promise.resolve({ recorded: false, skipped: true });
  return recordInteractionSafe({
    action: "booking_cancel",
    user_id: asObjectIdString(booking.userId),
    restaurant_id: booking.restaurantId ? String(booking.restaurantId) : null,
    source: "server",
    dedupe_key: `booking_cancel:${String(booking._id)}`,
    metadata: {
      booking_id: String(booking._id),
      cancelled_by: cancelledBy === "staff" ? "staff" : "customer",
    },
  });
};
