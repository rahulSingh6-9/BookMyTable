import crypto from "crypto";

const CORRELATION_ID_PATTERN = /^[A-Za-z0-9_-]{8,64}$/;

export const createCorrelationId = () =>
  typeof crypto.randomUUID === "function" ? crypto.randomUUID() : crypto.randomBytes(16).toString("hex");

export const sanitizeCorrelationId = (value) => {
  const text = typeof value === "string" ? value.trim() : "";
  return CORRELATION_ID_PATTERN.test(text) ? text : null;
};

/** True only for the Node AI surface (`/api/ai` and its sub-routes). */
export const isAiApiPath = (req) => {
  const raw = typeof req?.originalUrl === "string" ? req.originalUrl : req?.url || "";
  const path = String(raw).split("?")[0];
  return path === "/api/ai" || path.startsWith("/api/ai/");
};
