import mongoose from "mongoose";

/**
 * =========================================================
 * USER INTERACTION EVENT (analytics / personalization)
 * =========================================================
 * Append-only event log in the `user_interactions` collection.
 * - `timestamp` is the canonical event time stored in UTC (BSON Date).
 * - `source` distinguishes browser-reported events ("web") from
 *   trusted server-side events ("server") such as bookings/favorites.
 * - `dedupe_key` is only present on idempotent events; a unique partial
 *   index guarantees at-most-once persistence for the same key.
 * - No secrets / PII are stored in `metadata` (validated upstream).
 */

export const INTERACTION_ACTIONS = [
  // Client-reported (browser) events
  "restaurant_view",
  "restaurant_card_click",
  "restaurant_details_open",
  "restaurant_search",
  "search_filter_apply",
  "menu_item_view",
  // Server-reported (trusted) events
  "favorite_add",
  "favorite_remove",
  "booking_complete",
  "booking_cancel",
];

export const SERVER_ONLY_INTERACTION_ACTIONS = [
  "favorite_add",
  "favorite_remove",
  "booking_complete",
  "booking_cancel",
];

export const CLIENT_INTERACTION_ACTIONS = INTERACTION_ACTIONS.filter(
  (action) => !SERVER_ONLY_INTERACTION_ACTIONS.includes(action)
);

const userInteractionSchema = new mongoose.Schema(
  {
    action: {
      type: String,
      enum: INTERACTION_ACTIONS,
      required: true,
      index: true,
    },

    // Authenticated user (derived from verified JWT only — never from body)
    user_id: {
      type: mongoose.Schema.Types.ObjectId,
      ref: "User",
      default: null,
      index: true,
    },

    // Stable anonymous browser id (validated `[A-Za-z0-9_-]{8,64}`)
    anonymous_id: {
      type: String,
      default: null,
      trim: true,
    },

    // Restaurant branch id (or slug when only a slug is known to the browser)
    restaurant_id: {
      type: String,
      default: null,
      trim: true,
      maxlength: 128,
      index: true,
    },

    // Menu item id for `menu_item_view`
    menu_item_id: {
      type: String,
      default: null,
      trim: true,
    },

    // Trimmed search text for `restaurant_search`
    search_query: {
      type: String,
      default: null,
      trim: true,
      maxlength: 150,
    },

    // "web" = reported by the browser tracker, "server" = trusted backend hook
    source: {
      type: String,
      enum: ["web", "server"],
      required: true,
      default: "web",
      index: true,
    },

    // Flat primitive key/value pairs (filter context, item name, etc.)
    metadata: {
      type: mongoose.Schema.Types.Mixed,
      default: undefined,
    },

    // Present only for idempotent events (server hooks + client retries)
    dedupe_key: {
      type: String,
      default: undefined,
      trim: true,
      maxlength: 200,
    },

    // Canonical event time (UTC)
    timestamp: {
      type: Date,
      default: () => new Date(),
      required: true,
    },
  },
  {
    collection: "user_interactions",
    timestamps: true,
    minimize: true,
  }
);

// Recent activity per authenticated user
userInteractionSchema.index({ user_id: 1, timestamp: -1 });

// Recent activity per anonymous browser
userInteractionSchema.index({ anonymous_id: 1, timestamp: -1 });

// Restaurant-level analytics / personalization (views, clicks, favorites)
userInteractionSchema.index({ restaurant_id: 1, action: 1, timestamp: -1 });

// Action mix over time
userInteractionSchema.index({ action: 1, timestamp: -1 });

// Chronological scans (future aggregation / recommendation feature jobs)
userInteractionSchema.index({ timestamp: -1 });

// At-most-once persistence for deduped events (strings only; absent otherwise)
userInteractionSchema.index(
  { dedupe_key: 1 },
  {
    name: "uniq_dedupe_key_string",
    unique: true,
    partialFilterExpression: { dedupe_key: { $type: "string" } },
  }
);

const UserInteraction =
  mongoose.models.UserInteraction ||
  mongoose.model("UserInteraction", userInteractionSchema);

export default UserInteraction;
