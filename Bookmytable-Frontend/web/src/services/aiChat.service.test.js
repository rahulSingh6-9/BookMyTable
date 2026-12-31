// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";

vi.mock("@/lib/api", () => ({
  default: {
    post: vi.fn(),
    get: vi.fn(),
    delete: vi.fn(),
  },
}));

import apiClient from "@/lib/api";
import {
  AI_CHAT_TIMEOUT_MS,
  AI_ERROR_MESSAGES,
  AI_SUGGESTED_PROMPTS,
  deleteAiConversation,
  getAiConversation,
  getAiErrorMessage,
  getAiHealth,
  isAiStreamingEnabled,
  isValidConversationId,
  loadConversationIndex,
  parseAiSseFrame,
  removeConversationIndexEntry,
  sendAiChatMessage,
  sendAiChatMessageStream,
  upsertConversationIndexEntry,
} from "./aiChat.service";

const createMemoryStorage = () => {
  const store = new Map();
  return {
    getItem: (key) => (store.has(key) ? store.get(key) : null),
    setItem: (key, value) => {
      store.set(key, String(value));
    },
    removeItem: (key) => {
      store.delete(key);
    },
    clear: () => {
      store.clear();
    },
    key: (index) => Array.from(store.keys())[index] ?? null,
    get length() {
      return store.size;
    },
  };
};

const ensureStorage = (name) => {
  try {
    if (typeof window !== "undefined" && window[name]) {
      window[name].setItem("__probe__", "1");
      window[name].removeItem("__probe__");
      return;
    }
  } catch {
    // fall through
  }
  Object.defineProperty(window, name, { value: createMemoryStorage(), configurable: true });
};

ensureStorage("localStorage");

describe("aiChat.service", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.localStorage.clear();
  });

  it("exposes non-empty suggested prompts and low-level error messages", () => {
    expect(AI_SUGGESTED_PROMPTS.length).toBeGreaterThanOrEqual(4);
    expect(AI_SUGGESTED_PROMPTS.every((p) => typeof p === "string" && p.length > 5)).toBe(true);
    expect(AI_ERROR_MESSAGES.AI_UNAVAILABLE).toMatch(/temporarily unavailable/i);
  });

  it("validates conversation ids", () => {
    expect(isValidConversationId("abc12345")).toBe(true);
    expect(isValidConversationId("short")).toBe(false);
    expect(isValidConversationId("bad/id")).toBe(false);
    expect(isValidConversationId("../../etc")).toBe(false);
    expect(isValidConversationId(null)).toBe(false);
  });

  it("sends a chat message to POST /ai/chat and unwraps the data envelope", async () => {
    apiClient.post.mockResolvedValue({
      data: {
        success: true,
        data: {
          conversation_id: "conv_12345678",
          message: "Try these places.",
          intent: "cuisine_search",
          preferences: {},
          recommendations: [{ restaurant_id: "r1", name: "Olive" }],
          follow_up_suggestions: ["Under ₹1000"],
        },
      },
    });

    const result = await sendAiChatMessage({
      message: "  Italian in Kota  ",
      conversationId: "conv_12345678",
      clientContext: { city: "Kota", area: "  ", lat: 1, lng: 2 },
    });

    expect(apiClient.post).toHaveBeenCalledTimes(1);
    const [url, body, config] = apiClient.post.mock.calls[0];
    expect(url).toBe("/ai/chat");
    expect(body).toEqual({
      message: "Italian in Kota",
      conversationId: "conv_12345678",
      clientContext: { city: "Kota" },
    });
    expect(body).not.toHaveProperty("user_id");
    expect(body).not.toHaveProperty("userId");
    expect(config.timeout).toBe(AI_CHAT_TIMEOUT_MS);
    expect(result.conversation_id).toBe("conv_12345678");
    expect(result.recommendations).toHaveLength(1);
    expect(result.follow_up_suggestions).toEqual(["Under ₹1000"]);
  });

  it("omits invalid conversation ids and blank client context", async () => {
    apiClient.post.mockResolvedValue({
      data: { success: true, data: { conversation_id: "conv_abcdefgh", message: "Hi", recommendations: [] } },
    });
    await sendAiChatMessage({
      message: "Hello",
      conversationId: "bad",
      clientContext: { city: "", area: "   " },
    });
    const [, body] = apiClient.post.mock.calls[0];
    expect(body).toEqual({ message: "Hello" });
  });

  it("rejects empty messages without calling the API", async () => {
    await expect(sendAiChatMessage({ message: "   " })).rejects.toThrow(/required/i);
    expect(apiClient.post).not.toHaveBeenCalled();
  });

  it("rejects malformed upstream responses", async () => {
    apiClient.post.mockResolvedValue({ data: { success: true, data: { nope: true } } });
    await expect(sendAiChatMessage({ message: "Hello" })).rejects.toMatchObject({
      code: "AI_UNAVAILABLE",
    });
  });

  it("normalizes conversation history messages", async () => {
    apiClient.get.mockResolvedValue({
      data: {
        success: true,
        data: {
          conversation_id: "conv_12345678",
          title: "Italian in Kota",
          messages: [
            { role: "user", content: "Italian in Kota", at: "2026-01-01T00:00:00Z", recommendations: [] },
            {
              role: "assistant",
              content: "Here you go",
              at: "2026-01-01T00:00:02Z",
              recommendations: [{ restaurant_id: "r1", name: "Olive" }],
              follow_up_question: "Want a cheaper option?",
            },
          ],
        },
      },
    });
    const detail = await getAiConversation("conv_12345678");
    expect(apiClient.get).toHaveBeenCalledWith("/ai/conversations/conv_12345678", expect.any(Object));
    expect(detail.messages).toHaveLength(2);
    expect(detail.messages[1].recommendations).toHaveLength(1);
    expect(detail.messages[1].follow_up_question).toBe("Want a cheaper option?");
  });

  it("rejects invalid conversation ids for get/delete", async () => {
    await expect(getAiConversation("x")).rejects.toMatchObject({ status: 400 });
    await expect(deleteAiConversation("../bad")).rejects.toMatchObject({ status: 400 });
    expect(apiClient.get).not.toHaveBeenCalled();
    expect(apiClient.delete).not.toHaveBeenCalled();
  });

  it("calls DELETE /ai/conversations/:id and health endpoint", async () => {
    apiClient.delete.mockResolvedValue({
      data: { success: true, data: { conversation_id: "conv_12345678", deleted: true } },
    });
    const deleted = await deleteAiConversation("conv_12345678");
    expect(deleted.deleted).toBe(true);
    expect(apiClient.delete).toHaveBeenCalledWith(
      "/ai/conversations/conv_12345678",
      expect.any(Object)
    );

    apiClient.get.mockResolvedValue({ data: { success: true, data: { status: "ok" } } });
    const health = await getAiHealth();
    expect(health.status).toBe("ok");
    expect(apiClient.get).toHaveBeenCalledWith("/ai/health", expect.any(Object));
  });

  it("maps backend error codes and HTTP statuses to friendly messages", () => {
    expect(getAiErrorMessage({ data: { code: "AI_RATE_LIMITED" } })).toBe(
      AI_ERROR_MESSAGES.AI_RATE_LIMITED
    );
    expect(getAiErrorMessage({ status: 404 })).toBe(AI_ERROR_MESSAGES.AI_UNAVAILABLE);
    expect(getAiErrorMessage({ status: 404, data: { code: "CONVERSATION_NOT_FOUND" } })).toBe(
      AI_ERROR_MESSAGES.CONVERSATION_NOT_FOUND
    );
    expect(getAiErrorMessage({ status: 400 })).toBe(AI_ERROR_MESSAGES.VALIDATION_ERROR);
    expect(getAiErrorMessage({ status: 503 })).toBe(AI_ERROR_MESSAGES.AI_UNAVAILABLE);
    expect(getAiErrorMessage({ status: 504 })).toBe(AI_ERROR_MESSAGES.AI_TIMEOUT);
    expect(getAiErrorMessage({ code: "ECONNABORTED" })).toBe(AI_ERROR_MESSAGES.AI_TIMEOUT);
    expect(getAiErrorMessage({ message: "Network Error" })).toBe(AI_ERROR_MESSAGES.NETWORK_ERROR);
    expect(getAiErrorMessage({ status: 500 })).toBe(AI_ERROR_MESSAGES.DEFAULT);
    expect(getAiErrorMessage(null)).toBe(AI_ERROR_MESSAGES.DEFAULT);
  });

  it("never leaks upstream messages in mapped errors", () => {
    const message = getAiErrorMessage({
      status: 500,
      data: { code: "SOMETHING_INTERNAL", message: "Traceback at line 42 in secret.py" },
    });
    expect(message).not.toMatch(/Traceback|secret\.py/);
  });

  it("maintains a per-user local conversation index capped at 20 entries", () => {
    for (let i = 0; i < 25; i += 1) {
      upsertConversationIndexEntry("user-a", {
        conversationId: `conv_${String(i).padStart(8, "0")}`,
        title: `Chat ${i}`,
        preview: "preview",
        updatedAt: new Date(2026, 0, i + 1).toISOString(),
      });
    }
    const list = loadConversationIndex("user-a");
    expect(list).toHaveLength(20);
    expect(list[0].title).toBe("Chat 24");
    // Other users never see user-a's index
    expect(loadConversationIndex("user-b")).toEqual([]);

    // Upserting an existing conversation moves it to the top without duplicating
    upsertConversationIndexEntry("user-a", {
      conversationId: "conv_00000005",
      title: "Updated chat",
      updatedAt: new Date(2027, 0, 1).toISOString(),
    });
    const updated = loadConversationIndex("user-a");
    expect(updated.filter((e) => e.conversationId === "conv_00000005")).toHaveLength(1);
    expect(updated[0].title).toBe("Updated chat");

    const remaining = removeConversationIndexEntry("user-a", "conv_00000005");
    expect(remaining.some((e) => e.conversationId === "conv_00000005")).toBe(false);
  });

  it("ignores malformed conversation index storage", () => {
    window.localStorage.setItem("bmt_ai_conversation_index_v1:user-x", "{not-json");
    expect(loadConversationIndex("user-x")).toEqual([]);
    window.localStorage.setItem(
      "bmt_ai_conversation_index_v1:user-x",
      JSON.stringify([{ conversationId: "bad", title: "x" }, { conversationId: "conv_12345678", title: "ok" }])
    );
    const list = loadConversationIndex("user-x");
    expect(list).toHaveLength(1);
    expect(list[0].conversationId).toBe("conv_12345678");
  });
});

/* ------------------------------------------------------------------ */
/* SSE streaming client                                               */
/* ------------------------------------------------------------------ */

const encoder = new TextEncoder();

/** Build a fetch-Response-like object backed by an array of byte chunks. */
const sseResponse = (chunks, { status = 200, ok = true, contentType = "text/event-stream" } = {}) => {
  const queue = chunks.map((chunk) => (typeof chunk === "string" ? encoder.encode(chunk) : chunk));
  let index = 0;
  return {
    ok,
    status,
    headers: {
      get: (name) => (String(name).toLowerCase() === "content-type" ? contentType : null),
    },
    body: {
      getReader: () => ({
        read: async () => {
          if (index < queue.length) return { done: false, value: queue[index++] };
          return { done: true, value: undefined };
        },
        cancel: async () => {},
      }),
    },
    text: async () => chunks.map((c) => (typeof c === "string" ? c : "")).join(""),
  };
};

const frame = (event, data) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;

const donePayload = (overrides = {}) => ({
  conversation_id: "conv_abcdefgh",
  message: "I found Olive & Ember for you.",
  intent: "cuisine_search",
  preferences: { city: "Jaipur", cuisines: ["Italian"] },
  recommendations: [{ restaurant_id: "r1", name: "Olive & Ember" }],
  follow_up_question: "Want availability?",
  follow_up_suggestions: ["Check availability"],
  sources: [],
  metadata: { rag_used: false, degraded: false },
  ...overrides,
});

describe("aiChat.service streaming", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.localStorage.clear();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
  });

  it("parses SSE frames, ignores heartbeats and joins multi-line data", () => {
    expect(parseAiSseFrame(": keep-alive")).toBeNull();
    expect(parseAiSseFrame("")).toBeNull();
    expect(
      parseAiSseFrame('event: token\ndata: {"token":"hi ","index":0}')
    ).toEqual({ event: "token", data: { token: "hi ", index: 0 } });
    expect(parseAiSseFrame('event: token\ndata: {"token":\ndata: "split"}')).toEqual({
      event: "token",
      data: { token: "split" },
    });
    expect(parseAiSseFrame("data: not-json").data).toEqual({ raw: "not-json" });
    expect(parseAiSseFrame('event: done\ndata: {"ok":true}')).toEqual({
      event: "done",
      data: { ok: true },
    });
    expect(parseAiSseFrame("event: done")).toBeNull();
  });

  it("is enabled by default outside test mode and can be toggled with VITE_AI_STREAMING", () => {
    expect(isAiStreamingEnabled()).toBe(false);
    vi.stubEnv("VITE_AI_STREAMING", "true");
    expect(isAiStreamingEnabled()).toBe(true);
    vi.stubEnv("VITE_AI_STREAMING", "false");
    expect(isAiStreamingEnabled()).toBe(false);
    vi.stubEnv("VITE_AI_STREAMING", "");
    vi.stubEnv("MODE", "production");
    expect(isAiStreamingEnabled()).toBe(true);
  });

  it("streams status/restaurant/token/done via fetch + ReadableStream and sends the bearer token", async () => {
    window.localStorage.setItem("token", "jwt-test-token");
    const payload = donePayload();
    const status = frame("status", { stage: "discover", status: "completed", label: "Searching verified restaurants" });
    const restaurant = frame("restaurant", { index: 0, recommendation: { restaurant_id: "r1", name: "Olive & Ember" } });
    const token1 = frame("token", { token: "I found ", index: 0 });
    const token2 = frame("token", { token: "Olive & Ember for you.", index: 1 });
    const done = frame("done", payload);
    // Deliberately split frames across chunk boundaries (CRLF + partial frames).
    const full = `: keep-alive\n\n${status}${restaurant}${token1}${token2}${done}`.replace(/\n/g, "\r\n");
    const chunks = [full.slice(0, 25), full.slice(25, 140), full.slice(140, 173), full.slice(173)];
    const fetchMock = vi.fn().mockResolvedValue(sseResponse(chunks));
    vi.stubGlobal("fetch", fetchMock);

    const events = [];
    const result = await sendAiChatMessageStream({
      message: "  Italian in Jaipur  ",
      conversationId: "conv_abcdefgh",
      clientContext: { city: "Jaipur", area: " ", lat: 1 },
      onStatus: (data) => events.push(["status", data.stage]),
      onRestaurant: (data) => events.push(["restaurant", data.index, data.recommendation.restaurant_id]),
      onToken: (data) => events.push(["token", data.index, data.token]),
    });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("http://localhost:5000/api/ai/chat/stream");
    expect(init.method).toBe("POST");
    expect(init.headers.Accept).toBe("text/event-stream");
    expect(init.headers["Content-Type"]).toBe("application/json");
    expect(init.headers.Authorization).toBe("Bearer jwt-test-token");
    expect(JSON.parse(init.body)).toEqual({
      message: "Italian in Jaipur",
      conversationId: "conv_abcdefgh",
      clientContext: { city: "Jaipur" },
    });
    expect(JSON.parse(init.body)).not.toHaveProperty("user_id");
    expect(init.signal).toBeTruthy();

    expect(events).toEqual([
      ["status", "discover"],
      ["restaurant", 0, "r1"],
      ["token", 0, "I found "],
      ["token", 1, "Olive & Ember for you."],
    ]);
    expect(result.message).toBe(payload.message);
    expect(result.conversation_id).toBe("conv_abcdefgh");
    expect(result.recommendations).toEqual(payload.recommendations);
    expect(result.follow_up_suggestions).toEqual(["Check availability"]);
  });

  it("normalizes safe error frames from the stream and rejects", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        sseResponse([
          frame("status", { stage: "accepted", status: "started", label: "Connecting" }),
          frame("error", {
            success: false,
            code: "ai_unavailable",
            message: "The AI assistant took too long to respond. Please try again.",
          }),
        ])
      )
    );

    await expect(
      sendAiChatMessageStream({ message: "Hello", onStatus: () => {} })
    ).rejects.toMatchObject({
      code: "AI_UNAVAILABLE",
      status: 503,
      data: { code: "AI_UNAVAILABLE" },
    });
  });

  it("maps an HTTP 429 JSON response to AI_RATE_LIMITED without leaking raw text", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: false,
        status: 429,
        headers: { get: () => "application/json" },
        text: async () => JSON.stringify({ success: false, code: "AI_RATE_LIMITED", message: "Slow down traceback secret.py" }),
      })
    );
    await expect(sendAiChatMessageStream({ message: "Hello" })).rejects.toMatchObject({
      status: 429,
      code: "AI_RATE_LIMITED",
    });
  });

  it("maps network failures and malformed SSE end without done", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("Failed to fetch")));
    await expect(sendAiChatMessageStream({ message: "Hello" })).rejects.toMatchObject({
      code: "NETWORK_ERROR",
    });

    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(sseResponse([frame("token", { token: "partial", index: 0 })]))
    );
    await expect(sendAiChatMessageStream({ message: "Hello" })).rejects.toMatchObject({
      code: "AI_UNAVAILABLE",
      status: 503,
    });
  });

  it("reports AI_STREAM_UNSUPPORTED when fetch is unavailable", async () => {
    vi.stubGlobal("fetch", undefined);
    await expect(sendAiChatMessageStream({ message: "Hello" })).rejects.toMatchObject({
      code: "AI_STREAM_UNSUPPORTED",
      status: 501,
    });
  });

  it("aborts the fetch when the caller signal is aborted", async () => {
    const abortError = () => {
      const err = new Error("aborted");
      err.name = "AbortError";
      return err;
    };
    vi.stubGlobal(
      "fetch",
      vi.fn((url, init) =>
        new Promise((resolve, reject) => {
          init.signal.addEventListener("abort", () => reject(abortError()), { once: true });
        })
      )
    );
    const controller = new AbortController();
    const promise = sendAiChatMessageStream({ message: "Hello", signal: controller.signal });
    controller.abort();
    await expect(promise).rejects.toMatchObject({
      code: "AI_STREAM_ABORTED",
      status: 499,
      aborted: true,
    });
  });
});
