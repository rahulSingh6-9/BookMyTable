import crypto from "crypto";
import { env } from "../../config/env.js";
import { createCorrelationId, sanitizeCorrelationId } from "../../utils/correlation.js";

/**
 * Server-to-server client for the FastAPI AI Restaurant Discovery service.
 *
 * - The internal secret and user identity headers are only ever attached here
 *   (never exposed to the browser).
 * - Upstream failures are normalised into a stable `{ status, code, message }`
 *   error contract. Upstream 401/403 (internal misconfiguration) are surfaced
 *   as 503 so a browser session is never logged out by an AI service problem.
 */

const DEFAULT_UNAVAILABLE_MESSAGE =
  "The AI assistant is temporarily unavailable. Please try again in a moment — regular restaurant search and booking still work.";

const makeError = (status, code, message) => {
  const err = new Error(message);
  err.status = status;
  err.code = code;
  return err;
};

const getConfig = () => {
  const baseUrl = String(env.AI_SERVICE_URL || "").trim().replace(/\/+$/, "");
  const secret = String(env.AI_INTERNAL_SECRET || "").trim();
  // Defaults exceed FastAPI's worst-case turn (<= 140 s: 2 Gemini calls x 2
  // attempts x 30 s timeout + backoff + overhead) and health probe (<= 25 s).
  const chatTimeoutMs = Math.max(1000, Number(env.AI_CHAT_TIMEOUT_MS) || 140000);
  const streamTimeoutMs = Math.max(1000, Number(env.AI_STREAM_TIMEOUT_MS) || 145000);
  const healthTimeoutMs = Math.max(500, Number(env.AI_HEALTH_TIMEOUT_MS) || 30000);
  return { baseUrl, secret, chatTimeoutMs, streamTimeoutMs, healthTimeoutMs };
};

const safeParseJson = (text) => {
  if (!text) return null;
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
};

/** Keep only short, machine-safe error codes (lowercase snake_case). */
const sanitizeCode = (value, fallback) =>
  typeof value === "string" && /^[a-z][a-z0-9_]{1,48}$/.test(value) ? value : fallback;

/** Short single-line user-facing text only; never forward stack traces/dumps. */
const safeUpstreamText = (value, maxLength = 240) => {
  if (typeof value !== "string") return null;
  const cleaned = value.replace(/\s+/g, " ").trim();
  if (!cleaned || cleaned.length > maxLength) return null;
  return cleaned;
};

/**
 * Translate an upstream non-2xx JSON response into the stable browser error
 * contract. Shared by the JSON proxy and the SSE proxy so both behave alike.
 */
const upstreamHttpError = (status, parsed) => {
  const upstreamCode = parsed && typeof parsed.code === "string" ? parsed.code : null;
  const upstreamMessage = parsed && typeof parsed.message === "string" ? parsed.message : null;

  if (status === 404) {
    if (upstreamCode === "message_not_found") {
      return makeError(404, "MESSAGE_NOT_FOUND", "Message not found.");
    }
    if (upstreamCode === "conversation_not_found") {
      return makeError(404, "CONVERSATION_NOT_FOUND", "Conversation not found.");
    }
    return makeError(
      503,
      "AI_UNAVAILABLE",
      "This AI action is temporarily unavailable. Please try again."
    );
  }
  if (status === 400 || status === 422) {
    // FastAPI request validation errors use `detail`; never forward raw internals.
    const detailMessage =
      safeUpstreamText(upstreamMessage) ||
      (Array.isArray(parsed?.detail) ? "Please check your message and try again." : null) ||
      "Invalid AI request.";
    return makeError(400, sanitizeCode(upstreamCode, "VALIDATION_ERROR"), detailMessage);
  }
  if (status === 429) {
    return makeError(
      429,
      "AI_RATE_LIMITED",
      safeUpstreamText(upstreamMessage) || "Too many AI requests. Please wait a moment and try again."
    );
  }
  if (status === 401 || status === 403) {
    return makeError(503, "AI_UNAVAILABLE", DEFAULT_UNAVAILABLE_MESSAGE);
  }
  // Upstream 5xx/timeouts: use the stable user-safe message; only keep a
  // sanitised machine code so the client can still distinguish failure modes.
  return makeError(503, sanitizeCode(upstreamCode, "AI_UNAVAILABLE"), DEFAULT_UNAVAILABLE_MESSAGE);
};

/**
 * Low-level proxy request. Returns `{ status, data }` on upstream 2xx, or
 * throws an Error carrying `status`, `code` and a user-safe `message`.
 */
export const proxyAiRequest = async ({
  method = "GET",
  path,
  userId,
  body,
  correlationId,
  timeoutMs,
  query,
}) => {
  const { baseUrl, secret } = getConfig();
  if (!baseUrl || !secret) {
    throw makeError(
      503,
      "AI_NOT_CONFIGURED",
      "The AI assistant is not configured yet. Please try again later."
    );
  }
  if (!path || !path.startsWith("/ai/")) {
    throw makeError(500, "AI_PROXY_MISCONFIGURED", "AI service request is misconfigured.");
  }
  if (typeof fetch !== "function") {
    throw makeError(503, "AI_UNAVAILABLE", DEFAULT_UNAVAILABLE_MESSAGE);
  }

  let url;
  try {
    url = new URL(`${baseUrl}${path}`);
    if (query && typeof query === "object") {
      for (const [key, value] of Object.entries(query)) {
        if (value !== undefined && value !== null && value !== "") {
          url.searchParams.set(key, String(value));
        }
      }
    }
  } catch {
    throw makeError(503, "AI_UNAVAILABLE", DEFAULT_UNAVAILABLE_MESSAGE);
  }

  const headers = {
    Accept: "application/json",
    "X-Internal-Secret": secret,
  };
  if (userId) headers["X-User-Id"] = String(userId);
  if (correlationId) headers["X-Correlation-Id"] = String(correlationId);
  let payload;
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    payload = JSON.stringify(body);
  }

  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs || getConfig().chatTimeoutMs);
  let response;
  let text;
  try {
    response = await fetch(url, {
      method,
      headers,
      body: payload,
      signal: controller.signal,
    });
    text = await response.text();
  } catch (error) {
    const aborted = error?.name === "AbortError" || error?.name === "TimeoutError";
    if (aborted) {
      throw makeError(
        504,
        "AI_TIMEOUT",
        "The AI assistant took too long to respond. Please try again in a moment."
      );
    }
    throw makeError(503, "AI_UNAVAILABLE", DEFAULT_UNAVAILABLE_MESSAGE);
  } finally {
    clearTimeout(timer);
  }

  const parsed = safeParseJson(text);
  if (response.ok) {
    if (parsed === null) {
      throw makeError(503, "AI_UNAVAILABLE", DEFAULT_UNAVAILABLE_MESSAGE);
    }
    return { status: response.status, data: parsed };
  }

  throw upstreamHttpError(response.status, parsed);
};

/** Build the strict FastAPI chat body shared by JSON and SSE requests. */
const buildChatBody = ({ message, conversationId, clientContext, attachments }) => {
  const body = { message };
  if (conversationId) body.conversation_id = conversationId;
  if (clientContext && (clientContext.city || clientContext.area)) {
    body.client_context = {};
    if (clientContext.city) body.client_context.city = clientContext.city;
    if (clientContext.area) body.client_context.area = clientContext.area;
  }
  if (Array.isArray(attachments) && attachments.length > 0) {
    body.attachments = attachments
      .filter((a) => a && typeof a === "object" && a.type === "restaurant" && a.restaurant_id)
      .slice(0, 3)
      .map((a) => ({
        type: "restaurant",
        restaurant_id: String(a.restaurant_id).trim(),
        ...(a.restaurant_name ? { restaurant_name: String(a.restaurant_name).trim().slice(0, 160) } : {}),
        ...(a.branch_id ? { branch_id: String(a.branch_id).trim().slice(0, 64) } : {}),
        ...(a.slug ? { slug: String(a.slug).trim().slice(0, 160) } : {}),
        ...(a.image ? { image: String(a.image).trim().slice(0, 500) } : {}),
        ...(a.city ? { city: String(a.city).trim().slice(0, 80) } : {}),
        ...(a.area ? { area: String(a.area).trim().slice(0, 120) } : {}),
      }));
  }
  return body;
};

export const chatWithAiService = async ({ userId, message, conversationId, clientContext, attachments, correlationId }) => {
  const { chatTimeoutMs } = getConfig();
  const body = buildChatBody({ message, conversationId, clientContext, attachments });
  const { data } = await proxyAiRequest({
    method: "POST",
    path: "/ai/chat",
    userId,
    body,
    correlationId,
    timeoutMs: chatTimeoutMs,
  });
  return data;
};

/**
 * Stream one chat turn from FastAPI's SSE endpoint and forward raw SSE frames
 * to `onChunk(chunk)`.
 *
 * - `onOpen()` is called once the upstream confirms a 2xx `text/event-stream`
 *   response, just before the first chunk is forwarded. Errors raised *before*
 *   `onOpen` are normal `{ status, code, message }` errors (JSON response).
 * - Errors raised *after* `onOpen` (connection drop, timeout) reject and must be
 *   turned into a final `event: error` frame by the caller.
 * - `signal` aborts the upstream request when the browser disconnects.
 * - `onChunk` may return a promise (the controller awaits it for backpressure).
 */
export const streamChatWithAiService = async ({
  userId,
  message,
  conversationId,
  clientContext,
  attachments,
  correlationId,
  signal,
  onOpen,
  onChunk,
}) => {
  const { baseUrl, secret, streamTimeoutMs } = getConfig();
  if (!baseUrl || !secret) {
    throw makeError(
      503,
      "AI_NOT_CONFIGURED",
      "The AI assistant is not configured yet. Please try again later."
    );
  }
  if (typeof fetch !== "function") {
    throw makeError(503, "AI_UNAVAILABLE", DEFAULT_UNAVAILABLE_MESSAGE);
  }
  let url;
  try {
    url = new URL(`${baseUrl}/ai/chat/stream`);
  } catch {
    throw makeError(503, "AI_UNAVAILABLE", DEFAULT_UNAVAILABLE_MESSAGE);
  }

  const headers = {
    Accept: "text/event-stream",
    "Content-Type": "application/json",
    "X-Internal-Secret": secret,
  };
  if (userId) headers["X-User-Id"] = String(userId);
  if (correlationId) headers["X-Correlation-Id"] = String(correlationId);
  const payload = JSON.stringify(buildChatBody({ message, conversationId, clientContext, attachments }));

  const controller = new AbortController();
  let clientClosed = false;
  let timedOut = false;
  const onClientAbort = () => {
    clientClosed = true;
    controller.abort();
  };
  if (signal) {
    if (signal.aborted) onClientAbort();
    else signal.addEventListener("abort", onClientAbort, { once: true });
  }
  const timer = setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, streamTimeoutMs);
  const cleanup = () => {
    clearTimeout(timer);
    if (signal) signal.removeEventListener("abort", onClientAbort);
  };
  const abortError = () => {
    if (clientClosed) {
      const err = makeError(499, "AI_CLIENT_CLOSED", "Client closed request.");
      err.clientClosed = true;
      return err;
    }
    if (timedOut) {
      return makeError(
        504,
        "AI_TIMEOUT",
        "The AI assistant took too long to respond. Please try again in a moment."
      );
    }
    return makeError(503, "AI_UNAVAILABLE", DEFAULT_UNAVAILABLE_MESSAGE);
  };

  let response;
  try {
    response = await fetch(url, {
      method: "POST",
      headers,
      body: payload,
      signal: controller.signal,
    });
  } catch (error) {
    cleanup();
    const aborted = error?.name === "AbortError" || error?.name === "TimeoutError" || clientClosed || timedOut;
    if (aborted) throw abortError();
    throw makeError(503, "AI_UNAVAILABLE", DEFAULT_UNAVAILABLE_MESSAGE);
  }

  if (!response.ok) {
    let text = "";
    try {
      text = await response.text();
    } catch {
      text = "";
    }
    cleanup();
    throw upstreamHttpError(response.status, safeParseJson(text));
  }

  const contentType = String(response.headers.get("content-type") || "");
  if (!contentType.toLowerCase().includes("text/event-stream") || !response.body) {
    cleanup();
    try {
      await response.body?.cancel?.();
    } catch {
      // ignore body cancellation failures
    }
    throw makeError(503, "AI_UNAVAILABLE", DEFAULT_UNAVAILABLE_MESSAGE);
  }

  try {
    if (onOpen) await onOpen({ contentType, correlationId });
    const reader = response.body.getReader();
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      if (clientClosed) throw abortError();
      if (value && value.byteLength) {
        await onChunk(Buffer.from(value.buffer, value.byteOffset, value.byteLength));
      }
    }
    if (clientClosed) throw abortError();
    return { completed: true };
  } catch (error) {
    // Only our own normalised errors carry a string AI_* code; a DOMException
    // AbortError has a numeric `code` and must still map to timeout/closed.
    if (error?.clientClosed || (typeof error?.code === "string" && error.code.startsWith("AI_"))) {
      throw error;
    }
    cleanup();
    throw abortError();
  } finally {
    cleanup();
  }
};

export const getAiConversation = async ({ userId, conversationId, correlationId }) => {
  const { chatTimeoutMs } = getConfig();
  const { data } = await proxyAiRequest({
    method: "GET",
    path: `/ai/conversations/${encodeURIComponent(conversationId)}`,
    userId,
    correlationId,
    timeoutMs: chatTimeoutMs,
  });
  return data;
};

export const listAiConversations = async ({ userId, query, limit, correlationId }) => {
  const { chatTimeoutMs } = getConfig();
  const { data } = await proxyAiRequest({
    method: "GET",
    path: "/ai/conversations",
    userId,
    correlationId,
    timeoutMs: chatTimeoutMs,
    query: { q: query || undefined, limit: limit || undefined },
  });
  return data;
};

export const renameAiConversation = async ({ userId, conversationId, title, correlationId }) => {
  const { chatTimeoutMs } = getConfig();
  const { data } = await proxyAiRequest({
    method: "PATCH",
    path: `/ai/conversations/${encodeURIComponent(conversationId)}`,
    userId,
    body: { title },
    correlationId,
    timeoutMs: chatTimeoutMs,
  });
  return data;
};

export const editAiMessage = async ({ userId, conversationId, messageId, message, correlationId }) => {
  const { chatTimeoutMs } = getConfig();
  const { data } = await proxyAiRequest({
    method: "POST",
    path: `/ai/conversations/${encodeURIComponent(conversationId)}/messages/${encodeURIComponent(messageId)}/edit`,
    userId,
    body: { message },
    correlationId,
    timeoutMs: chatTimeoutMs,
  });
  return data;
};

export const regenerateAiMessage = async ({ userId, conversationId, messageId, correlationId }) => {
  const { chatTimeoutMs } = getConfig();
  const { data } = await proxyAiRequest({
    method: "POST",
    path: `/ai/conversations/${encodeURIComponent(conversationId)}/messages/${encodeURIComponent(messageId)}/regenerate`,
    userId,
    body: {},
    correlationId,
    timeoutMs: chatTimeoutMs,
  });
  return data;
};

export const submitAiMessageFeedback = async ({
  userId,
  conversationId,
  messageId,
  rating,
  reason,
  correlationId,
}) => {
  const { chatTimeoutMs } = getConfig();
  const body = { rating };
  if (rating === "down" && typeof reason === "string" && reason.trim()) body.reason = reason.trim();
  const { data } = await proxyAiRequest({
    method: "PUT",
    path: `/ai/conversations/${encodeURIComponent(conversationId)}/messages/${encodeURIComponent(messageId)}/feedback`,
    userId,
    body,
    correlationId,
    timeoutMs: chatTimeoutMs,
  });
  return data;
};

export const deleteAiConversation = async ({ userId, conversationId, correlationId }) => {
  const { chatTimeoutMs } = getConfig();
  const { data } = await proxyAiRequest({
    method: "DELETE",
    path: `/ai/conversations/${encodeURIComponent(conversationId)}`,
    userId,
    correlationId,
    timeoutMs: chatTimeoutMs,
  });
  return data;
};

export const getAiHealth = async ({ correlationId, probe }) => {
  const { healthTimeoutMs } = getConfig();
  const { data } = await proxyAiRequest({
    method: "GET",
    path: "/ai/health",
    correlationId,
    timeoutMs: healthTimeoutMs,
    query: probe ? { probe } : undefined,
  });
  return data;
};

/**
 * Constant-time internal secret comparison for the availability bridge.
 */
export const isInternalSecretValid = (provided) => {
  const expected = String(env.AI_INTERNAL_SECRET || "").trim();
  if (!expected) return { configured: false, valid: false };
  if (typeof provided !== "string" || !provided.trim()) {
    return { configured: true, valid: false };
  }
  const a = crypto.createHash("sha256").update(provided.trim()).digest();
  const b = crypto.createHash("sha256").update(expected).digest();
  return { configured: true, valid: crypto.timingSafeEqual(a, b) };
};

export { createCorrelationId, sanitizeCorrelationId };

export const aiServiceConfig = () => {
  const { baseUrl, secret, chatTimeoutMs, streamTimeoutMs, healthTimeoutMs } = getConfig();
  return {
    baseUrl,
    secretConfigured: Boolean(secret),
    chatTimeoutMs,
    streamTimeoutMs,
    healthTimeoutMs,
  };
};
