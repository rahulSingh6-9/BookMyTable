import Joi from "joi";
import {
  CLIENT_INTERACTION_ACTIONS,
  SERVER_ONLY_INTERACTION_ACTIONS,
} from "../../models/userInteraction.model.js";

export {
  CLIENT_INTERACTION_ACTIONS,
  SERVER_ONLY_INTERACTION_ACTIONS,
};

export const OBJECT_ID_PATTERN = /^[a-f0-9]{24}$/i;
export const RESTAURANT_REF_PATTERN = /^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$/;
export const ANONYMOUS_ID_PATTERN = /^[A-Za-z0-9_-]{8,64}$/;
export const CLIENT_EVENT_ID_PATTERN = /^[A-Za-z0-9_-]{8,64}$/;

// Actions for which the restaurant (branch) reference is mandatory
export const RESTAURANT_REQUIRED_ACTIONS = [
  "restaurant_view",
  "restaurant_card_click",
  "restaurant_details_open",
  "menu_item_view",
];

// Keys that must never be accepted from clients in `metadata`
const FORBIDDEN_METADATA_KEY_PATTERN =
  /(pass|token|secret|email|phone|card|payment|authorization|password|otp|cvv)/i;

const SAFE_METADATA_KEY_PATTERN = /^[A-Za-z][A-Za-z0-9_]{0,49}$/;
export const MAX_METADATA_KEYS = 25;
export const MAX_METADATA_STRING_LENGTH = 300;

/**
 * Validates client-supplied `metadata`: a flat object of primitives whose
 * keys are safe identifiers and contain no credential/PII-style fragments.
 * Returns a sanitized copy (trimmed strings, finite numbers, booleans).
 */
export const sanitizeInteractionMetadata = (value) => {
  if (value === undefined || value === null) return {};
  if (typeof value !== "object" || Array.isArray(value)) {
    const err = new Error("metadata must be a flat object");
    err.status = 400;
    err.code = "INVALID_METADATA";
    throw err;
  }

  const entries = Object.entries(value);
  if (entries.length > MAX_METADATA_KEYS) {
    const err = new Error(`metadata cannot contain more than ${MAX_METADATA_KEYS} keys`);
    err.status = 400;
    err.code = "INVALID_METADATA";
    throw err;
  }

  const clean = {};
  for (const [key, raw] of entries) {
    if (!SAFE_METADATA_KEY_PATTERN.test(key) || FORBIDDEN_METADATA_KEY_PATTERN.test(key)) {
      const err = new Error(`metadata key "${key}" is not allowed`);
      err.status = 400;
      err.code = "INVALID_METADATA";
      throw err;
    }

    if (raw === undefined || raw === null) continue;

    if (typeof raw === "string") {
      const trimmed = raw.trim();
      if (!trimmed) continue;
      if (trimmed.length > MAX_METADATA_STRING_LENGTH) {
        const err = new Error(`metadata.${key} exceeds ${MAX_METADATA_STRING_LENGTH} characters`);
        err.status = 400;
        err.code = "INVALID_METADATA";
        throw err;
      }
      clean[key] = trimmed;
    } else if (typeof raw === "number") {
      if (!Number.isFinite(raw)) {
        const err = new Error(`metadata.${key} must be a finite number`);
        err.status = 400;
        err.code = "INVALID_METADATA";
        throw err;
      }
      clean[key] = raw;
    } else if (typeof raw === "boolean") {
      clean[key] = raw;
    } else {
      const err = new Error(`metadata.${key} must be a string, number or boolean`);
      err.status = 400;
      err.code = "INVALID_METADATA";
      throw err;
    }
  }

  return clean;
};

const metadataSchema = Joi.object()
  .unknown(true)
  .max(MAX_METADATA_KEYS)
  .custom((value, helpers) => {
    try {
      return sanitizeInteractionMetadata(value);
    } catch (err) {
      return helpers.error("any.invalid", { message: err.message });
    }
  })
  .messages({
    "object.base": "metadata must be a flat object",
    "object.max": `metadata cannot contain more than ${MAX_METADATA_KEYS} keys`,
    "any.invalid": "metadata contains a key or value that is not allowed",
  });

/**
 * POST /api/interactions body schema.
 *
 * Identity fields (`user_id`, `source`, `timestamp`, `dedupe_key`) are
 * intentionally NOT part of this schema so `stripUnknown` removes any
 * client attempt to spoof them. Server-only actions are rejected here.
 */
export const createInteractionSchema = Joi.object({
  action: Joi.string()
    .valid(...CLIENT_INTERACTION_ACTIONS)
    .required()
    .messages({
      "any.only": "Unsupported or server-only interaction action",
      "any.required": "action is required",
    }),

  restaurant_id: Joi.string()
    .trim()
    .allow(null, "")
    .max(128)
    .pattern(RESTAURANT_REF_PATTERN)
    .when("action", {
      is: Joi.string().valid(...RESTAURANT_REQUIRED_ACTIONS),
      then: Joi.required().messages({
        "any.required": "restaurant_id is required for this action",
        "string.empty": "restaurant_id is required for this action",
      }),
      otherwise: Joi.optional(),
    })
    .messages({
      "string.pattern.base": "restaurant_id must be an ObjectId or slug",
    }),

  menu_item_id: Joi.string()
    .trim()
    .pattern(OBJECT_ID_PATTERN)
    .when("action", {
      is: "menu_item_view",
      then: Joi.required().messages({
        "any.required": "menu_item_id is required for menu_item_view",
      }),
      otherwise: Joi.optional(),
    })
    .allow(null, "")
    .messages({
      "string.pattern.base": "menu_item_id must be a valid ObjectId",
    }),

  search_query: Joi.string().trim().max(150).allow("", null).optional(),

  anonymous_id: Joi.string().trim().pattern(ANONYMOUS_ID_PATTERN).optional().messages({
    "string.pattern.base": "anonymous_id must be 8-64 characters of [A-Za-z0-9_-]",
  }),

  // Optional client-generated id (one per logical event) enabling idempotent retries
  client_event_id: Joi.string().trim().pattern(CLIENT_EVENT_ID_PATTERN).optional().messages({
    "string.pattern.base": "client_event_id must be 8-64 characters of [A-Za-z0-9_-]",
  }),

  metadata: metadataSchema.optional(),
});
