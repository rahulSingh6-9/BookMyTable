import {
  chatWithAiService,
  streamChatWithAiService,
  getAiConversation,
  deleteAiConversation,
  listAiConversations,
  renameAiConversation,
  editAiMessage,
  regenerateAiMessage,
  submitAiMessageFeedback,
  getAiHealth,
  isInternalSecretValid,
  createCorrelationId,
  sanitizeCorrelationId,
  aiServiceConfig,
} from "../chat.service.js";
import { generateAvailability } from "../../availability/availability.service.js";

const resolveUserId = (req) => req.user?.id || req.user?._id || null;
const resolveCorrelationId = (req) =>
  sanitizeCorrelationId(req.correlationId) ||
  sanitizeCorrelationId(req.headers["x-correlation-id"]) ||
  createCorrelationId();

const cleanClientContext = (value) => {
  if (!value || typeof value !== "object") return undefined;
  const ctx = {};
  if (typeof value.city === "string" && value.city.trim()) ctx.city = value.city.trim();
  if (typeof value.area === "string" && value.area.trim()) ctx.area = value.area.trim();
  return ctx.city || ctx.area ? ctx : undefined;
};

/**
 * POST /api/ai/chat  (protected)
 * Identity is taken exclusively from the verified JWT (`req.user`).
 */
export const chatWithAssistant = async (req, res, next) => {
  try {
    const userId = resolveUserId(req);
    if (!userId) {
      return res.status(401).json({ success: false, message: "Authentication required" });
    }
    const correlationId = resolveCorrelationId(req);
    res.setHeader("X-Correlation-Id", correlationId);

    const conversationId = req.body.conversationId || null;
    const clientContext = cleanClientContext(req.body.clientContext);
    const attachments = Array.isArray(req.body.attachments) ? req.body.attachments : undefined;

    const data = await chatWithAiService({
      userId: String(userId),
      message: req.body.message,
      conversationId,
      clientContext,
      attachments,
      correlationId,
    });
    return res.status(200).json({
      success: true,
      message: "",
      data,
      meta: { correlationId },
    });
  } catch (error) {
    return next(error);
  }
};

/**
 * POST /api/ai/chat/stream  (protected)
 *
 * Proxies the FastAPI SSE stream (`status`, `restaurant`, `token`, `done`,
 * `error` events) to the browser without buffering.
 * - Identity comes exclusively from the verified JWT (`req.user`).
 * - Errors before the upstream stream opens keep the normal JSON error
 *   envelope via `next(error)` (so 401/404/429/503/504 behave like /chat).
 * - Errors after the stream opened are sent as a final `event: error` frame.
 * - A browser disconnect aborts the upstream request.
 */
export const streamChatWithAssistant = async (req, res, next) => {
  const userId = resolveUserId(req);
  if (!userId) {
    return res.status(401).json({ success: false, message: "Authentication required" });
  }
  const correlationId = resolveCorrelationId(req);
  res.setHeader("X-Correlation-Id", correlationId);

  const conversationId = req.body.conversationId || null;
  const clientContext = cleanClientContext(req.body.clientContext);
  const attachments = Array.isArray(req.body.attachments) ? req.body.attachments : undefined;

  const upstreamAbort = new AbortController();
  let clientGone = false;
  let opened = false;

  const onClientClose = () => {
    // `res` emits "close" after a normal `res.end()` too; only treat it as a
    // disconnect while the response is still writable.
    if (!res.writableEnded) {
      clientGone = true;
      upstreamAbort.abort();
    }
  };
  res.on("close", onClientClose);
  req.on("aborted", onClientClose);

  const openStream = () => {
    opened = true;
    res.status(200);
    res.setHeader("Content-Type", "text/event-stream; charset=utf-8");
    res.setHeader("Cache-Control", "no-cache, no-transform");
    res.setHeader("Connection", "keep-alive");
    res.setHeader("X-Accel-Buffering", "no");
    if (typeof res.flushHeaders === "function") res.flushHeaders();
  };

  const waitForDrain = () =>
    new Promise((resolve) => {
      const done = () => {
        res.off("drain", done);
        res.off("close", done);
        resolve();
      };
      res.once("drain", done);
      res.once("close", done);
    });

  try {
    await streamChatWithAiService({
      userId: String(userId),
      message: req.body.message,
      conversationId,
      clientContext,
      attachments,
      correlationId,
      signal: upstreamAbort.signal,
      onOpen: openStream,
      onChunk: async (chunk) => {
        if (clientGone || res.writableEnded) {
          const closed = new Error("Client closed request.");
          closed.code = "AI_CLIENT_CLOSED";
          closed.clientClosed = true;
          throw closed;
        }
        const flushed = res.write(chunk);
        if (!flushed) await waitForDrain();
      },
    });
    if (!res.writableEnded) res.end();
  } catch (error) {
    if (clientGone || error?.clientClosed || error?.code === "AI_CLIENT_CLOSED") {
      if (!res.writableEnded) res.end();
      return;
    }
    if (!opened) {
      return next(error);
    }
    // Headers are already committed as text/event-stream: report the failure
    // as a final SSE error frame with the same safe message contract.
    const code = error?.code || "AI_UNAVAILABLE";
    const message =
      error?.message || "The AI assistant is temporarily unavailable. Please try again in a moment.";
    if (!res.writableEnded) {
      res.write(
        `event: error\ndata: ${JSON.stringify({ success: false, code, message, correlationId })}\n\n`
      );
      res.end();
    }
    return undefined;
  } finally {
    res.off("close", onClientClose);
    req.off("aborted", onClientClose);
  }
  return undefined;
};

/**
 * GET /api/ai/conversations/:id  (protected, owner validated upstream)
 */
export const getConversation = async (req, res, next) => {
  try {
    const userId = resolveUserId(req);
    if (!userId) {
      return res.status(401).json({ success: false, message: "Authentication required" });
    }
    const correlationId = resolveCorrelationId(req);
    res.setHeader("X-Correlation-Id", correlationId);
    const data = await getAiConversation({
      userId: String(userId),
      conversationId: req.params.id,
      correlationId,
    });
    return res.status(200).json({ success: true, data, meta: { correlationId } });
  } catch (error) {
    return next(error);
  }
};

/**
 * GET /api/ai/conversations?q=&limit=  (protected, scoped to the JWT user)
 */
export const listConversations = async (req, res, next) => {
  try {
    const userId = resolveUserId(req);
    if (!userId) {
      return res.status(401).json({ success: false, message: "Authentication required" });
    }
    const correlationId = resolveCorrelationId(req);
    res.setHeader("X-Correlation-Id", correlationId);
    const data = await listAiConversations({
      userId: String(userId),
      query: req.query?.q || undefined,
      limit: req.query?.limit,
      correlationId,
    });
    return res.status(200).json({ success: true, data, meta: { correlationId } });
  } catch (error) {
    return next(error);
  }
};

/**
 * PATCH /api/ai/conversations/:id  (protected, owner validated upstream)
 */
export const renameConversation = async (req, res, next) => {
  try {
    const userId = resolveUserId(req);
    if (!userId) {
      return res.status(401).json({ success: false, message: "Authentication required" });
    }
    const correlationId = resolveCorrelationId(req);
    res.setHeader("X-Correlation-Id", correlationId);
    const data = await renameAiConversation({
      userId: String(userId),
      conversationId: req.params.id,
      title: req.body.title,
      correlationId,
    });
    return res.status(200).json({ success: true, data, meta: { correlationId } });
  } catch (error) {
    return next(error);
  }
};

/**
 * POST /api/ai/conversations/:id/messages/:messageId/edit  (protected)
 */
export const editMessage = async (req, res, next) => {
  try {
    const userId = resolveUserId(req);
    if (!userId) {
      return res.status(401).json({ success: false, message: "Authentication required" });
    }
    const correlationId = resolveCorrelationId(req);
    res.setHeader("X-Correlation-Id", correlationId);
    const data = await editAiMessage({
      userId: String(userId),
      conversationId: req.params.id,
      messageId: req.params.messageId,
      message: req.body.message,
      correlationId,
    });
    return res.status(200).json({ success: true, message: "", data, meta: { correlationId } });
  } catch (error) {
    return next(error);
  }
};

/**
 * POST /api/ai/conversations/:id/messages/:messageId/regenerate  (protected)
 */
export const regenerateMessage = async (req, res, next) => {
  try {
    const userId = resolveUserId(req);
    if (!userId) {
      return res.status(401).json({ success: false, message: "Authentication required" });
    }
    const correlationId = resolveCorrelationId(req);
    res.setHeader("X-Correlation-Id", correlationId);
    const data = await regenerateAiMessage({
      userId: String(userId),
      conversationId: req.params.id,
      messageId: req.params.messageId,
      correlationId,
    });
    return res.status(200).json({ success: true, message: "", data, meta: { correlationId } });
  } catch (error) {
    return next(error);
  }
};

/**
 * PUT /api/ai/conversations/:id/messages/:messageId/feedback  (protected)
 */
export const submitMessageFeedback = async (req, res, next) => {
  try {
    const userId = resolveUserId(req);
    if (!userId) {
      return res.status(401).json({ success: false, message: "Authentication required" });
    }
    const correlationId = resolveCorrelationId(req);
    res.setHeader("X-Correlation-Id", correlationId);
    const data = await submitAiMessageFeedback({
      userId: String(userId),
      conversationId: req.params.id,
      messageId: req.params.messageId,
      rating: req.body.rating,
      reason: req.body.reason,
      correlationId,
    });
    return res.status(200).json({ success: true, data, meta: { correlationId } });
  } catch (error) {
    return next(error);
  }
};

/**
 * DELETE /api/ai/conversations/:id  (protected, owner validated upstream)
 */
export const removeConversation = async (req, res, next) => {
  try {
    const userId = resolveUserId(req);
    if (!userId) {
      return res.status(401).json({ success: false, message: "Authentication required" });
    }
    const correlationId = resolveCorrelationId(req);
    res.setHeader("X-Correlation-Id", correlationId);
    const data = await deleteAiConversation({
      userId: String(userId),
      conversationId: req.params.id,
      correlationId,
    });
    return res.status(200).json({ success: true, data, meta: { correlationId } });
  } catch (error) {
    return next(error);
  }
};

/**
 * GET /api/ai/health  (protected)
 * Live Gemini probing (`probe=gemini|all`) is restricted to admin tokens to
 * avoid unnecessary provider calls from regular accounts.
 */
export const getHealth = async (req, res, next) => {
  try {
    const correlationId = resolveCorrelationId(req);
    res.setHeader("X-Correlation-Id", correlationId);
    const roles = Array.isArray(req.user?.roles) ? req.user.roles.map((r) => String(r).toLowerCase()) : [];
    const isAdmin = roles.includes("admin") || String(req.user?.role || "").toLowerCase() === "admin";
    const probe = isAdmin && ["gemini", "all"].includes(req.query?.probe) ? req.query.probe : undefined;
    const data = await getAiHealth({ correlationId, probe });
    return res.status(200).json({
      success: true,
      data,
      meta: { correlationId, aiServiceConfigured: aiServiceConfig().secretConfigured },
    });
  } catch (error) {
    return next(error);
  }
};

/* ------------------------------------------------------------------ */
/* Internal availability bridge (server-to-server, FastAPI -> Node)     */
/* ------------------------------------------------------------------ */

const internalAuth = (req, res, next) => {
  const provided = req.headers["x-internal-secret"];
  const { configured, valid } = isInternalSecretValid(Array.isArray(provided) ? provided[0] : provided);
  if (!configured) {
    return res.status(503).json({
      success: false,
      code: "AI_INTERNAL_AUTH_NOT_CONFIGURED",
      message: "Internal availability service is not configured.",
    });
  }
  if (!valid) {
    return res.status(401).json({ success: false, message: "Unauthorized" });
  }
  return next();
};

export const internalAvailabilityMiddleware = [internalAuth];

/**
 * GET /api/ai/internal/availability
 * Protected by the shared internal secret. Reuses the existing
 * `availability.service.generateAvailability` implementation unchanged.
 */
export const getInternalAvailability = async (req, res, next) => {
  try {
    const { branchSlug, date, guests, tableType } = req.query;
    const { tables, slots } = await generateAvailability(
      branchSlug,
      date,
      Number(guests),
      tableType || null
    );
    res.setHeader("Cache-Control", "no-store");
    return res.status(200).json({
      success: true,
      data: { tables, slots },
    });
  } catch (error) {
    if (!error.status) error.status = 503;
    if (!error.code) error.code = "AVAILABILITY_UNAVAILABLE";
    return next(error);
  }
};
