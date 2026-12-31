import {
  createCorrelationId,
  isAiApiPath,
  sanitizeCorrelationId,
} from "../utils/correlation.js";

export const notFoundHandler = (req, res) => {
  res.status(404).json({
    success: false,
    message: `Path not found: ${req.method} ${req.originalUrl}`,
  });
};

export const errorHandler = (err, req, res, next) => {
  console.error("❌ [API Error]:", err.message || err);
  if (err.stack && process.env.NODE_ENV === "development") {
    console.error(err.stack);
  }

  const status = err.status || err.statusCode || 500;
  const aiRequest = isAiApiPath(req);
  let correlationId =
    sanitizeCorrelationId(req.correlationId) ||
    sanitizeCorrelationId(req.headers?.["x-correlation-id"]);
  if (aiRequest && !correlationId) {
    correlationId = createCorrelationId();
  }
  if (correlationId && !res.headersSent) {
    res.setHeader("X-Correlation-Id", correlationId);
  }

  res.status(status).json({
    success: false,
    // Additive machine-readable code (only present when set by a route/service).
    ...(err.code ? { code: err.code } : {}),
    message: err.message || "Internal Server Error",
    ...(aiRequest && correlationId ? { correlationId } : {}),
  });
};
