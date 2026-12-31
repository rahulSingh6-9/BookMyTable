import {
  createCorrelationId,
  isAiApiPath,
  sanitizeCorrelationId,
} from "../utils/correlation.js";

/**
 * Resolve one correlation ID per request, always echo it in the response
 * header, and add it to JSON error bodies only on the AI API surface so
 * existing non-AI error contracts stay unchanged.
 */
export const correlationMiddleware = (req, res, next) => {
  const correlationId =
    sanitizeCorrelationId(req.headers["x-correlation-id"]) || createCorrelationId();

  req.correlationId = correlationId;
  res.setHeader("X-Correlation-Id", correlationId);

  if (isAiApiPath(req)) {
    const originalJson = res.json.bind(res);
    res.json = (body) => {
      if (
        body &&
        typeof body === "object" &&
        !Array.isArray(body) &&
        body.success === false
      ) {
        return originalJson({ ...body, correlationId });
      }
      return originalJson(body);
    };
  }

  next();
};
