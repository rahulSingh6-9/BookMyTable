import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useAuth } from "@/context/AuthContext";
import { useLocationStore } from "@/store/useLocationStore";
import {
  AI_HISTORY_LIMIT,
  AI_MAX_MESSAGE_LENGTH,
  deleteAiConversation,
  editAiMessage,
  getAiConversation,
  getAiErrorMessage,
  isAiStreamingEnabled,
  isValidConversationId,
  isValidMessageId,
  listAiConversations,
  loadConversationIndex,
  regenerateAiMessage,
  removeConversationIndexEntry,
  renameAiConversation,
  saveConversationIndex,
  sendAiChatMessage,
  sendAiChatMessageStream,
  submitAiMessageFeedback,
  upsertConversationIndexEntry,
} from "@/services/aiChat.service";

let localIdCounter = 0;
const nextLocalId = (prefix) => {
  localIdCounter += 1;
  return `${prefix}-${Date.now()}-${localIdCounter}`;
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

const toAssistantMessage = (payload) => ({
  id: nextLocalId("assistant"),
  serverId: isValidMessageId(payload?.assistant_message_id)
    ? payload.assistant_message_id
    : null,
  role: "assistant",
  content: String(payload?.message || "").trim(),
  at: new Date().toISOString(),
  intent: payload?.intent || null,
  responseType: payload?.response_type || null,
  recommendations: Array.isArray(payload?.recommendations) ? payload.recommendations : [],
  menuItems: Array.isArray(payload?.menu_items) ? payload.menu_items : [],
  tables: Array.isArray(payload?.tables) ? payload.tables : [],
  timings: payload?.timings && typeof payload.timings === "object" ? payload.timings : null,
  availability:
    payload?.availability && typeof payload.availability === "object"
      ? payload.availability
      : null,
  bookingSummary:
    payload?.booking_summary && typeof payload.booking_summary === "object"
      ? payload.booking_summary
      : null,
  followUpQuestion: payload?.follow_up_question || null,
  followUpSuggestions: Array.isArray(payload?.follow_up_suggestions)
    ? payload.follow_up_suggestions.filter((item) => typeof item === "string")
    : [],
  preferences: payload?.preferences || null,
  metadata: payload?.metadata || null,
  feedback: null,
  streaming: false,
});

const fromServerMessages = (messages) =>
  (Array.isArray(messages) ? messages : [])
    .filter((item) => item && (item.role === "user" || item.role === "assistant"))
    .map((item) => ({
      id: nextLocalId(item.role),
      serverId: isValidMessageId(item.id) ? item.id : null,
      role: item.role,
      content: String(item.content || ""),
      at: item.at || new Date().toISOString(),
      intent: item.intent || null,
      responseType: typeof item.response_type === "string" ? item.response_type : null,
      recommendations: Array.isArray(item.recommendations) ? item.recommendations : [],
      menuItems: Array.isArray(item.menu_items) ? item.menu_items : [],
      tables: Array.isArray(item.tables) ? item.tables : [],
      timings: item.timings && typeof item.timings === "object" ? item.timings : null,
      availability:
        item.availability && typeof item.availability === "object" ? item.availability : null,
      bookingSummary:
        item.booking_summary && typeof item.booking_summary === "object"
          ? item.booking_summary
          : null,
      followUpQuestion: item.follow_up_question || null,
      followUpSuggestions: Array.isArray(item.follow_up_suggestions)
        ? item.follow_up_suggestions.filter((s) => typeof s === "string")
        : [],
      preferences: item.preferences || null,
      attachments: Array.isArray(item.attachments) ? item.attachments : [],
      metadata: item.metadata || null,
      feedback: normalizeFeedback(item.feedback),
    }));

const titleFromMessage = (message) => {
  const clean = String(message || "").replace(/\s+/g, " ").trim();
  if (!clean) return "Conversation";
  const short = clean.length > 58 ? `${clean.slice(0, 58)}…` : clean;
  return short[0].toUpperCase() + short.slice(1);
};

const filterLocalHistory = (entries, query) => {
  const needle = String(query || "").trim().toLowerCase();
  if (!needle) return entries;
  return entries.filter((entry) =>
    `${entry.title || ""} ${entry.preview || ""}`.toLowerCase().includes(needle)
  );
};

/**
 * State container for the AI Restaurant Discovery chat widget.
 * Handles optimistic sending, retry, streaming stop, history (list/search/
 * rename/delete/load), message actions (edit/regenerate/copy/feedback) and a
 * per-user local conversation index used as an offline fallback.
 */
export function useAiChat() {
  const { user, isLoggedIn } = useAuth();
  const userId = user?._id ? String(user._id) : null;
  const location = useLocationStore((state) => state.location);

  const [isOpen, setIsOpen] = useState(false);
  const [view, setView] = useState("chat"); // "chat" | "history"
  const [conversationId, setConversationId] = useState(null);
  const [messages, setMessages] = useState([]);
  const [isSending, setIsSending] = useState(false);
  const [isStreaming, setIsStreaming] = useState(false);
  const [streamStatus, setStreamStatus] = useState(null);
  const [error, setError] = useState(null);
  const [lastFailedMessage, setLastFailedMessage] = useState(null);
  const [history, setHistory] = useState([]);
  const [historyQuery, setHistoryQuery] = useState("");
  const [historyLoading, setHistoryLoading] = useState(false);
  const [historyBusyId, setHistoryBusyId] = useState(null);
  const [historyError, setHistoryError] = useState(null);
  const [isLoadingConversation, setIsLoadingConversation] = useState(false);
  const [pendingFeedback, setPendingFeedback] = useState({});

  const mountedRef = useRef(true);
  const requestSeqRef = useRef(0);
  const historySeqRef = useRef(0);
  const historyQueryRef = useRef("");
  const conversationIdRef = useRef(null);
  const messagesRef = useRef([]);
  const inFlightRef = useRef(false);
  const feedbackInFlightRef = useRef(new Set());
  const wasAuthenticatedRef = useRef(false);
  const abortRef = useRef(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      requestSeqRef.current += 1;
      historySeqRef.current += 1;
      abortRef.current?.abort?.();
      abortRef.current = null;
    };
  }, []);

  useEffect(() => {
    conversationIdRef.current = conversationId;
  }, [conversationId]);

  useEffect(() => {
    messagesRef.current = messages;
  }, [messages]);

  /**
   * Refresh the history list. The local index is shown immediately (offline /
   * older-backend fallback), then replaced by the server list when available.
   */
  const refreshHistory = useCallback(
    async (queryOverride) => {
      if (!userId) {
        setHistory([]);
        setHistoryLoading(false);
        return;
      }
      const rawQuery = queryOverride !== undefined ? queryOverride : historyQueryRef.current;
      const q = String(rawQuery ?? "").replace(/\s+/g, " ").trim().slice(0, 80);
      const seq = historySeqRef.current + 1;
      historySeqRef.current = seq;
      const local = loadConversationIndex(userId);
      setHistory(filterLocalHistory(local, q));
      setHistoryLoading(true);
      try {
        const result = await listAiConversations({ query: q, limit: AI_HISTORY_LIMIT });
        if (!mountedRef.current || historySeqRef.current !== seq) return;
        if (!q) saveConversationIndex(userId, result.conversations);
        setHistory(result.conversations);
      } catch {
        // Keep the local fallback already displayed; server listing is
        // best-effort so the sidebar still works if the endpoint is unavailable.
      } finally {
        if (mountedRef.current && historySeqRef.current === seq) {
          setHistoryLoading(false);
        }
      }
    },
    [userId]
  );

  // Reset all chat state when the signed-in user changes (logout/login).
  useEffect(() => {
    requestSeqRef.current += 1;
    historySeqRef.current += 1;
    abortRef.current?.abort?.();
    abortRef.current = null;
    inFlightRef.current = false;
    feedbackInFlightRef.current = new Set();
    historyQueryRef.current = "";
    setHistoryQuery("");
    setConversationId(null);
    conversationIdRef.current = null;
    setMessages([]);
    setError(null);
    setLastFailedMessage(null);
    setIsSending(false);
    setIsStreaming(false);
    setStreamStatus(null);
    setIsLoadingConversation(false);
    setHistoryBusyId(null);
    setHistoryError(null);
    setHistoryLoading(false);
    setPendingFeedback({});
    setView("chat");
    wasAuthenticatedRef.current = Boolean(isLoggedIn && userId);
    refreshHistory("");
  }, [userId, isLoggedIn, refreshHistory]);

  // If the user signs out while the panel is open, close the history view.
  useEffect(() => {
    if (!isLoggedIn) {
      setView("chat");
      setHistory([]);
      setHistoryBusyId(null);
      setHistoryError(null);
    }
  }, [isLoggedIn]);

  const openChat = useCallback(() => {
    setIsOpen(true);
    refreshHistory();
  }, [refreshHistory]);

  const closeChat = useCallback(() => setIsOpen(false), []);
  const toggleChat = useCallback(() => {
    setIsOpen((prev) => {
      if (!prev) refreshHistory();
      return !prev;
    });
  }, [refreshHistory]);

  const openHistoryView = useCallback(() => {
    historyQueryRef.current = "";
    setHistoryQuery("");
    setHistoryError(null);
    refreshHistory("");
    setView("history");
  }, [refreshHistory]);
  const openChatView = useCallback(() => setView("chat"), []);

  const searchHistory = useCallback(
    (rawQuery) => {
      const value = String(rawQuery ?? "").slice(0, 80);
      historyQueryRef.current = value;
      setHistoryQuery(value);
      setHistoryError(null);
      refreshHistory(value);
    },
    [refreshHistory]
  );

  const clientContext = useMemo(
    () => ({
      city: location?.city || "",
      area: location?.area || "",
    }),
    [location?.city, location?.area]
  );

  const resetConversationState = useCallback(() => {
    requestSeqRef.current += 1;
    abortRef.current?.abort?.();
    abortRef.current = null;
    inFlightRef.current = false;
    setConversationId(null);
    conversationIdRef.current = null;
    setMessages([]);
    setError(null);
    setLastFailedMessage(null);
    setIsSending(false);
    setIsStreaming(false);
    setStreamStatus(null);
    setIsLoadingConversation(false);
    setView("chat");
  }, []);

  const newConversation = useCallback(() => {
    resetConversationState();
  }, [resetConversationState]);

  const stopStreaming = useCallback(() => {
    abortRef.current?.abort?.();
  }, []);

  /** Keep the history list / local index in sync after a completed turn. */
  const updateHistoryAfterTurn = useCallback(
    (convId, promptText, assistantMessage, previousUserText = null) => {
      if (!userId || !isValidConversationId(convId)) return;
      const nowIso = new Date().toISOString();
      const entries = loadConversationIndex(userId);
      const existing = entries.find((entry) => entry.conversationId === convId);
      let title = existing?.title || titleFromMessage(promptText);
      if (
        previousUserText !== null &&
        existing &&
        existing.title === titleFromMessage(previousUserText)
      ) {
        // Mirror the server: an auto-generated title follows an edited first message.
        title = titleFromMessage(promptText);
      }
      historySeqRef.current += 1;
      setHistory(
        upsertConversationIndexEntry(userId, {
          conversationId: convId,
          title,
          preview: String(assistantMessage || "").slice(0, 120),
          updatedAt: nowIso,
        })
      );
    },
    [userId]
  );

  const sendMessage = useCallback(
    async (rawText, options = {}) => {
      const text = String(rawText ?? "").trim().slice(0, AI_MAX_MESSAGE_LENGTH);
      if (!text) return;
      if (isSending || inFlightRef.current) return;
      if (!isLoggedIn || !userId) {
        setError("Please sign in to chat with the assistant.");
        return;
      }

      const attachments = Array.isArray(options?.attachments)
        ? options.attachments.filter((a) => a && a.type === "restaurant" && a.restaurant_id)
        : [];

      const seq = requestSeqRef.current + 1;
      requestSeqRef.current = seq;
      inFlightRef.current = true;

      const userMessage = {
        id: nextLocalId("user"),
        serverId: null,
        role: "user",
        content: text,
        at: new Date().toISOString(),
        attachments,
        recommendations: [],
        followUpSuggestions: [],
      };

      setMessages((prev) => [...prev, userMessage]);
      setError(null);
      setLastFailedMessage(null);
      setIsSending(true);
      setView("chat");

      const activeConversationId = isValidConversationId(conversationIdRef.current)
        ? conversationIdRef.current
        : null;

      let controller = null;
      let streamAttempted = false;
      let sawStreamEvent = false;
      let assistantId = null;

      // Append (or update) the single in-progress assistant bubble. The bubble
      // is only created once real content (token or restaurant) arrives.
      const pendingAssistant = () => ({
        id: assistantId,
        serverId: null,
        role: "assistant",
        content: "",
        at: new Date().toISOString(),
        intent: null,
        responseType: null,
        recommendations: [],
        menuItems: [],
        tables: [],
        timings: null,
        availability: null,
        bookingSummary: null,
        followUpQuestion: null,
        followUpSuggestions: [],
        preferences: null,
        metadata: null,
        feedback: null,
        streaming: true,
      });

      const updateStreamingMessage = (updater) => {
        setMessages((prev) => {
          if (!prev.some((item) => item.id === assistantId)) {
            return [...prev, updater(pendingAssistant())];
          }
          return prev.map((item) => (item.id === assistantId ? updater(item) : item));
        });
      };

      // Shared completion path for the streaming and JSON transports.
      const finalizePayload = (payload, streamingId) => {
        if (payload.conversation_id) {
          setConversationId(payload.conversation_id);
          conversationIdRef.current = payload.conversation_id;
          updateHistoryAfterTurn(payload.conversation_id, text, payload.message);
        }

        const finalMessage = toAssistantMessage(payload);
        if (streamingId) finalMessage.id = streamingId;
        const userServerId = isValidMessageId(payload.user_message_id)
          ? payload.user_message_id
          : null;
        setMessages((prev) => {
          const withServerId = prev.map((item) =>
            item.id === userMessage.id && item.role === "user"
              ? { ...item, serverId: userServerId || item.serverId || null, failed: false }
              : item
          );
          if (streamingId && withServerId.some((item) => item.id === streamingId)) {
            return withServerId.map((item) => (item.id === streamingId ? finalMessage : item));
          }
          return [...withServerId, finalMessage];
        });
        setLastFailedMessage(null);
      };

      try {
        if (isAiStreamingEnabled()) {
          controller = typeof AbortController === "function" ? new AbortController() : null;
          abortRef.current = controller;
          streamAttempted = true;
          assistantId = nextLocalId("assistant");
          setIsStreaming(true);
          setStreamStatus("Connecting to the assistant");

          const payload = await sendAiChatMessageStream({
            message: text,
            conversationId: activeConversationId,
            clientContext,
            attachments: attachments.length > 0 ? attachments : undefined,
            signal: controller?.signal,
            onStatus: (data) => {
              if (!mountedRef.current || requestSeqRef.current !== seq) return;
              sawStreamEvent = true;
              const label =
                typeof data?.label === "string" && data.label.trim()
                  ? data.label.trim()
                  : "Working on your request";
              setStreamStatus(label);
            },
            onRestaurant: (data) => {
              if (!mountedRef.current || requestSeqRef.current !== seq) return;
              sawStreamEvent = true;
              const rec = data?.recommendation;
              if (!rec || typeof rec !== "object") return;
              const index =
                Number.isInteger(data?.index) && data.index >= 0 ? data.index : null;
              updateStreamingMessage((item) => {
                const next = Array.isArray(item.recommendations)
                  ? [...item.recommendations]
                  : [];
                if (index !== null) next[index] = rec;
                else next.push(rec);
                return { ...item, recommendations: next.filter(Boolean) };
              });
            },
            onToken: (data) => {
              if (!mountedRef.current || requestSeqRef.current !== seq) return;
              sawStreamEvent = true;
              const token = typeof data?.token === "string" ? data.token : "";
              if (!token) return;
              updateStreamingMessage((item) => ({
                ...item,
                content: `${item.content}${token}`,
              }));
            },
          });
          if (!mountedRef.current || requestSeqRef.current !== seq) return;
          finalizePayload(payload, assistantId);
          return;
        }

        const payload = await sendAiChatMessage({
          message: text,
          conversationId: activeConversationId,
          clientContext,
        });
        if (!mountedRef.current || requestSeqRef.current !== seq) return;
        finalizePayload(payload, null);
      } catch (err) {
        if (!mountedRef.current || requestSeqRef.current !== seq) return;

        if (streamAttempted) {
          const aborted = Boolean(
            err?.aborted ||
              err?.code === "AI_STREAM_ABORTED" ||
              controller?.signal?.aborted
          );
          if (aborted) {
            // User pressed Stop: keep whatever text already arrived, show no
            // error and never mark the local-only partial turn as saved.
            setMessages((prev) =>
              prev.flatMap((item) => {
                if (item.id !== assistantId) return [item];
                if (item.content) {
                  return [{ ...item, streaming: false, stopped: true, serverId: null }];
                }
                return [];
              })
            );
            setError(null);
            setLastFailedMessage(null);
            return;
          }

          const status = Number(err?.status);
          // Fall back to the JSON endpoint only when the streaming transport
          // itself is unavailable/failed before any event was received. HTTP
          // errors from a working backend (400/404/429/503/504) are reported as-is.
          const canFallBackToJson =
            !sawStreamEvent &&
            (!err?.status ||
              err?.code === "NETWORK_ERROR" ||
              err?.code === "AI_STREAM_UNSUPPORTED" ||
              status === 405 ||
              status === 501 ||
              (status === 404 &&
                err?.code !== "CONVERSATION_NOT_FOUND" &&
                err?.code !== "MESSAGE_NOT_FOUND"));

          if (canFallBackToJson) {
            setMessages((prev) => prev.filter((item) => item.id !== assistantId));
            setStreamStatus(null);
            setIsStreaming(false);
            try {
              const payload = await sendAiChatMessage({
                message: text,
                conversationId: activeConversationId,
                clientContext,
                attachments: attachments.length > 0 ? attachments : undefined,
              });
              if (!mountedRef.current || requestSeqRef.current !== seq) return;
              finalizePayload(payload, null);
              return;
            } catch (fallbackErr) {
              if (!mountedRef.current || requestSeqRef.current !== seq) return;
              setError(getAiErrorMessage(fallbackErr));
              setLastFailedMessage(text);
              setMessages((prev) =>
                prev.map((item) =>
                  item.id === userMessage.id ? { ...item, failed: true } : item
                )
              );
              return;
            }
          }

          // Failure after streaming started: discard the partial bubble; the
          // optimistic user bubble stays visible for retry (same as JSON errors).
          setMessages((prev) =>
            prev
              .filter((item) => item.id !== assistantId)
              .map((item) =>
                item.id === userMessage.id ? { ...item, failed: true } : item
              )
          );
          setError(getAiErrorMessage(err));
          setLastFailedMessage(text);
          return;
        }

        setError(getAiErrorMessage(err));
        setLastFailedMessage(text);
        // Mark the optimistic user bubble as failed (kept visible; retry re-sends).
        setMessages((prev) =>
          prev.map((item) =>
            item.id === userMessage.id ? { ...item, failed: true } : item
          )
        );
      } finally {
        if (controller && abortRef.current === controller) abortRef.current = null;
        inFlightRef.current = false;
        if (mountedRef.current && requestSeqRef.current === seq) {
          setIsSending(false);
          setIsStreaming(false);
          setStreamStatus(null);
        }
      }
    },
    [clientContext, isLoggedIn, isSending, updateHistoryAfterTurn, userId]
  );

  const retryLastMessage = useCallback(() => {
    if (!lastFailedMessage || isSending || inFlightRef.current) return;
    const text = lastFailedMessage;
    setLastFailedMessage(null);
    setError(null);
    // Remove the failed optimistic bubble before re-sending to avoid duplicates.
    setMessages((prev) => {
      const idx = [...prev].reverse().findIndex((item) => item.failed);
      if (idx === -1) return prev;
      const realIndex = prev.length - 1 - idx;
      return [...prev.slice(0, realIndex), ...prev.slice(realIndex + 1)];
    });
    sendMessage(text);
  }, [isSending, lastFailedMessage, sendMessage]);

  const dismissError = useCallback(() => {
    setError(null);
    setLastFailedMessage(null);
    setMessages((prev) => prev.map((item) => (item.failed ? { ...item, failed: false } : item)));
  }, []);

  const finalizeRewind = useCallback(
    (payload, targetUserLocalId, promptText, previousUserText = null) => {
      const convId = payload.conversation_id || conversationIdRef.current;
      if (isValidConversationId(convId)) {
        setConversationId(convId);
        conversationIdRef.current = convId;
        updateHistoryAfterTurn(convId, promptText, payload.message, previousUserText);
      }
      const finalMessage = toAssistantMessage(payload);
      const userServerId = isValidMessageId(payload.user_message_id)
        ? payload.user_message_id
        : null;
      setMessages((prev) => {
        const next = prev.map((item) =>
          item.id === targetUserLocalId && item.role === "user"
            ? { ...item, serverId: userServerId || item.serverId || null, failed: false }
            : item
        );
        return [...next, finalMessage];
      });
      setLastFailedMessage(null);
    },
    [updateHistoryAfterTurn]
  );

  const handleRewindFailure = useCallback(
    (err, snapshot) => {
      // Never delete or reset the active conversation on an edit/regenerate
      // failure; preserve the conversation id, history entry and messages.
      setMessages(snapshot);
      setError(getAiErrorMessage(err));
    },
    []
  );

  /** Edit a persisted user message and replace the reply generated from it. */
  const editMessage = useCallback(
    async (message, rawText) => {
      const text = String(rawText ?? "").trim().slice(0, AI_MAX_MESSAGE_LENGTH);
      if (!text) return false;
      if (!isLoggedIn || !userId) {
        setError("Please sign in to chat with the assistant.");
        return false;
      }
      const activeConversationId = conversationIdRef.current;
      const messageId = message?.serverId;
      if (
        message?.role !== "user" ||
        !isValidConversationId(activeConversationId) ||
        !isValidMessageId(messageId)
      ) {
        setError(
          "This message can't be edited. Reload the conversation and try again."
        );
        return false;
      }
      if (String(message.content ?? "").trim() === text) return true;
      if (inFlightRef.current || isSending) return false;
      if (abortRef.current) {
        abortRef.current.abort?.();
        abortRef.current = null;
      }
      const snapshot = messagesRef.current;
      const targetIndex = snapshot.findIndex((item) => item.id === message.id);
      if (targetIndex === -1) return false;

      const seq = requestSeqRef.current + 1;
      requestSeqRef.current = seq;
      inFlightRef.current = true;
      setError(null);
      setLastFailedMessage(null);
      setIsSending(true);
      setIsStreaming(false);
      setStreamStatus(null);
      setView("chat");
      // Optimistically rewrite the user bubble and drop every later message;
      // a snapshot restore rolls the UI back if the server rejects the edit.
      setMessages([
        ...snapshot.slice(0, targetIndex),
        { ...snapshot[targetIndex], content: text, failed: false },
      ]);

      try {
        const payload = await editAiMessage({
          conversationId: activeConversationId,
          messageId,
          message: text,
        });
        if (!mountedRef.current || requestSeqRef.current !== seq) return false;
        finalizeRewind(payload, message.id, text, String(message.content ?? ""));
        return true;
      } catch (err) {
        if (!mountedRef.current || requestSeqRef.current !== seq) return false;
        handleRewindFailure(err, snapshot, activeConversationId);
        return false;
      } finally {
        inFlightRef.current = false;
        if (mountedRef.current && requestSeqRef.current === seq) {
          setIsSending(false);
          setIsStreaming(false);
          setStreamStatus(null);
        }
      }
    },
    [finalizeRewind, handleRewindFailure, isLoggedIn, isSending, userId]
  );

  /** Regenerate an assistant reply without duplicating the user message. */
  const regenerateMessage = useCallback(
    async (message) => {
      if (!isLoggedIn || !userId) {
        setError("Please sign in to chat with the assistant.");
        return false;
      }
      const activeConversationId = conversationIdRef.current;
      const messageId = message?.serverId;
      if (
        message?.role !== "assistant" ||
        !isValidConversationId(activeConversationId) ||
        !isValidMessageId(messageId)
      ) {
        setError(
          "This reply can't be regenerated right now. Reload the conversation and try again."
        );
        return false;
      }
      if (inFlightRef.current || isSending) return false;
      if (abortRef.current) {
        abortRef.current.abort?.();
        abortRef.current = null;
      }
      const snapshot = messagesRef.current;
      const targetIndex = snapshot.findIndex((item) => item.id === message.id);
      if (targetIndex === -1) return false;
      let userIndex = -1;
      for (let i = targetIndex - 1; i >= 0; i -= 1) {
        if (snapshot[i]?.role === "user") {
          userIndex = i;
          break;
        }
      }
      if (userIndex === -1) return false;
      const promptText = String(snapshot[userIndex].content || "");
      const userLocalId = snapshot[userIndex].id;

      const seq = requestSeqRef.current + 1;
      requestSeqRef.current = seq;
      inFlightRef.current = true;
      setError(null);
      setLastFailedMessage(null);
      setIsSending(true);
      setIsStreaming(false);
      setStreamStatus(null);
      setView("chat");
      // Drop the old reply (and any later turns) while the new one is generated.
      setMessages(snapshot.slice(0, targetIndex));

      try {
        const payload = await regenerateAiMessage({
          conversationId: activeConversationId,
          messageId,
        });
        if (!mountedRef.current || requestSeqRef.current !== seq) return false;
        finalizeRewind(payload, userLocalId, promptText, null);
        return true;
      } catch (err) {
        if (!mountedRef.current || requestSeqRef.current !== seq) return false;
        handleRewindFailure(err, snapshot, activeConversationId);
        return false;
      } finally {
        inFlightRef.current = false;
        if (mountedRef.current && requestSeqRef.current === seq) {
          setIsSending(false);
          setIsStreaming(false);
          setStreamStatus(null);
        }
      }
    },
    [finalizeRewind, handleRewindFailure, isLoggedIn, isSending, userId]
  );

  /** Persist thumbs up/down (with optional negative reason) on a message. */
  const sendFeedback = useCallback(
    async (message, rating, rawReason) => {
      if (!userId) return false;
      const convId = conversationIdRef.current;
      const messageId = message?.serverId;
      if (
        message?.role !== "assistant" ||
        (rating !== "up" && rating !== "down") ||
        !isValidConversationId(convId) ||
        !isValidMessageId(messageId)
      ) {
        return false;
      }
      const current =
        messagesRef.current.find(
          (item) => item.role === "assistant" && item.serverId === messageId
        ) || message;
      const previous =
        current?.feedback && typeof current.feedback === "object" ? current.feedback : null;
      let cleanReason =
        rating === "down"
          ? String(rawReason ?? "").replace(/\s+/g, " ").trim().slice(0, 300)
          : "";
      // Clicking thumbs-down again without typing a new reason keeps the
      // existing reason instead of silently clearing it.
      if (!cleanReason && rating === "down" && previous?.rating === "down" && previous?.reason) {
        cleanReason = String(previous.reason).trim().slice(0, 300);
      }
      // Duplicate prevention: identical saved feedback is a no-op.
      if (previous && previous.rating === rating) {
        if (rating === "up") return true;
        if ((previous.reason || "") === cleanReason) return true;
      }
      const key = `${convId}:${messageId}`;
      if (feedbackInFlightRef.current.has(key)) return false;
      feedbackInFlightRef.current.add(key);
      setPendingFeedback((prev) => ({ ...prev, [key]: true }));
      const optimistic = {
        rating,
        reason: rating === "down" && cleanReason ? cleanReason : null,
        at: new Date().toISOString(),
        pending: true,
      };
      setMessages((prev) =>
        prev.map((item) =>
          item.role === "assistant" && item.serverId === messageId
            ? { ...item, feedback: optimistic }
            : item
        )
      );
      try {
        const result = await submitAiMessageFeedback({
          conversationId: convId,
          messageId,
          rating,
          reason: rating === "down" && cleanReason ? cleanReason : undefined,
        });
        if (!mountedRef.current) return false;
        const saved = {
          rating: result.rating,
          reason: result.reason ?? null,
          at: result.updatedAt || optimistic.at,
        };
        setMessages((prev) =>
          prev.map((item) =>
            item.role === "assistant" && item.serverId === messageId
              ? { ...item, feedback: saved }
              : item
          )
        );
        return true;
      } catch (err) {
        if (!mountedRef.current) return false;
        setMessages((prev) =>
          prev.map((item) =>
            item.role === "assistant" && item.serverId === messageId
              ? { ...item, feedback: previous }
              : item
          )
        );
        setError(getAiErrorMessage(err));
        return false;
      } finally {
        feedbackInFlightRef.current.delete(key);
        if (mountedRef.current) {
          setPendingFeedback((prev) => {
            if (!prev[key]) return prev;
            const next = { ...prev };
            delete next[key];
            return next;
          });
        }
      }
    },
    [userId]
  );

  const openConversation = useCallback(
    async (id) => {
      if (!userId || !isValidConversationId(id)) return;
      if (inFlightRef.current) return;
      const seq = requestSeqRef.current + 1;
      requestSeqRef.current = seq;
      setHistoryError(null);
      setHistoryBusyId(id);
      setIsLoadingConversation(true);
      try {
        const detail = await getAiConversation(id);
        if (!mountedRef.current || requestSeqRef.current !== seq) return;
        setConversationId(id);
        conversationIdRef.current = id;
        setMessages(fromServerMessages(detail.messages));
        setError(null);
        setLastFailedMessage(null);
        setView("chat");
        const entries = loadConversationIndex(userId);
        const existing = entries.find((entry) => entry.conversationId === id);
        historySeqRef.current += 1;
        setHistory(
          upsertConversationIndexEntry(userId, {
            conversationId: id,
            title:
              detail.title ||
              existing?.title ||
              titleFromMessage(detail.messages?.[0]?.content),
            preview: detail.messages?.[detail.messages.length - 1]?.content?.slice(0, 120) || "",
            updatedAt: detail.updated_at || new Date().toISOString(),
          })
        );
      } catch (err) {
        if (!mountedRef.current || requestSeqRef.current !== seq) return;
        const code = err?.data?.code;
        const status = Number(err?.status);
        if (status === 404 || code === "CONVERSATION_NOT_FOUND") {
          historySeqRef.current += 1;
          setHistory(removeConversationIndexEntry(userId, id));
          if (conversationIdRef.current === id) resetConversationState();
          setHistoryError("That conversation is no longer available and was removed from your history.");
        } else {
          setHistoryError(getAiErrorMessage(err));
        }
      } finally {
        if (mountedRef.current && requestSeqRef.current === seq) {
          setHistoryBusyId(null);
          setIsLoadingConversation(false);
        }
      }
    },
    [resetConversationState, userId]
  );

  const renameConversation = useCallback(
    async (id, rawTitle) => {
      if (!userId || !isValidConversationId(id)) return false;
      const title = String(rawTitle ?? "").replace(/\s+/g, " ").trim().slice(0, 80);
      if (!title) {
        setHistoryError("Please enter a title.");
        return false;
      }
      setHistoryError(null);
      setHistoryBusyId(id);
      try {
        const summary = await renameAiConversation(id, title);
        if (!mountedRef.current) return false;
        const entries = loadConversationIndex(userId);
        const existing = entries.find((entry) => entry.conversationId === id);
        historySeqRef.current += 1;
        setHistory(
          upsertConversationIndexEntry(userId, {
            conversationId: id,
            title: summary.title || title,
            preview: summary.preview || existing?.preview || "",
            updatedAt: summary.updatedAt || new Date().toISOString(),
          })
        );
        return true;
      } catch (err) {
        if (!mountedRef.current) return false;
        const status = Number(err?.status);
        const code = err?.data?.code;
        if (status === 404 || code === "CONVERSATION_NOT_FOUND") {
          historySeqRef.current += 1;
          setHistory(removeConversationIndexEntry(userId, id));
          setHistoryError("That conversation is no longer available and was removed from your history.");
          if (conversationIdRef.current === id) resetConversationState();
        } else {
          setHistoryError(getAiErrorMessage(err));
        }
        return false;
      } finally {
        if (mountedRef.current) {
          setHistoryBusyId((current) => (current === id ? null : current));
        }
      }
    },
    [resetConversationState, userId]
  );

  const deleteConversation = useCallback(
    async (id) => {
      if (!userId || !isValidConversationId(id)) return;
      setHistoryError(null);
      setHistoryBusyId(id);
      try {
        await deleteAiConversation(id);
      } catch (err) {
        // A 404 means it is already gone server-side — clean local state anyway.
        const status = Number(err?.status);
        const code = err?.data?.code;
        if (!(status === 404 || code === "CONVERSATION_NOT_FOUND")) {
          if (mountedRef.current) {
            setHistoryError(getAiErrorMessage(err));
            setHistoryBusyId(null);
          }
          return;
        }
      }
      if (!mountedRef.current) return;
      historySeqRef.current += 1;
      setHistory(removeConversationIndexEntry(userId, id));
      if (conversationIdRef.current === id) {
        resetConversationState();
        setView("history");
      }
      setHistoryBusyId(null);
    },
    [resetConversationState, userId]
  );

  return {
    isOpen,
    view,
    userId,
    conversationId,
    messages,
    isSending,
    isStreaming,
    streamStatus,
    error,
    lastFailedMessage,
    history,
    historyQuery,
    historyLoading,
    historyBusyId,
    historyError,
    isLoadingConversation,
    pendingFeedback,
    clientContext,
    openChat,
    closeChat,
    toggleChat,
    openHistoryView,
    openChatView,
    newConversation,
    sendMessage,
    stopStreaming,
    retryLastMessage,
    dismissError,
    openConversation,
    renameConversation,
    deleteConversation,
    searchHistory,
    editMessage,
    regenerateMessage,
    sendFeedback,
    refreshHistory,
  };
}

export default useAiChat;
