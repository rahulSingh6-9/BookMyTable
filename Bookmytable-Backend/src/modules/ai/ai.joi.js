import Joi from "joi";

export const CONVERSATION_ID_PATTERN = /^[A-Za-z0-9_-]{8,64}$/;
export const MESSAGE_ID_PATTERN = /^[A-Za-z0-9_-]{4,64}$/;
const BRANCH_SLUG_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._-]{0,159}$/;
const TABLE_TYPE_PATTERN = /^[A-Za-z0-9 _-]{1,40}$/;
const ISO_DATE_PATTERN = /^\d{4}-\d{2}-\d{2}$/;

const isValidIsoDate = (value) => {
  if (!ISO_DATE_PATTERN.test(value)) return false;
  const parsed = new Date(`${value}T00:00:00Z`);
  return !Number.isNaN(parsed.getTime()) && parsed.toISOString().slice(0, 10) === value;
};

/**
 * Strict body schema for POST /api/ai/chat.
 *
 * `.unknown(false)` combined with `validateAiBody` (stripUnknown: false) means
 * client-supplied identity fields such as `user_id` are rejected outright
 * instead of being silently trusted. Identity comes only from the verified JWT.
 */
export const chatAttachmentSchema = Joi.object({
  type: Joi.string().valid("restaurant").required(),
  restaurant_id: Joi.string().trim().min(1).max(64).required(),
  restaurant_name: Joi.string().trim().max(160).allow("", null),
  branch_id: Joi.string().trim().max(64).allow("", null),
  slug: Joi.string().trim().max(160).allow("", null),
  image: Joi.string().trim().max(500).allow("", null),
  city: Joi.string().trim().max(80).allow("", null),
  area: Joi.string().trim().max(120).allow("", null),
}).unknown(false);

export const chatBodySchema = Joi.object({
  message: Joi.string().trim().min(1).max(2000).required(),
  conversationId: Joi.string().pattern(CONVERSATION_ID_PATTERN).allow(null),
  clientContext: Joi.object({
    city: Joi.string().trim().max(80).allow("", null),
    area: Joi.string().trim().max(120).allow("", null),
  })
    .unknown(false)
    .allow(null),
  attachments: Joi.array().items(chatAttachmentSchema).max(3).allow(null),
})
  .unknown(false)
  .required();

export const conversationIdParamSchema = Joi.object({
  id: Joi.string().pattern(CONVERSATION_ID_PATTERN).required(),
}).unknown(false);

export const messageActionParamSchema = Joi.object({
  id: Joi.string().pattern(CONVERSATION_ID_PATTERN).required(),
  messageId: Joi.string().pattern(MESSAGE_ID_PATTERN).required(),
}).unknown(false);

/* Conversation management / message actions (strict bodies, identity from JWT) */
export const renameConversationBodySchema = Joi.object({
  title: Joi.string().trim().min(1).max(80).required(),
})
  .unknown(false)
  .required();

export const editMessageBodySchema = Joi.object({
  message: Joi.string().trim().min(1).max(2000).required(),
})
  .unknown(false)
  .required();

// Regeneration needs no client input; `{}` is the only accepted body.
export const regenerateMessageBodySchema = Joi.object({}).unknown(false).required();

export const feedbackBodySchema = Joi.object({
  rating: Joi.string().valid("up", "down").required(),
  reason: Joi.string().trim().max(300).allow("", null),
})
  .unknown(false)
  .required();

export const conversationListQuerySchema = Joi.object({
  q: Joi.string().trim().max(80).allow(""),
  limit: Joi.number().integer().min(1).max(50).default(20),
}).unknown(false);

export const internalAvailabilityQuerySchema = Joi.object({
  branchSlug: Joi.string().pattern(BRANCH_SLUG_PATTERN).required(),
  date: Joi.string()
    .custom((value, helpers) => {
      if (!isValidIsoDate(value)) return helpers.error("any.invalid");
      return value;
    }, "ISO date validation")
    .required(),
  guests: Joi.number().integer().min(1).max(50).required(),
  tableType: Joi.string().pattern(TABLE_TYPE_PATTERN).allow("", null),
}).unknown(false);

export const aiHealthQuerySchema = Joi.object({
  probe: Joi.string().valid("gemini", "all"),
}).unknown(true);

/**
 * Validate `req.body` without stripping unknown keys so extra fields are an
 * explicit 400 error (unlike the shared `validate` middleware which strips).
 */
export const validateAiBody = (schema) => (req, res, next) => {
  if (!req.body || typeof req.body !== "object" || Array.isArray(req.body)) {
    return res.status(400).json({
      success: false,
      code: "VALIDATION_ERROR",
      message: "Request body must be a JSON object",
    });
  }
  const { error, value } = schema.validate(req.body, {
    abortEarly: false,
    stripUnknown: false,
    convert: true,
  });
  if (error) {
    return res.status(400).json({
      success: false,
      code: "VALIDATION_ERROR",
      message: error.details[0]?.message || "Invalid request",
      errors: error.details.map((detail) => ({
        field: detail.path.join("."),
        message: detail.message,
      })),
    });
  }
  req.body = value;
  next();
};

export const validateParams = (schema, errorMessage = "Invalid conversation id") => (req, res, next) => {
  const { error, value } = schema.validate(req.params, {
    abortEarly: false,
    stripUnknown: false,
    convert: true,
  });
  if (error) {
    return res.status(400).json({
      success: false,
      code: "VALIDATION_ERROR",
      message: errorMessage,
    });
  }
  req.params = value;
  next();
};

/**
 * Query validator for AI routes. Mirrors the shared `validateQuery` contract
 * (validated, stripped value available as `req.query`) but is Express 5 safe:
 * `req.query` is a getter-only accessor there, so it is redefined as an own
 * value property instead of being assigned directly.
 */
export const validateAiQuery = (schema) => (req, res, next) => {
  const { error, value } = schema.validate(req.query, {
    abortEarly: false,
    stripUnknown: false,
    convert: true,
  });
  if (error) {
    return res.status(400).json({
      success: false,
      code: "VALIDATION_ERROR",
      message: "Invalid query parameters",
      errors: error.details.map((detail) => ({
        field: detail.path.join("."),
        message: detail.message,
      })),
    });
  }
  Object.defineProperty(req, "query", {
    value,
    writable: true,
    configurable: true,
    enumerable: true,
  });
  next();
};
