import apiClient from "@/lib/api";

/**
 * =============================================================
 * AI RESTAURANT DISCOVERY ASSISTANT — CLIENT SERVICE
 * =============================================================
 * Talks ONLY to the Node backend proxy (`/api/ai/*`). The browser never sees
 * the FastAPI URL, the internal secret, or a `user_id` field: identity is
 * derived server-side from the verified JWT.
 *
 * The Node proxy responds with `{ success, data, meta }`, so every helper
 * unwraps `response.data.data`.
 */

// Client timeouts are intentionally longer than the Node proxy budgets
// (AI_CHAT_TIMEOUT_MS=140 s, AI_STREAM_TIMEOUT_MS=145 s) so the proxy's
// normalised timeout error is received instead of an aborted browser request.
export const AI_CHAT_TIMEOUT_MS = 150000;
export const AI_STREAM_TIMEOUT_MS = 155000;
export const AI_CONVERSATION_TIMEOUT_MS = 20000;
export const AI_MAX_MESSAGE_LENGTH = 2000;
export const AI_CONVERSATION_ID_RE = /^[A-Za-z0-9_-]{8,64}$/;
export const AI_MESSAGE_ID_RE = /^[A-Za-z0-9_-]{4,64}$/;
export const AI_HISTORY_STORAGE_PREFIX = "bmt_ai_conversation_index_v1";
export const AI_HISTORY_LIMIT = 20;

export const AI_SUGGESTED_PROMPTS = Object.freeze([
  "Find a romantic Italian dinner in Jaipur",
  "Best budget-friendly places in Kota",
  "Recommend something based on my taste",
  "Show me top-rated restaurants in Mumbai",
  "Check table availability for 4 this Friday",
  "Help me book a table for two tonight",
]);

export const AI_ERROR_MESSAGES = Object.freeze({
  AI_NOT_CONFIGURED:
    "The AI assistant isn't set up on this server yet. You can still browse and book restaurants normally.",
  AI_UNAVAILABLE:
    "The AI assistant is temporarily unavailable. Please try again in a moment — regular search and booking still work.",
  AI_TIMEOUT:
    "That took a little too long. Please try again — your message wasn't lost.",
  AI_RATE_LIMITED:
    "You're sending messages a bit quickly. Please wait a few seconds and try again.",
  CONVERSATION_NOT_FOUND:
    "That conversation is no longer available. Start a new chat to continue.",
  MESSAGE_NOT_FOUND:
    "That message is no longer available. Reload the conversation and try again.",
  VALIDATION_ERROR: "Please check your message and try again.",
  NETWORK_ERROR:
    "Couldn't reach BookMyTable. Check your connection and try again.",
  DEFAULT:
    "Something went wrong while talking to the assistant. Please try again.",
});

/** Validate a conversation id before using it in a URL. */
export const isValidConversationId = (value) =>
  typeof value === "string" && AI_CONVERSATION_ID_RE.test(value);

/** Validate a server-assigned message id before using it in a URL. */
export const isValidMessageId = (value) =>
  typeof value === "string" && AI_MESSAGE_ID_RE.test(value);

const invalidIdError = (message) => {
  const err = new Error(message);
  err.status = 400;
  err.data = { code: "VALIDATION_ERROR" };
  return err;
};

const malformedResponseError = () => {
  const err = new Error("Malformed AI response");
  err.code = "AI_UNAVAILABLE";
  return err;
};

/**
 * Map any error thrown by the shared api client into a friendly, stable
 * message. Never surfaces raw server/stack details to the user.
 */
export const getAiErrorMessage = (error) => {
  if (!error) return AI_ERROR_MESSAGES.DEFAULT;
  const code = error?.data?.code || error?.response?.data?.code;
  if (code && AI_ERROR_MESSAGES[code]) return AI_ERROR_MESSAGES[code];

  const status = Number(error?.status || error?.response?.status);
  if (status === 429) return AI_ERROR_MESSAGES.AI_RATE_LIMITED;
  if (status === 404) return AI_ERROR_MESSAGES.AI_UNAVAILABLE;
  if (status === 400 || status === 422) return AI_ERROR_MESSAGES.VALIDATION_ERROR;
  if (status === 401) {
    return "Your session has expired. Please sign in again to keep chatting.";
  }
  if (status === 503) return AI_ERROR_MESSAGES.AI_UNAVAILABLE;
  if (status === 504) return AI_ERROR_MESSAGES.AI_TIMEOUT;

  const rawCode = String(error?.code || error?.originalError?.code || "");
  const rawMessage = String(error?.message || "");
  if (
    rawCode === "ECONNABORTED" ||
    rawCode === "ETIMEDOUT" ||
    /timeout/i.test(rawMessage)
  ) {
    return AI_ERROR_MESSAGES.AI_TIMEOUT;
  }
  if (!error?.status && !error?.response) {
    return AI_ERROR_MESSAGES.NETWORK_ERROR;
  }
  return AI_ERROR_MESSAGES.DEFAULT;
};

const sanitizeClientContext = (ctx) => {
  if (!ctx || typeof ctx !== "object") return undefined;
  const out = {};
  if (typeof ctx.city === "string" && ctx.city.trim()) out.city = ctx.city.trim().slice(0, 80);
  if (typeof ctx.area === "string" && ctx.area.trim()) out.area = ctx.area.trim().slice(0, 120);
  return out.city || out.area ? out : undefined;
};

/** Normalize an assistant payload returned by chat / stream / edit / regenerate. */
const normalizeAssistantPayload = (data) => ({
  ...data,
  conversation_id: isValidConversationId(data.conversation_id) ? data.conversation_id : null,
  recommendations: Array.isArray(data.recommendations) ? data.recommendations : [],
  menu_items: Array.isArray(data.menu_items) ? data.menu_items : [],
  tables: Array.isArray(data.tables) ? data.tables : [],
  response_type: typeof data.response_type === "string" ? data.response_type : null,
  timings: data.timings && typeof data.timings === "object" ? data.timings : null,
  availability:
    data.availability && typeof data.availability === "object" ? data.availability : null,
  booking_summary:
    data.booking_summary && typeof data.booking_summary === "object" ? data.booking_summary : null,
  follow_up_question:
    typeof data.follow_up_question === "string" && data.follow_up_question.trim()
      ? data.follow_up_question
      : null,
  follow_up_suggestions: Array.isArray(data.follow_up_suggestions)
    ? data.follow_up_suggestions.filter((item) => typeof item === "string")
    : [],
  user_message_id: isValidMessageId(data.user_message_id) ? data.user_message_id : null,
  assistant_message_id: isValidMessageId(data.assistant_message_id)
    ? data.assistant_message_id
    : null,
});

const requireAssistantPayload = (response) => {
  const data = response?.data?.data;
  if (!data || typeof data !== "object" || typeof data.message !== "string") {
    throw malformedResponseError();
  }
  return normalizeAssistantPayload(data);
};

const sanitizeAttachments = (attachments) => {
  if (!Array.isArray(attachments) || attachments.length === 0) return undefined;
  const clean = attachments
    .filter((a) => a && typeof a === "object" && a.type === "restaurant" && a.restaurant_id)
    .slice(0, 3)
    .map((a) => {
      const out = {
        type: "restaurant",
        restaurant_id: String(a.restaurant_id).trim().slice(0, 64),
      };
      if (a.restaurant_name) out.restaurant_name = String(a.restaurant_name).trim().slice(0, 160);
      if (a.branch_id) out.branch_id = String(a.branch_id).trim().slice(0, 64);
      if (a.slug) out.slug = String(a.slug).trim().slice(0, 160);
      if (a.image) out.image = String(a.image).trim().slice(0, 500);
      if (a.city) out.city = String(a.city).trim().slice(0, 80);
      if (a.area) out.area = String(a.area).trim().slice(0, 120);
      return out;
    });
  return clean.length > 0 ? clean : undefined;
};

/** POST /api/ai/chat — send a message (optionally continuing a conversation). */
export const sendAiChatMessage = async ({
  message,
  conversationId = null,
  clientContext,
  attachments,
  signal,
} = {}) => {
  const text = String(message ?? "").trim();
  if (!text) throw new Error("Message is required");

  const body = { message: text.slice(0, AI_MAX_MESSAGE_LENGTH) };
  if (isValidConversationId(conversationId)) {
    body.conversationId = conversationId;
  }
  const context = sanitizeClientContext(clientContext);
  if (context) body.clientContext = context;
  const cleanAttachments = sanitizeAttachments(attachments);
  if (cleanAttachments) body.attachments = cleanAttachments;

  const response = await apiClient.post("/ai/chat", body, {
    timeout: AI_CHAT_TIMEOUT_MS,
    ...(signal ? { signal } : {}),
  });
  return requireAssistantPayload(response);
};

/* ------------------------------------------------------------------ */
/* SSE streaming (fetch + ReadableStream; EventSource cannot POST)      */
/* ------------------------------------------------------------------ */

const DEFAULT_API_BASE_URL = "http://localhost:5000/api";

const getApiBaseUrl = () => {
  const configured = import.meta?.env?.VITE_API_URL;
  return String(configured || DEFAULT_API_BASE_URL).replace(/\/+$/, "");
};

/**
 * Streaming is enabled by default in the browser and can be disabled with
 * `VITE_AI_STREAMING=false`. Under Vitest (`MODE === "test"`) it stays off
 * unless explicitly enabled, so tests that mock only the axios client remain
 * deterministic; streaming tests opt in with `vi.stubEnv("VITE_AI_STREAMING", "true")`.
 */
export const isAiStreamingEnabled = () => {
  const flag = String(import.meta?.env?.VITE_AI_STREAMING ?? "").toLowerCase();
  if (flag === "false") return false;
  if (flag === "true") return true;
  return import.meta?.env?.MODE !== "test";
};

const normalizeStreamErrorCode = (rawCode) => {
  const code = String(rawCode || "").trim();
  if (!code) return "AI_UNAVAILABLE";
  const upper = code.toUpperCase();
  if (AI_ERROR_MESSAGES[upper]) return upper;
  switch (code.toLowerCase()) {
    case "rate_limited":
      return "AI_RATE_LIMITED";
    case "conversation_not_found":
      return "CONVERSATION_NOT_FOUND";
    case "message_not_found":
      return "MESSAGE_NOT_FOUND";
    case "invalid_request":
    case "validation_error":
      return "VALIDATION_ERROR";
    case "ai_timeout":
      return "AI_TIMEOUT";
    case "unauthorized":
      return "AI_UNAVAILABLE";
    default:
      return upper;
  }
};

const makeAiError = (code, { status, message, data, aborted = false } = {}) => {
  const normalized = normalizeStreamErrorCode(code);
  const err = new Error(message || AI_ERROR_MESSAGES[normalized] || AI_ERROR_MESSAGES.DEFAULT);
  if (status !== undefined) err.status = status;
  err.code = normalized;
  err.data = { ...(data && typeof data === "object" ? data : {}), code: normalized };
  if (aborted) err.aborted = true;
  return err;
};

/**
 * Parse one raw SSE frame (comments/heartbeats return null). Exported for
 * unit tests; multi-line `data:` fields are joined with newlines.
 */
export const parseAiSseFrame = (rawFrame) => {
  if (typeof rawFrame !== "string" || !rawFrame.trim()) return null;
  let event = "message";
  const dataLines = [];
  for (const line of rawFrame.split(/\r?\n/)) {
    if (!line || line.startsWith(":")) continue;
    const sep = line.indexOf(":");
    const field = sep === -1 ? line : line.slice(0, sep);
    let value = sep === -1 ? "" : line.slice(sep + 1);
    if (value.startsWith(" ")) value = value.slice(1);
    if (field === "event") event = value.trim() || "message";
    else if (field === "data") dataLines.push(value);
  }
  if (dataLines.length === 0) return null;
  const raw = dataLines.join("\n");
  let data;
  try {
    data = JSON.parse(raw);
  } catch {
    data = { raw };
  }
  return { event, data };
};

const normalizeStreamDonePayload = (data) => {
  if (!data || typeof data !== "object" || typeof data.message !== "string") {
    throw makeAiError("AI_UNAVAILABLE", { status: 503, message: "Malformed AI stream response" });
  }
  return normalizeAssistantPayload(data);
};

const readBearerToken = () => {
  try {
    if (typeof window === "undefined" || !window.localStorage) return null;
    return window.localStorage.getItem("token");
  } catch {
    return null;
  }
};

/**
 * POST /api/ai/chat/stream — stream one assistant turn with `fetch` +
 * `ReadableStream` (SSE events: `status`, `restaurant`, `token`, `done`,
 * `error`). Resolves with the same normalized payload as `sendAiChatMessage`.
 *
 * - `onStatus({ stage, status, label })` — live workflow progress.
 * - `onRestaurant({ index, recommendation })` — grounded restaurant cards.
 * - `onToken({ token, index })` — incremental text pieces of the reply.
 * - `signal` aborts the request (stop button / unmount).
 * Errors are normalized to `{ status, code, data: { code }, aborted? }`.
 */
export const sendAiChatMessageStream = async ({
  message,
  conversationId = null,
  clientContext,
  attachments,
  signal,
  timeoutMs = AI_STREAM_TIMEOUT_MS,
  onStatus,
  onRestaurant,
  onToken,
} = {}) => {
  const text = String(message ?? "").trim();
  if (!text) throw new Error("Message is required");

  if (
    typeof fetch !== "function" ||
    typeof TextDecoder !== "function" ||
    typeof AbortController !== "function"
  ) {
    throw makeAiError("AI_STREAM_UNSUPPORTED", {
      status: 501,
      message: "Streaming is not supported in this browser.",
    });
  }

  const body = { message: text.slice(0, AI_MAX_MESSAGE_LENGTH) };
  if (isValidConversationId(conversationId)) body.conversationId = conversationId;
  const context = sanitizeClientContext(clientContext);
  if (context) body.clientContext = context;
  const cleanAttachments = sanitizeAttachments(attachments);
  if (cleanAttachments) body.attachments = cleanAttachments;

  const headers = { "Content-Type": "application/json", Accept: "text/event-stream" };
  const token = readBearerToken();
  if (token) headers.Authorization = `Bearer ${token}`;

  const controller = new AbortController();
  let timedOut = false;
  let callerAborted = Boolean(signal?.aborted);
  const onCallerAbort = () => {
    callerAborted = true;
    controller.abort();
  };
  if (signal) {
    if (signal.aborted) controller.abort();
    else signal.addEventListener("abort", onCallerAbort, { once: true });
  }
  const timer = setTimeout(
    () => {
      timedOut = true;
      controller.abort();
    },
    Math.max(1000, Number(timeoutMs) || AI_STREAM_TIMEOUT_MS)
  );

  const classifyAbort = () => {
    if (callerAborted) {
      return makeAiError("AI_STREAM_ABORTED", {
        status: 499,
        message: "Request cancelled.",
        aborted: true,
      });
    }
    if (timedOut) {
      return makeAiError("AI_TIMEOUT", {
        status: 504,
        message: "The AI assistant took too long to respond.",
      });
    }
    return makeAiError("AI_UNAVAILABLE", {
      status: 503,
      message: "The AI stream was interrupted.",
    });
  };

  try {
    let response;
    try {
      response = await fetch(`${getApiBaseUrl()}/ai/chat/stream`, {
        method: "POST",
        headers,
        body: JSON.stringify(body),
        signal: controller.signal,
      });
    } catch (error) {
      if (
        error?.name === "AbortError" ||
        error?.name === "TimeoutError" ||
        callerAborted ||
        timedOut
      ) {
        throw classifyAbort();
      }
      throw makeAiError("NETWORK_ERROR", { message: "Couldn't reach BookMyTable." });
    }

    if (!response.ok) {
      let parsed = null;
      try {
        const rawText = await response.text();
        parsed = rawText ? JSON.parse(rawText) : null;
      } catch {
        parsed = null;
      }
      const status = Number(response.status);
      const fallbackCode =
        status === 429
          ? "AI_RATE_LIMITED"
          : status === 404
            ? "AI_UNAVAILABLE"
            : status === 400 || status === 422
              ? "VALIDATION_ERROR"
              : status === 401
                ? "AI_UNAVAILABLE"
                : status === 504
                  ? "AI_TIMEOUT"
                  : "AI_UNAVAILABLE";
      const code = parsed && typeof parsed.code === "string" ? parsed.code : fallbackCode;
      throw makeAiError(code, {
        status: status === 422 ? 400 : status,
        message: parsed && typeof parsed.message === "string" ? parsed.message : undefined,
        data: parsed && typeof parsed === "object" ? parsed : undefined,
      });
    }

    const contentType = String(response.headers?.get?.("content-type") || "");
    const reader =
      response.body && typeof response.body.getReader === "function"
        ? response.body.getReader()
        : null;
    if (!contentType.toLowerCase().includes("text/event-stream") || !reader) {
      throw makeAiError("AI_UNAVAILABLE", {
        status: 503,
        message: "Streaming response was not available.",
      });
    }

    const decoder = new TextDecoder("utf-8");
    let buffer = "";
    let receivedDone = false;
    let finalPayload = null;

    const handleFrame = (rawFrame) => {
      const parsedFrame = parseAiSseFrame(rawFrame);
      if (!parsedFrame) return;
      const { event, data } = parsedFrame;
      if (!data || typeof data !== "object") return;
      if (event === "status") {
        onStatus?.(data);
        return;
      }
      if (event === "restaurant") {
        onRestaurant?.(data);
        return;
      }
      if (event === "token") {
        onToken?.(data);
        return;
      }
      if (event === "done") {
        finalPayload = normalizeStreamDonePayload(data);
        receivedDone = true;
        return;
      }
      if (event === "error") {
        const code = normalizeStreamErrorCode(data.code);
        const status =
          code === "AI_RATE_LIMITED"
            ? 429
            : code === "CONVERSATION_NOT_FOUND" || code === "MESSAGE_NOT_FOUND"
              ? 404
              : code === "VALIDATION_ERROR"
                ? 400
                : code === "AI_TIMEOUT"
                  ? 504
                  : 503;
        throw makeAiError(code, {
          status,
          message: typeof data.message === "string" ? data.message : undefined,
          data,
        });
      }
    };

    while (true) {
      let chunk;
      try {
        chunk = await reader.read();
      } catch (error) {
        if (error?.name === "AbortError" || callerAborted || timedOut) throw classifyAbort();
        throw makeAiError("AI_UNAVAILABLE", {
          status: 503,
          message: "The AI stream was interrupted.",
        });
      }
      if (chunk?.done) break;
      if (chunk?.value) buffer += decoder.decode(chunk.value, { stream: true });
      buffer = buffer.replace(/\r\n/g, "\n");
      let boundary = buffer.indexOf("\n\n");
      while (boundary !== -1) {
        const frame = buffer.slice(0, boundary);
        buffer = buffer.slice(boundary + 2);
        handleFrame(frame);
        boundary = buffer.indexOf("\n\n");
      }
    }

    buffer += decoder.decode();
    buffer = buffer.replace(/\r\n/g, "\n");
    if (buffer.trim()) handleFrame(buffer);

    if (receivedDone && finalPayload) return finalPayload;
    if (callerAborted || timedOut) throw classifyAbort();
    throw makeAiError("AI_UNAVAILABLE", {
      status: 503,
      message: "The AI stream ended unexpectedly.",
    });
  } finally {
    clearTimeout(timer);
    if (signal) signal.removeEventListener("abort", onCallerAbort);
  }
};

const normalizeFeedback = (value) => {
  if (!value || typeof value !== "object") return null;
  if (value.rating !== "up" && value.rating !== "down") return null;
  return {
    rating: value.rating,
    reason: typeof value.reason === "string" && value.reason.trim() ? value.reason : null,
    at: typeof value.at === "string" ? value.at : null,
  };
};

const normalizeStoredMessage = (item, index) => ({
  ...item,
  id: isValidMessageId(item?.id) ? item.id : `msg${String(index).padStart(4, "0")}`,
  role: item?.role,
  content: String(item?.content || ""),
  at: item?.at || null,
  intent: item?.intent || null,
  response_type: typeof item?.response_type === "string" ? item.response_type : null,
  recommendations: Array.isArray(item?.recommendations) ? item.recommendations : [],
  menu_items: Array.isArray(item?.menu_items) ? item.menu_items : [],
  tables: Array.isArray(item?.tables) ? item.tables : [],
  timings: item?.timings && typeof item.timings === "object" ? item.timings : null,
  availability: item?.availability && typeof item.availability === "object" ? item.availability : null,
  follow_up_question: item?.follow_up_question || null,
  follow_up_suggestions: Array.isArray(item?.follow_up_suggestions)
    ? item.follow_up_suggestions.filter((s) => typeof s === "string")
    : [],
  preferences: item?.preferences || null,
  metadata: item?.metadata || null,
  feedback: normalizeFeedback(item?.feedback),
});

/** GET /api/ai/conversations/:id — load an owned conversation from the server. */
export const getAiConversation = async (conversationId) => {
  if (!isValidConversationId(conversationId)) throw invalidIdError("Invalid conversation id");
  const response = await apiClient.get(
    `/ai/conversations/${encodeURIComponent(conversationId)}`,
    { timeout: AI_CONVERSATION_TIMEOUT_MS }
  );
  const data = response?.data?.data;
  if (!data || typeof data !== "object" || !Array.isArray(data.messages)) {
    throw malformedResponseError();
  }
  return {
    ...data,
    messages: data.messages.map(normalizeStoredMessage),
  };
};

const normalizeConversationSummary = (item) => {
  if (!item || typeof item !== "object") return null;
  const conversationId = isValidConversationId(item.conversation_id) ? item.conversation_id : null;
  if (!conversationId) return null;
  return {
    conversationId,
    title: String(item.title || "Conversation").slice(0, 80),
    preview: String(item.preview || "").slice(0, 120),
    messageCount: Number.isFinite(Number(item.message_count)) ? Number(item.message_count) : 0,
    createdAt: item.created_at || item.updated_at || new Date().toISOString(),
    updatedAt: item.updated_at || item.created_at || new Date().toISOString(),
  };
};

/** GET /api/ai/conversations?q=&limit= — server-backed history list + search. */
export const listAiConversations = async ({ query = "", limit = AI_HISTORY_LIMIT } = {}) => {
  const q = String(query ?? "").replace(/\s+/g, " ").trim().slice(0, 80);
  const params = {};
  if (q) params.q = q;
  const safeLimit = Math.max(1, Math.min(50, Number(limit) || AI_HISTORY_LIMIT));
  params.limit = safeLimit;
  const response = await apiClient.get("/ai/conversations", {
    params,
    timeout: AI_CONVERSATION_TIMEOUT_MS,
  });
  const data = response?.data?.data;
  if (!data || typeof data !== "object" || !Array.isArray(data.conversations)) {
    throw malformedResponseError();
  }
  return {
    conversations: data.conversations.map(normalizeConversationSummary).filter(Boolean),
    total: Number.isFinite(Number(data.total)) ? Number(data.total) : data.conversations.length,
    query: typeof data.query === "string" ? data.query : q || null,
  };
};

/** PATCH /api/ai/conversations/:id — rename an owned conversation. */
export const renameAiConversation = async (conversationId, rawTitle) => {
  if (!isValidConversationId(conversationId)) throw invalidIdError("Invalid conversation id");
  const title = String(rawTitle ?? "").replace(/\s+/g, " ").trim().slice(0, 80);
  if (!title) throw invalidIdError("Title is required");
  const response = await apiClient.patch(
    `/ai/conversations/${encodeURIComponent(conversationId)}`,
    { title },
    { timeout: AI_CONVERSATION_TIMEOUT_MS }
  );
  const data = response?.data?.data;
  if (!data || typeof data !== "object") throw malformedResponseError();
  return (
    normalizeConversationSummary({
      ...data,
      conversation_id: data.conversation_id || conversationId,
      title: data.title || title,
    }) || {
      conversationId,
      title,
      preview: "",
      messageCount: 0,
      createdAt: new Date().toISOString(),
      updatedAt: new Date().toISOString(),
    }
  );
};

/** DELETE /api/ai/conversations/:id — permanently delete the conversation. */
export const deleteAiConversation = async (conversationId) => {
  if (!isValidConversationId(conversationId)) throw invalidIdError("Invalid conversation id");
  const response = await apiClient.delete(
    `/ai/conversations/${encodeURIComponent(conversationId)}`,
    { timeout: AI_CONVERSATION_TIMEOUT_MS }
  );
  return response?.data?.data || { conversation_id: conversationId, deleted: true };
};

/**
 * POST /api/ai/conversations/:id/messages/:messageId/edit — edit a sent user
 * message, truncate the later history and regenerate the assistant reply.
 */
export const editAiMessage = async ({ conversationId, messageId, message } = {}) => {
  if (!isValidConversationId(conversationId)) throw invalidIdError("Invalid conversation id");
  if (!isValidMessageId(messageId)) throw invalidIdError("Invalid message id");
  const text = String(message ?? "").trim().slice(0, AI_MAX_MESSAGE_LENGTH);
  if (!text) throw invalidIdError("Message is required");
  const response = await apiClient.post(
    `/ai/conversations/${encodeURIComponent(conversationId)}/messages/${encodeURIComponent(
      messageId
    )}/edit`,
    { message: text },
    { timeout: AI_CHAT_TIMEOUT_MS }
  );
  return requireAssistantPayload(response);
};

/**
 * POST /api/ai/conversations/:id/messages/:messageId/regenerate — regenerate an
 * assistant reply without duplicating the user message.
 */
export const regenerateAiMessage = async ({ conversationId, messageId } = {}) => {
  if (!isValidConversationId(conversationId)) throw invalidIdError("Invalid conversation id");
  if (!isValidMessageId(messageId)) throw invalidIdError("Invalid message id");
  const response = await apiClient.post(
    `/ai/conversations/${encodeURIComponent(conversationId)}/messages/${encodeURIComponent(
      messageId
    )}/regenerate`,
    {},
    { timeout: AI_CHAT_TIMEOUT_MS }
  );
  return requireAssistantPayload(response);
};

/**
 * PUT /api/ai/conversations/:id/messages/:messageId/feedback — thumbs up/down
 * with an optional reason for negative feedback.
 */
export const submitAiMessageFeedback = async ({
  conversationId,
  messageId,
  rating,
  reason,
} = {}) => {
  if (!isValidConversationId(conversationId)) throw invalidIdError("Invalid conversation id");
  if (!isValidMessageId(messageId)) throw invalidIdError("Invalid message id");
  if (rating !== "up" && rating !== "down") throw invalidIdError("Invalid feedback rating");
  const body = { rating };
  const cleanReason = String(reason ?? "").replace(/\s+/g, " ").trim().slice(0, 300);
  if (rating === "down" && cleanReason) body.reason = cleanReason;
  const response = await apiClient.put(
    `/ai/conversations/${encodeURIComponent(conversationId)}/messages/${encodeURIComponent(
      messageId
    )}/feedback`,
    body,
    { timeout: AI_CONVERSATION_TIMEOUT_MS }
  );
  const data = response?.data?.data;
  if (!data || typeof data !== "object") throw malformedResponseError();
  const normalized = normalizeFeedback(data);
  if (!normalized) throw malformedResponseError();
  return {
    conversationId: isValidConversationId(data.conversation_id)
      ? data.conversation_id
      : conversationId,
    messageId: isValidMessageId(data.message_id) ? data.message_id : messageId,
    rating: normalized.rating,
    reason: normalized.reason,
    updatedAt: typeof data.updated_at === "string" ? data.updated_at : normalized.at,
  };
};

/** GET /api/ai/health — optional diagnostics (admin probe is ignored for non-admins). */
export const getAiHealth = async () => {
  const response = await apiClient.get("/ai/health", { timeout: AI_CONVERSATION_TIMEOUT_MS });
  return response?.data?.data || null;
};

/* ------------------------------------------------------------------ */
/* Local conversation index (history list)                             */
/* ------------------------------------------------------------------ */
/**
 * The public API contract exposes fetch/delete by conversation id but no
 * "list conversations" endpoint, so the sidebar keeps a small, per-user
 * index of recent conversation ids in localStorage. Conversation content is
 * ALWAYS loaded from the server (which enforces ownership), and the index is
 * keyed by the authenticated user id so switching accounts on a shared
 * browser never shows another user's titles.
 */
const storageKey = (userId) => `${AI_HISTORY_STORAGE_PREFIX}:${String(userId || "guest")}`;

const safeGetItem = (key) => {
  try {
    if (typeof window === "undefined" || !window.localStorage) return null;
    return window.localStorage.getItem(key);
  } catch {
    return null;
  }
};

const safeSetItem = (key, value) => {
  try {
    if (typeof window === "undefined" || !window.localStorage) return false;
    window.localStorage.setItem(key, value);
    return true;
  } catch {
    return false;
  }
};

const normalizeHistoryEntry = (entry) => {
  if (!entry || typeof entry !== "object") return null;
  if (!isValidConversationId(entry.conversationId)) return null;
  return {
    conversationId: entry.conversationId,
    title: String(entry.title || "Conversation").slice(0, 80),
    preview: String(entry.preview || "").slice(0, 120),
    updatedAt: entry.updatedAt || new Date().toISOString(),
  };
};

export const loadConversationIndex = (userId) => {
  const raw = safeGetItem(storageKey(userId));
  if (!raw) return [];
  try {
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed
      .map(normalizeHistoryEntry)
      .filter(Boolean)
      .sort((a, b) => String(b.updatedAt).localeCompare(String(a.updatedAt)))
      .slice(0, AI_HISTORY_LIMIT);
  } catch {
    return [];
  }
};

export const saveConversationIndex = (userId, entries) => {
  const clean = (Array.isArray(entries) ? entries : [])
    .map(normalizeHistoryEntry)
    .filter(Boolean)
    .slice(0, AI_HISTORY_LIMIT);
  safeSetItem(storageKey(userId), JSON.stringify(clean));
  return clean;
};

export const upsertConversationIndexEntry = (userId, entry) => {
  const normalized = normalizeHistoryEntry(entry);
  if (!normalized) return loadConversationIndex(userId);
  const existing = loadConversationIndex(userId).filter(
    (item) => item.conversationId !== normalized.conversationId
  );
  return saveConversationIndex(userId, [normalized, ...existing]);
};

export const removeConversationIndexEntry = (userId, conversationId) => {
  const remaining = loadConversationIndex(userId).filter(
    (item) => item.conversationId !== conversationId
  );
  return saveConversationIndex(userId, remaining);
};
