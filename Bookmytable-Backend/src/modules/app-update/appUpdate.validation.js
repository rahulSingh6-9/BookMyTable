import Joi from "joi";

const SHA256_HEX_PATTERN = /^[a-fA-F0-9]{64}$/;
const OBJECT_ID_PATTERN = /^[0-9a-fA-F]{24}$/;
const VERSION_NAME_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._+-]{0,39}$/;

const httpsUriValidator = (value, helpers) => {
  try {
    const parsed = new URL(value);
    if (parsed.protocol !== "https:") {
      return helpers.message("downloadUrl must use https://");
    }
    if (!parsed.hostname) {
      return helpers.message("downloadUrl must include a valid host");
    }
    return parsed.toString();
  } catch {
    return helpers.message("downloadUrl must be a valid HTTPS URL");
  }
};

export const checkUpdateQuerySchema = Joi.object({
  currentVersionCode: Joi.number().integer().min(1).required(),
  currentVersionName: Joi.string().trim().max(40).allow("", null).optional(),
}).unknown(false);

export const publishReleaseSchema = Joi.object({
  platform: Joi.string().valid("android").default("android"),
  versionName: Joi.string().trim().pattern(VERSION_NAME_PATTERN).required(),
  versionCode: Joi.number().integer().min(1).required(),
  downloadUrl: Joi.string().trim().max(2048).custom(httpsUriValidator).required(),
  releaseNotes: Joi.string().trim().max(4000).allow("").default(""),
  isMandatory: Joi.boolean().default(false),
  minSupportedVersionCode: Joi.number().integer().min(1).default(1),
  checksum: Joi.string().trim().pattern(SHA256_HEX_PATTERN).required(),
})
  .custom((value, helpers) => {
    if (value.minSupportedVersionCode > value.versionCode) {
      return helpers.message(
        "minSupportedVersionCode cannot be greater than versionCode"
      );
    }
    return value;
  })
  .unknown(false);

export const releaseIdParamSchema = Joi.object({
  id: Joi.string().pattern(OBJECT_ID_PATTERN).required(),
}).unknown(false);

export const listReleasesQuerySchema = Joi.object({
  platform: Joi.string().valid("android").default("android"),
  page: Joi.number().integer().min(1).default(1),
  limit: Joi.number().integer().min(1).max(100).default(20),
}).unknown(false);

export const activeReleaseQuerySchema = Joi.object({
  platform: Joi.string().valid("android").default("android"),
}).unknown(false);

export const validateBody = (schema) => (req, res, next) => {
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
      message: error.details[0]?.message || "Invalid release payload",
      errors: error.details.map((d) => ({
        field: d.path.join("."),
        message: d.message,
      })),
    });
  }
  req.body = value;
  next();
};

export const validateParams = (schema) => (req, res, next) => {
  const { error, value } = schema.validate(req.params, {
    abortEarly: false,
    stripUnknown: false,
    convert: true,
  });
  if (error) {
    return res.status(400).json({
      success: false,
      code: "VALIDATION_ERROR",
      message: error.details[0]?.message || "Invalid route parameters",
    });
  }
  req.params = value;
  next();
};

export const validateQueryExpress5 = (schema) => (req, res, next) => {
  const { error, value } = schema.validate(req.query, {
    abortEarly: false,
    stripUnknown: false,
    convert: true,
  });
  if (error) {
    return res.status(400).json({
      success: false,
      code: "VALIDATION_ERROR",
      message: error.details[0]?.message || "Invalid query parameters",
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
