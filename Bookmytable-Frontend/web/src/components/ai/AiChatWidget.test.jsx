// @vitest-environment jsdom
import { readFileSync } from "node:fs";
import path from "node:path";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

vi.mock("@/lib/api", () => ({
  default: {
    post: vi.fn(),
    get: vi.fn(),
    patch: vi.fn(),
    put: vi.fn(),
    delete: vi.fn(),
  },
}));

const authState = { isLoggedIn: false, user: null };
vi.mock("@/context/AuthContext", () => ({
  useAuth: () => authState,
}));

import apiClient from "@/lib/api";
import { AI_SUGGESTED_PROMPTS } from "@/services/aiChat.service";
import AiChatWidget from "./AiChatWidget";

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

const assistantPayload = (overrides = {}) => ({
  conversation_id: "conv_12345678",
  message: "I found a cozy Italian spot for you.",
  intent: "cuisine_search",
  preferences: { city: "Jaipur", cuisines: ["Italian"] },
  recommendations: [
    {
      restaurant_id: "64b7f0c2a1b2c3d4e5f60720",
      discovery_id: "disc-1",
      name: "Olive & Ember",
      slug: "olive-ember",
      image: null,
      cuisines: ["Italian", "Continental"],
      average_rating: 4.6,
      total_reviews: 128,
      cost_for_two: 1400,
      city: "Jaipur",
      area: "C-Scheme",
      has_tables: true,
      reservation_enabled: true,
      detail_url: "/restaurant/olive-ember",
      booking_url: "/restaurant/olive-ember/book",
      reason: "Romantic Italian setting in C-Scheme.",
      matched_preferences: ["Cuisine: Italian", "Romantic vibe"],
      score_source: "structured_fallback",
    },
  ],
  follow_up_question: "Want a budget-friendly option too?",
  follow_up_suggestions: ["Under ₹1,000", "Show availability"],
  sources: [],
  metadata: { rag_used: false, degraded: false, latency_ms: {}, token_usage: {} },
  ...overrides,
});

const renderWidget = () =>
  render(
    <MemoryRouter>
      <AiChatWidget />
    </MemoryRouter>
  );

/* ------------------------------------------------------------------ */
/* Controllable SSE transport for streaming widget tests               */
/* ------------------------------------------------------------------ */

const encoder = new TextEncoder();
const sseFrame = (event, data) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;

/**
 * A fetch stub whose SSE body is driven chunk-by-chunk from the test.
 * `push(frame)` emits raw SSE text; `close()` ends the stream; aborting the
 * request signal fails any pending read with an `AbortError`.
 */
const installControllableSse = () => {
  const queue = [];
  const waiters = [];
  let closed = false;
  let failure = null;

  const settle = () => {
    while (waiters.length) {
      if (queue.length) {
        const waiter = waiters.shift();
        waiter.resolve({ done: false, value: encoder.encode(queue.shift()) });
      } else if (failure) {
        const waiter = waiters.shift();
        waiter.reject(failure);
      } else if (closed) {
        const waiter = waiters.shift();
        waiter.resolve({ done: true, value: undefined });
      } else {
        break;
      }
    }
  };

  const push = (text) => {
    queue.push(text);
    settle();
  };
  const close = () => {
    closed = true;
    settle();
  };
  const fail = (error) => {
    failure = error;
    settle();
  };

  const reader = {
    read: () => {
      if (queue.length) return Promise.resolve({ done: false, value: encoder.encode(queue.shift()) });
      if (failure) return Promise.reject(failure);
      if (closed) return Promise.resolve({ done: true, value: undefined });
      return new Promise((resolve, reject) => {
        waiters.push({ resolve, reject });
      });
    },
    cancel: async () => {
      closed = true;
    },
  };

  const fetchMock = vi.fn((url, init) => {
    init?.signal?.addEventListener(
      "abort",
      () => {
        const abortError = new Error("aborted");
        abortError.name = "AbortError";
        fail(abortError);
      },
      { once: true }
    );
    return Promise.resolve({
      ok: true,
      status: 200,
      headers: {
        get: (name) =>
          String(name).toLowerCase() === "content-type" ? "text/event-stream; charset=utf-8" : null,
      },
      body: { getReader: () => reader },
    });
  });
  vi.stubGlobal("fetch", fetchMock);

  return { fetchMock, push, close, fail };
};

const typeAndSend = (text) => {
  const input = screen.getByTestId("ai-chat-input");
  fireEvent.change(input, { target: { value: text } });
  fireEvent.click(screen.getByTestId("ai-chat-send"));
};

const readyForStreaming = () => {
  authState.isLoggedIn = true;
  authState.user = { _id: "user-1" };
  window.localStorage.setItem("token", "jwt-widget-token");
  vi.stubEnv("VITE_AI_STREAMING", "true");
};

/* ------------------------------------------------------------------ */
/* Helpers for persisted-message actions and server-backed history     */
/* ------------------------------------------------------------------ */

const SERVER_USER_MESSAGE_ID = "a1b2c3d4e5f60718293a4b5c6d7e8f90";
const SERVER_ASSISTANT_MESSAGE_ID = "b1b2c3d4e5f60718293a4b5c6d7e8f91";
const SERVER_NEW_ASSISTANT_MESSAGE_ID = "c1b2c3d4e5f60718293a4b5c6d7e8f92";
const SERVER_EDIT_ASSISTANT_MESSAGE_ID = "d1b2c3d4e5f60718293a4b5c6d7e8f93";
const HISTORY_KEY = "bmt_ai_conversation_index_v1:user-1";
const DEFAULT_PROMPT = "Find a romantic Italian dinner in Jaipur";

const readyForJsonChat = () => {
  authState.isLoggedIn = true;
  authState.user = { _id: "user-1" };
};

const persistedPayload = (overrides = {}) =>
  assistantPayload({
    response_type: "restaurant",
    user_message_id: SERVER_USER_MESSAGE_ID,
    assistant_message_id: SERVER_ASSISTANT_MESSAGE_ID,
    ...overrides,
  });

const sendPersistedTurn = async ({
  prompt = DEFAULT_PROMPT,
  payload = persistedPayload(),
} = {}) => {
  apiClient.post.mockResolvedValueOnce({ data: { success: true, data: payload } });
  renderWidget();
  fireEvent.click(screen.getByTestId("ai-chat-launcher"));
  typeAndSend(prompt);
  await waitFor(() => expect(screen.getByTestId("ai-assistant-message")).toBeTruthy());
  return payload;
};

const historyConversation = (overrides = {}) => ({
  conversation_id: "conv_12345678",
  title: "Italian dinner in Jaipur",
  preview: "Found 3 spots",
  message_count: 2,
  created_at: "2026-12-28T09:00:00+00:00",
  updated_at: "2026-12-28T09:05:00+00:00",
  ...overrides,
});

const listEnvelope = (conversations, query = null) => ({
  data: {
    success: true,
    data: {
      conversations,
      total: conversations.length,
      query,
    },
  },
});

const feedbackEnvelope = (overrides = {}) => ({
  data: {
    success: true,
    data: {
      conversation_id: "conv_12345678",
      message_id: SERVER_ASSISTANT_MESSAGE_ID,
      rating: "up",
      reason: null,
      updated_at: "2026-12-28T10:05:00+00:00",
      ...overrides,
    },
  },
});

const openHistoryFromFreshWidget = async (conversationCount = 1) => {
  renderWidget();
  fireEvent.click(screen.getByTestId("ai-chat-launcher"));
  fireEvent.click(screen.getByTestId("ai-history-toggle"));
  await waitFor(() =>
    expect(screen.getAllByTestId("ai-history-item")).toHaveLength(conversationCount)
  );
};

describe("AiChatWidget", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.localStorage.clear();
    authState.isLoggedIn = false;
    authState.user = null;

  });

  afterEach(() => {
    cleanup();
    vi.unstubAllEnvs();
    vi.unstubAllGlobals();
    try {
      delete window.navigator.clipboard;
    } catch {
      // Clipboard was not an own configurable property; nothing to clean up.
    }
  });

  it("renders a floating launcher and opens the panel", async () => {
    renderWidget();
    expect(screen.queryByTestId("ai-chat-panel")).toBeNull();
    fireEvent.click(screen.getByTestId("ai-chat-launcher"));
    expect(screen.getByTestId("ai-chat-panel")).toBeTruthy();
    expect(screen.getByText("Table Assistant")).toBeTruthy();
    fireEvent.click(screen.getByTestId("ai-chat-close"));
    await waitFor(() => expect(screen.queryByTestId("ai-chat-panel")).toBeNull());
  });

  it("ships the assistant logo as a transparent RGBA PNG asset", () => {
    const png = readFileSync(
      path.resolve(process.cwd(), "src/assets/ai-assistant-logo.png")
    );
    expect(png.subarray(1, 4).toString("ascii")).toBe("PNG");
    expect(png[25]).toBe(6); // PNG color type 6 = truecolour with alpha
    expect(png.readUInt32BE(16)).toBe(512);
    expect(png.readUInt32BE(20)).toBe(512);
  });

  it("renders the transparent logo directly on the launcher and inside round badges in the panel", () => {
    renderWidget();
    const launcher = screen.getByTestId("ai-chat-launcher");
    // The launcher shows the transparent logo directly on the burgundy pill — no circular badge.
    expect(launcher.querySelector('[data-testid="ai-assistant-logo-badge"]')).toBeNull();
    const launcherLogo = launcher.querySelector('img[data-testid="ai-assistant-logo"]');
    expect(launcherLogo).toBeTruthy();
    expect(launcherLogo.getAttribute("src")).toBeTruthy();
    expect(launcherLogo.className).toContain("object-contain");
    expect(launcherLogo.className).not.toContain("object-cover");
    expect(launcherLogo.parentElement.className).not.toContain("rounded-full");
    expect(launcherLogo.parentElement.className).not.toContain("bg-[#741D27]");
    expect(launcher.querySelector('[data-testid="ai-status-dot"]')).toBeTruthy();

    fireEvent.click(launcher);
    const panel = screen.getByTestId("ai-chat-panel");
    const badges = [...panel.querySelectorAll('[data-testid="ai-assistant-logo-badge"]')];
    expect(badges.length).toBeGreaterThanOrEqual(2);
    badges.forEach((badge) => {
      expect(badge.className).toContain("rounded-full");
      const logo = badge.querySelector('img[data-testid="ai-assistant-logo"]');
      expect(logo).toBeTruthy();
      expect(logo.className).toContain("object-contain");
    });
  });

  it("renders the concierge header, welcome copy and icon-bearing suggestion cards", () => {
    readyForJsonChat();
    renderWidget();
    fireEvent.click(screen.getByTestId("ai-chat-launcher"));

    expect(screen.getByTestId("ai-ai-badge").textContent).toBe("AI");
    expect(screen.getByText("Your Personal Dining Concierge")).toBeTruthy();
    expect(screen.getByText("What are you in the mood for?")).toBeTruthy();
    expect(screen.getByText(/discover restaurants and find the perfect dining experience/i)).toBeTruthy();

    const promptCards = [
      ...screen
        .getByTestId("ai-suggested-prompts")
        .querySelectorAll('[data-testid="ai-suggested-prompt"]'),
    ];
    expect(promptCards).toHaveLength(AI_SUGGESTED_PROMPTS.length);
    expect(promptCards.map((card) => card.textContent.trim())).toEqual([...AI_SUGGESTED_PROMPTS]);
    promptCards.forEach((card) => {
      expect(card.querySelector("svg")).toBeTruthy();
      expect(card.className).toContain("rounded-2xl");
    });
  });

  it("shows a sign-in gate for guests and does not call the API", () => {
    renderWidget();
    fireEvent.click(screen.getByTestId("ai-chat-launcher"));
    const gate = screen.getByTestId("ai-auth-gate");
    expect(gate.textContent).toMatch(/Sign in to ask Table Assistant/i);
    const loginLink = screen.getByRole("link", { name: /Sign in to chat/i });
    expect(loginLink.getAttribute("href")).toBe("/login");
    expect(screen.queryByTestId("ai-chat-input")).toBeNull();
    expect(apiClient.post).not.toHaveBeenCalled();
  });

  it("sends a suggested prompt, renders a real restaurant card and follow-up chips", async () => {
    authState.isLoggedIn = true;
    authState.user = { _id: "user-1", name: "Test User" };
    apiClient.post.mockResolvedValue({ data: { success: true, data: assistantPayload() } });

    renderWidget();
    fireEvent.click(screen.getByTestId("ai-chat-launcher"));
    expect(screen.getByTestId("ai-suggested-prompts")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Find a romantic Italian dinner in Jaipur" }));

    await waitFor(() => expect(screen.getByTestId("ai-assistant-message")).toBeTruthy());

    expect(apiClient.post).toHaveBeenCalledTimes(1);
    const [url, body] = apiClient.post.mock.calls[0];
    expect(url).toBe("/ai/chat");
    expect(body).toEqual({
      message: "Find a romantic Italian dinner in Jaipur",
    });
    expect(body).not.toHaveProperty("user_id");
    expect(body).not.toHaveProperty("userId");

    // Assistant bubble + real restaurant card
    expect(screen.getByTestId("ai-recommendations")).toBeTruthy();
    expect(screen.getAllByText("Olive & Ember").length).toBeGreaterThan(0);
    expect(screen.getByText(/Romantic Italian setting in C-Scheme/i)).toBeTruthy();
    expect(screen.getByText(/₹1,400 for two/)).toBeTruthy();
    expect(screen.getByRole("link", { name: /View details/i }).getAttribute("href")).toBe(
      "/restaurant/olive-ember"
    );
    expect(screen.getByRole("link", { name: /Book a table/i }).getAttribute("href")).toBe(
      "/restaurant/olive-ember/book"
    );
    expect(screen.getByText(/Want a budget-friendly option too\?/)).toBeTruthy();

    // Follow-up chip sends another message and reuses the conversation id
    apiClient.post.mockResolvedValueOnce({
      data: {
        success: true,
        data: assistantPayload({
          message: "Here are cheaper picks.",
          recommendations: [],
          follow_up_suggestions: [],
        }),
      },
    });
    fireEvent.click(screen.getByRole("button", { name: "Under ₹1,000" }));
    await waitFor(() => expect(apiClient.post).toHaveBeenCalledTimes(2));
    const [, secondBody] = apiClient.post.mock.calls[1];
    expect(secondBody).toEqual({
      message: "Under ₹1,000",
      conversationId: "conv_12345678",
    });
    await waitFor(() => expect(screen.getByText("Here are cheaper picks.")).toBeTruthy());
  });

  it("shows typing state while waiting, then completes", async () => {
    authState.isLoggedIn = true;
    authState.user = { _id: "user-1" };
    let resolveRequest;
    apiClient.post.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveRequest = resolve;
        })
    );
    renderWidget();
    fireEvent.click(screen.getByTestId("ai-chat-launcher"));
    const input = screen.getByTestId("ai-chat-input");
    fireEvent.change(input, { target: { value: "Best biryani in Kota" } });
    fireEvent.keyDown(input, { key: "Enter", shiftKey: false });

    await waitFor(() => expect(screen.getByTestId("ai-typing")).toBeTruthy());
    expect(screen.getByTestId("ai-chat-input").disabled).toBe(true);

    resolveRequest({
      data: {
        success: true,
        data: assistantPayload({ message: "Great biryani spots coming up.", recommendations: [] }),
      },
    });
    await waitFor(() =>
      expect(screen.getByText("Great biryani spots coming up.")).toBeTruthy()
    );
    expect(screen.queryByTestId("ai-typing")).toBeNull();
  });

  it("shows a friendly error and retries the failed message", async () => {
    authState.isLoggedIn = true;
    authState.user = { _id: "user-1" };
    apiClient.post.mockRejectedValueOnce({
      status: 503,
      data: { code: "AI_UNAVAILABLE" },
    });

    renderWidget();
    fireEvent.click(screen.getByTestId("ai-chat-launcher"));
    const input = screen.getByTestId("ai-chat-input");
    fireEvent.change(input, { target: { value: "Find a table for two" } });
    fireEvent.click(screen.getByTestId("ai-chat-send"));

    await waitFor(() => expect(screen.getByTestId("ai-error-banner")).toBeTruthy());
    expect(screen.getByTestId("ai-error-banner").textContent).toMatch(/temporarily unavailable/i);
    expect(screen.getAllByText("Find a table for two").length).toBeGreaterThan(0);
    expect(screen.getByText(/Not sent/i)).toBeTruthy();

    apiClient.post.mockResolvedValueOnce({
      data: {
        success: true,
        data: assistantPayload({ message: "Retry worked — here are your options.", recommendations: [] }),
      },
    });
    fireEvent.click(screen.getByTestId("ai-retry-button"));

    await waitFor(() =>
      expect(screen.getByText("Retry worked — here are your options.")).toBeTruthy()
    );
    expect(screen.queryByTestId("ai-error-banner")).toBeNull();
    expect(apiClient.post).toHaveBeenCalledTimes(2);
    // The failed optimistic bubble was replaced, not duplicated
    expect(screen.getAllByText("Find a table for two")).toHaveLength(1);
  });

  it("starts a fresh conversation and clears messages", async () => {
    authState.isLoggedIn = true;
    authState.user = { _id: "user-1" };
    apiClient.post.mockResolvedValue({ data: { success: true, data: assistantPayload() } });
    renderWidget();
    fireEvent.click(screen.getByTestId("ai-chat-launcher"));
    fireEvent.click(screen.getByRole("button", { name: "Find a romantic Italian dinner in Jaipur" }));
    await waitFor(() => expect(screen.getByTestId("ai-assistant-message")).toBeTruthy());

    fireEvent.click(screen.getByTestId("ai-new-conversation"));
    expect(screen.queryByTestId("ai-assistant-message")).toBeNull();
    expect(screen.getByTestId("ai-suggested-prompts")).toBeTruthy();
  });

  it("shows saved conversations in history view", async () => {
    authState.isLoggedIn = true;
    authState.user = { _id: "user-1" };
    window.localStorage.setItem(
      "bmt_ai_conversation_index_v1:user-1",
      JSON.stringify([
        {
          conversationId: "conv_12345678",
          title: "Italian dinner in Jaipur",
          preview: "Found 3 spots",
          updatedAt: new Date().toISOString(),
        },
      ])
    );
    renderWidget();
    fireEvent.click(screen.getByTestId("ai-chat-launcher"));
    fireEvent.click(screen.getByTestId("ai-history-toggle"));
    expect(screen.getByTestId("ai-history-view")).toBeTruthy();
    expect(screen.getByText("Italian dinner in Jaipur")).toBeTruthy();

    apiClient.get.mockResolvedValue({
      data: {
        success: true,
        data: {
          conversation_id: "conv_12345678",
          title: "Italian dinner in Jaipur",
          messages: [
            { role: "user", content: "Italian in Jaipur", recommendations: [] },
            {
              role: "assistant",
              content: "Here are my picks.",
              recommendations: [],
              follow_up_question: null,
            },
          ],
        },
      },
    });
    fireEvent.click(screen.getByRole("button", { name: /^Italian dinner in Jaipur/ }));
    await waitFor(() => expect(screen.getByText("Here are my picks.")).toBeTruthy());
    expect(apiClient.get).toHaveBeenCalledWith(
      "/ai/conversations/conv_12345678",
      expect.any(Object)
    );
  });

  describe("streaming responses", () => {
    it("streams status, restaurant cards and tokens, then finalizes and persists the conversation", async () => {
      readyForStreaming();
      const sse = installControllableSse();
      const payload = assistantPayload({ message: "I found Olive & Ember for you." });
      const rec = payload.recommendations[0];

      renderWidget();
      fireEvent.click(screen.getByTestId("ai-chat-launcher"));
      typeAndSend("Find a romantic Italian dinner in Jaipur");

      await waitFor(() => expect(sse.fetchMock).toHaveBeenCalledTimes(1));
      expect(sse.fetchMock.mock.calls[0][0]).toBe("http://localhost:5000/api/ai/chat/stream");
      expect(sse.fetchMock.mock.calls[0][1].headers.Authorization).toBe("Bearer jwt-widget-token");
      expect(JSON.parse(sse.fetchMock.mock.calls[0][1].body)).toEqual({
        message: "Find a romantic Italian dinner in Jaipur",
      });

      // Stop button replaces send while streaming; live status drives the indicator.
      await waitFor(() => expect(screen.getByTestId("ai-chat-stop")).toBeTruthy());
      expect(screen.queryByTestId("ai-chat-send")).toBeNull();
      expect(screen.getByTestId("ai-typing").textContent).toMatch(/Connecting to the assistant/);

      sse.push(
        sseFrame("status", {
          stage: "discover",
          status: "completed",
          label: "Searching verified restaurants",
        })
      );
      await waitFor(() =>
        expect(screen.getByTestId("ai-typing").textContent).toMatch(/Searching verified restaurants/)
      );

      sse.push(sseFrame("restaurant", { index: 0, recommendation: rec }));
      await waitFor(() => expect(screen.getByTestId("ai-recommendations")).toBeTruthy());
      expect(screen.getAllByText("Olive & Ember").length).toBeGreaterThan(0);

      sse.push(sseFrame("token", { token: "I found ", index: 0 }));
      sse.push(sseFrame("token", { token: "Olive & Ember for you.", index: 1 }));
      await waitFor(() =>
        expect(screen.getByText("I found Olive & Ember for you.")).toBeTruthy()
      );
      // Only the streaming bubble exists so far (not the typing indicator text).
      expect(screen.getAllByTestId("ai-assistant-message")).toHaveLength(1);

      sse.push(sseFrame("done", payload));
      sse.close();

      await waitFor(() => expect(screen.queryByTestId("ai-chat-stop")).toBeNull());
      await waitFor(() => expect(screen.getByTestId("ai-chat-send")).toBeTruthy());
      expect(screen.queryByTestId("ai-typing")).toBeNull();
      expect(screen.queryByTestId("ai-error-banner")).toBeNull();
      expect(screen.getAllByTestId("ai-assistant-message")).toHaveLength(1);
      expect(screen.getByText("I found Olive & Ember for you.")).toBeTruthy();
      expect(screen.getByRole("button", { name: "Under ₹1,000" })).toBeTruthy();
      expect(apiClient.post).not.toHaveBeenCalled();

      const stored = JSON.parse(
        window.localStorage.getItem("bmt_ai_conversation_index_v1:user-1")
      );
      expect(stored).toHaveLength(1);
      expect(stored[0].conversationId).toBe("conv_12345678");
      expect(stored[0].preview).toBe("I found Olive & Ember for you.");
    });

    it("falls back to the JSON endpoint when the stream transport fails before any event", async () => {
      readyForStreaming();
      const fetchMock = vi.fn().mockRejectedValue(new TypeError("Failed to fetch"));
      vi.stubGlobal("fetch", fetchMock);
      apiClient.post.mockResolvedValue({
        data: {
          success: true,
          data: assistantPayload({ message: "Fallback reply from JSON.", recommendations: [] }),
        },
      });

      renderWidget();
      fireEvent.click(screen.getByTestId("ai-chat-launcher"));
      typeAndSend("Any good cafes?");

      await waitFor(() =>
        expect(screen.getByText("Fallback reply from JSON.")).toBeTruthy()
      );
      expect(fetchMock).toHaveBeenCalledTimes(1);
      expect(apiClient.post).toHaveBeenCalledTimes(1);
      expect(apiClient.post.mock.calls[0][0]).toBe("/ai/chat");
      expect(apiClient.post.mock.calls[0][1]).toEqual({ message: "Any good cafes?" });
      expect(screen.queryByTestId("ai-error-banner")).toBeNull();
      expect(screen.queryByTestId("ai-chat-stop")).toBeNull();
      expect(screen.getAllByTestId("ai-assistant-message")).toHaveLength(1);
    });

    it("stops streaming on user click, keeping the partial reply and showing no error", async () => {
      readyForStreaming();
      const sse = installControllableSse();

      renderWidget();
      fireEvent.click(screen.getByTestId("ai-chat-launcher"));
      typeAndSend("Tell me about Jaipur");

      await waitFor(() => expect(screen.getByTestId("ai-chat-stop")).toBeTruthy());
      sse.push(sseFrame("status", { stage: "respond", status: "started", label: "Writing your answer" }));
      sse.push(sseFrame("token", { token: "Jaipur is known for", index: 0 }));
      await waitFor(() => expect(screen.getByText("Jaipur is known for")).toBeTruthy());

      fireEvent.click(screen.getByTestId("ai-chat-stop"));

      await waitFor(() => expect(screen.queryByTestId("ai-chat-stop")).toBeNull());
      await waitFor(() => expect(screen.getByTestId("ai-chat-send")).toBeTruthy());
      expect(screen.queryByTestId("ai-typing")).toBeNull();
      // Partial content stays on screen, marked as stopped, no failure state,
      // no JSON fallback, and no persisted-message actions.
      expect(screen.getByText("Jaipur is known for")).toBeTruthy();
      expect(screen.getByTestId("ai-message-stopped").textContent).toBe("Stopped");
      expect(screen.queryByTestId("ai-message-streaming")).toBeNull();
      expect(screen.queryByTestId("ai-regenerate-button")).toBeNull();
      expect(screen.queryByTestId("ai-feedback-up")).toBeNull();
      expect(screen.queryByTestId("ai-feedback-down")).toBeNull();
      expect(screen.queryByTestId("ai-edit-button")).toBeNull();
      expect(screen.queryByTestId("ai-error-banner")).toBeNull();
      expect(screen.queryByText(/Not sent/i)).toBeNull();
      expect(apiClient.post).not.toHaveBeenCalled();
      expect(
        window.localStorage.getItem("bmt_ai_conversation_index_v1:user-1")
      ).toBeNull();

      // Stopping restores the submitted prompt so it can be edited and resent.
      await waitFor(() => expect(screen.getByTestId("ai-chat-input").value).toBe("Tell me about Jaipur"));
      expect(screen.getByTestId("ai-chat-input").disabled).toBe(false);
      expect(screen.getByTestId("ai-chat-send")).toBeTruthy();
    });

    it("discards the partial bubble on a mid-stream error and shows retry without JSON fallback", async () => {
      readyForStreaming();
      const sse = installControllableSse();

      renderWidget();
      fireEvent.click(screen.getByTestId("ai-chat-launcher"));
      typeAndSend("Find a table for two");

      await waitFor(() => expect(screen.getByTestId("ai-chat-stop")).toBeTruthy());
      sse.push(sseFrame("status", { stage: "accepted", status: "started", label: "Connecting" }));
      sse.push(sseFrame("token", { token: "Partial answer that must vanish", index: 0 }));
      await waitFor(() =>
        expect(screen.getByText("Partial answer that must vanish")).toBeTruthy()
      );

      sse.push(
        sseFrame("error", {
          success: false,
          code: "ai_unavailable",
          message: "The AI assistant is temporarily unavailable.",
        })
      );
      sse.close();

      await waitFor(() => expect(screen.getByTestId("ai-error-banner")).toBeTruthy());
      expect(screen.getByTestId("ai-error-banner").textContent).toMatch(/temporarily unavailable/i);
      expect(screen.queryByText("Partial answer that must vanish")).toBeNull();
      expect(screen.queryByTestId("ai-assistant-message")).toBeNull();
      expect(screen.getByText(/Not sent/i)).toBeTruthy();
      expect(screen.getByTestId("ai-retry-button")).toBeTruthy();
      expect(screen.queryByTestId("ai-chat-stop")).toBeNull();
      expect(sse.fetchMock).toHaveBeenCalledTimes(1);
      expect(apiClient.post).not.toHaveBeenCalled();
    });

    it("reports an HTTP 429 stream error directly without falling back to JSON", async () => {
      readyForStreaming();
      const fetchMock = vi.fn().mockResolvedValue({
        ok: false,
        status: 429,
        headers: { get: () => "application/json" },
        text: async () =>
          JSON.stringify({
            success: false,
            code: "AI_RATE_LIMITED",
            message: "Too many AI requests. Please wait a moment and try again.",
          }),
      });
      vi.stubGlobal("fetch", fetchMock);

      renderWidget();
      fireEvent.click(screen.getByTestId("ai-chat-launcher"));
      typeAndSend("One more question");

      await waitFor(() => expect(screen.getByTestId("ai-error-banner")).toBeTruthy());
      // Friendly, localized message for 429 (never the raw upstream text).
      expect(screen.getByTestId("ai-error-banner").textContent).toMatch(/a bit quickly/i);
      expect(screen.getByText(/Not sent/i)).toBeTruthy();
      expect(screen.queryByTestId("ai-assistant-message")).toBeNull();
      expect(screen.queryByTestId("ai-chat-stop")).toBeNull();
      expect(fetchMock).toHaveBeenCalledTimes(1);
      expect(apiClient.post).not.toHaveBeenCalled();
    });
  });

  describe("message actions", () => {
    it("renders assistant Markdown safely and rejects unsafe links", async () => {
      readyForJsonChat();
      await sendPersistedTurn({
        payload: persistedPayload({
          message: [
            "## Top picks for tonight",
            "",
            "- **Olive & Ember** — *romantic* Italian",
            "- [View menu](/restaurant/olive-ember)",
            "",
            "> Tables are filling up fast.",
            "",
            "[bad link](javascript:alert(1)) <script>alert('x')</script>",
          ].join("\n"),
          recommendations: [],
          follow_up_question: null,
          follow_up_suggestions: [],
        }),
      });

      const message = screen.getByTestId("ai-assistant-message");
      const heading = within(message).getByRole("heading", { name: "Top picks for tonight" });
      expect(heading.tagName).toBe("H2");
      expect(within(message).getByText("Olive & Ember").tagName).toBe("STRONG");
      expect(within(message).getByText("romantic").tagName).toBe("EM");
      expect(within(message).getAllByRole("listitem")).toHaveLength(2);
      expect(within(message).getByRole("link", { name: "View menu" }).getAttribute("href")).toBe(
        "/restaurant/olive-ember"
      );
      expect(within(message).queryByRole("link", { name: "bad link" })).toBeNull();
      expect(message.querySelector('a[href^="javascript"]')).toBeNull();
      expect(message.querySelector("script")).toBeNull();
      expect(within(message).getByText(/\[bad link\]\(javascript:alert\(1\)\)/)).toBeTruthy();
      expect(within(message).getByText("Tables are filling up fast.").tagName).toBe("BLOCKQUOTE");
    });

    it("renders timestamps and copies user and assistant messages with confirmation", async () => {
      readyForJsonChat();
      const writeText = vi.fn().mockResolvedValue(undefined);
      Object.defineProperty(window.navigator, "clipboard", {
        value: { writeText },
        configurable: true,
      });
      await sendPersistedTurn();

      const times = screen.getAllByTestId("ai-message-time");
      expect(times).toHaveLength(2);
      for (const node of times) {
        expect(node.tagName).toBe("TIME");
        expect(node.getAttribute("datetime")).toBeTruthy();
        expect(node.textContent.trim()).not.toBe("");
      }

      const copyButtons = screen.getAllByTestId("ai-copy-button");
      expect(copyButtons).toHaveLength(2);

      fireEvent.click(copyButtons[0]);
      await waitFor(() => expect(writeText).toHaveBeenCalledWith(DEFAULT_PROMPT));
      await waitFor(() => expect(copyButtons[0].textContent).toContain("Copied"));

      fireEvent.click(copyButtons[1]);
      await waitFor(() =>
        expect(writeText).toHaveBeenCalledWith("I found a cozy Italian spot for you.")
      );
      await waitFor(() => expect(copyButtons[1].textContent).toContain("Copied"));
    });

    it("edits a sent user message inline, replaces the reply and drops stale follow-ups", async () => {
      readyForJsonChat();
      await sendPersistedTurn();
      expect(screen.getByRole("button", { name: "Under ₹1,000" })).toBeTruthy();

      fireEvent.click(screen.getByTestId("ai-edit-button"));
      const editor = screen.getByTestId("ai-edit-input");
      expect(editor.value).toBe(DEFAULT_PROMPT);
      fireEvent.change(editor, {
        target: { value: "Find a quiet Italian dinner in Jaipur" },
      });

      apiClient.post.mockResolvedValueOnce({
        data: {
          success: true,
          data: persistedPayload({
            assistant_message_id: SERVER_NEW_ASSISTANT_MESSAGE_ID,
            message: "Here is a quieter Italian pick.",
            follow_up_question: null,
            follow_up_suggestions: [],
          }),
        },
      });
      fireEvent.click(screen.getByTestId("ai-edit-save"));

      await waitFor(() => expect(screen.getByText("Here is a quieter Italian pick.")).toBeTruthy());
      expect(screen.queryByText("I found a cozy Italian spot for you.")).toBeNull();
      expect(screen.getAllByTestId("ai-user-message")).toHaveLength(1);
      expect(screen.getAllByTestId("ai-assistant-message")).toHaveLength(1);
      expect(screen.getByText("Find a quiet Italian dinner in Jaipur")).toBeTruthy();
      expect(screen.queryByTestId("ai-follow-up-suggestions")).toBeNull();
      expect(screen.queryByTestId("ai-edit-input")).toBeNull();

      expect(apiClient.post).toHaveBeenCalledTimes(2);
      const [url, body] = apiClient.post.mock.calls[1];
      expect(url).toBe(
        `/ai/conversations/conv_12345678/messages/${SERVER_USER_MESSAGE_ID}/edit`
      );
      expect(body).toEqual({ message: "Find a quiet Italian dinner in Jaipur" });
    });

    it("cancels an inline edit without calling the API", async () => {
      readyForJsonChat();
      await sendPersistedTurn();

      fireEvent.click(screen.getByTestId("ai-edit-button"));
      fireEvent.change(screen.getByTestId("ai-edit-input"), {
        target: { value: "Discard this edit" },
      });
      fireEvent.click(screen.getByTestId("ai-edit-cancel"));

      expect(screen.queryByTestId("ai-edit-input")).toBeNull();
      expect(screen.getByText(DEFAULT_PROMPT)).toBeTruthy();
      expect(screen.queryByText("Discard this edit")).toBeNull();
      expect(apiClient.post).toHaveBeenCalledTimes(1);
    });

    it("keeps the editor open and restores history when an edit is rejected", async () => {
      readyForJsonChat();
      await sendPersistedTurn();

      fireEvent.click(screen.getByTestId("ai-edit-button"));
      fireEvent.change(screen.getByTestId("ai-edit-input"), {
        target: { value: "Edited message that should stay in the editor" },
      });
      apiClient.post.mockRejectedValueOnce({
        status: 404,
        data: { code: "MESSAGE_NOT_FOUND" },
      });
      fireEvent.click(screen.getByTestId("ai-edit-save"));

      await waitFor(() => expect(screen.getByTestId("ai-error-banner")).toBeTruthy());
      expect(screen.getByTestId("ai-error-banner").textContent).toMatch(
        /message is no longer available/i
      );
      // The editor stays open with the user's draft, while the persisted
      // history (including the previous assistant reply) is rolled back.
      expect(screen.getByTestId("ai-edit-input").value).toBe(
        "Edited message that should stay in the editor"
      );
      expect(screen.getByText("I found a cozy Italian spot for you.")).toBeTruthy();
      expect(apiClient.post).toHaveBeenCalledTimes(2);

      fireEvent.click(screen.getByTestId("ai-edit-cancel"));
      expect(screen.getByText(DEFAULT_PROMPT)).toBeTruthy();
      expect(screen.queryByTestId("ai-edit-input")).toBeNull();
    });

    it("regenerates an assistant reply in place without duplicating the user message", async () => {
      readyForJsonChat();
      await sendPersistedTurn();

      apiClient.post.mockResolvedValueOnce({
        data: {
          success: true,
          data: persistedPayload({
            assistant_message_id: SERVER_NEW_ASSISTANT_MESSAGE_ID,
            message: "A freshly generated Italian pick.",
            follow_up_suggestions: ["Show details"],
          }),
        },
      });
      fireEvent.click(screen.getByTestId("ai-regenerate-button"));

      await waitFor(() =>
        expect(screen.getByText("A freshly generated Italian pick.")).toBeTruthy()
      );
      expect(screen.queryByText("I found a cozy Italian spot for you.")).toBeNull();
      expect(screen.getAllByTestId("ai-user-message")).toHaveLength(1);
      expect(screen.getAllByTestId("ai-assistant-message")).toHaveLength(1);
      expect(screen.getAllByText(DEFAULT_PROMPT)).toHaveLength(1);
      expect(screen.getByRole("button", { name: "Show details" })).toBeTruthy();

      expect(apiClient.post).toHaveBeenCalledTimes(2);
      const [url, body] = apiClient.post.mock.calls[1];
      expect(url).toBe(
        `/ai/conversations/conv_12345678/messages/${SERVER_ASSISTANT_MESSAGE_ID}/regenerate`
      );
      expect(body).toEqual({});
    });

    it("restores the previous reply when regeneration fails", async () => {
      readyForJsonChat();
      await sendPersistedTurn();

      apiClient.post.mockRejectedValueOnce({
        status: 503,
        data: { code: "AI_UNAVAILABLE" },
      });
      fireEvent.click(screen.getByTestId("ai-regenerate-button"));

      await waitFor(() => expect(screen.getByTestId("ai-error-banner")).toBeTruthy());
      expect(screen.getByTestId("ai-error-banner").textContent).toMatch(
        /temporarily unavailable/i
      );
      expect(screen.getByText("I found a cozy Italian spot for you.")).toBeTruthy();
      expect(screen.getAllByTestId("ai-assistant-message")).toHaveLength(1);
      expect(screen.getAllByTestId("ai-user-message")).toHaveLength(1);
      expect(screen.getByTestId("ai-regenerate-button")).toBeTruthy();
      expect(screen.queryByTestId("ai-typing")).toBeNull();
    });

    it("persists thumbs up/down with an optional reason and prevents duplicates", async () => {
      readyForJsonChat();
      await sendPersistedTurn();

      apiClient.put
        .mockResolvedValueOnce(feedbackEnvelope({ rating: "up" }))
        .mockResolvedValueOnce(feedbackEnvelope({ rating: "down", reason: null }))
        .mockResolvedValueOnce(
          feedbackEnvelope({ rating: "down", reason: "Wrong area" })
        );

      const up = screen.getByTestId("ai-feedback-up");
      const down = screen.getByTestId("ai-feedback-down");
      fireEvent.click(up);

      await waitFor(() => expect(apiClient.put).toHaveBeenCalledTimes(1));
      await waitFor(() => expect(up.getAttribute("aria-pressed")).toBe("true"));
      expect(apiClient.put.mock.calls[0][0]).toBe(
        `/ai/conversations/conv_12345678/messages/${SERVER_ASSISTANT_MESSAGE_ID}/feedback`
      );
      expect(apiClient.put.mock.calls[0][1]).toEqual({ rating: "up" });

      // Clicking the same rating again is a no-op (no duplicate request).
      fireEvent.click(up);
      await new Promise((resolve) => setTimeout(resolve, 25));
      expect(apiClient.put).toHaveBeenCalledTimes(1);

      // Thumbs down is saved immediately with no reason; the reason is added
      // to the same message afterwards.
      fireEvent.click(down);
      await waitFor(() => expect(apiClient.put).toHaveBeenCalledTimes(2));
      expect(apiClient.put.mock.calls[1][1]).toEqual({ rating: "down" });
      await waitFor(() => expect(down.getAttribute("aria-pressed")).toBe("true"));

      fireEvent.click(await screen.findByTestId("ai-feedback-reason-open"));
      const reasonInput = screen.getByTestId("ai-feedback-reason-input");
      expect(reasonInput.value).toBe("");
      fireEvent.change(reasonInput, { target: { value: "Wrong area" } });
      fireEvent.click(screen.getByTestId("ai-feedback-reason-submit"));

      await waitFor(() => expect(apiClient.put).toHaveBeenCalledTimes(3));
      expect(apiClient.put.mock.calls[2][1]).toEqual({
        rating: "down",
        reason: "Wrong area",
      });
      await waitFor(() =>
        expect(screen.getByTestId("ai-feedback-reason-text").textContent).toContain("Wrong area")
      );
      expect(screen.queryByTestId("ai-feedback-reason-input")).toBeNull();

      // Clicking thumbs down again without a new reason keeps the saved reason
      // and does not send an identical PUT.
      fireEvent.click(down);
      await new Promise((resolve) => setTimeout(resolve, 25));
      expect(apiClient.put).toHaveBeenCalledTimes(3);
      expect(screen.getByTestId("ai-feedback-reason-text").textContent).toContain("Wrong area");

      // Reopening the reason editor pre-fills the saved reason.
      fireEvent.click(screen.getByTestId("ai-feedback-reason-open"));
      expect(screen.getByTestId("ai-feedback-reason-input").value).toBe("Wrong area");
      fireEvent.click(screen.getByTestId("ai-feedback-reason-cancel"));
      expect(screen.getByTestId("ai-feedback-reason-text").textContent).toContain("Wrong area");
    });

    it("rolls back an optimistic rating when feedback cannot be saved", async () => {
      readyForJsonChat();
      await sendPersistedTurn();

      apiClient.put
        .mockResolvedValueOnce(feedbackEnvelope({ rating: "up" }))
        .mockRejectedValueOnce({ status: 503, data: { code: "AI_UNAVAILABLE" } });

      const up = screen.getByTestId("ai-feedback-up");
      const down = screen.getByTestId("ai-feedback-down");
      fireEvent.click(up);
      await waitFor(() => expect(apiClient.put).toHaveBeenCalledTimes(1));
      await waitFor(() => expect(up.getAttribute("aria-pressed")).toBe("true"));

      fireEvent.click(down);
      await waitFor(() => expect(apiClient.put).toHaveBeenCalledTimes(2));
      await waitFor(() => expect(screen.getByTestId("ai-error-banner")).toBeTruthy());

      expect(screen.getByTestId("ai-error-banner").textContent).toMatch(
        /temporarily unavailable/i
      );
      expect(up.getAttribute("aria-pressed")).toBe("true");
      expect(down.getAttribute("aria-pressed")).toBe("false");
      expect(screen.queryByTestId("ai-feedback-reason")).toBeNull();
    });

    it("renders only the matching structured cards after regenerate and edit", async () => {
      readyForJsonChat();
      const menuItem = {
        item_id: "m1",
        name: "Margherita Pizza",
        description: "San Marzano tomato and basil",
        price: 450,
        food_type: "veg",
        is_recommended: true,
        restaurant_name: "Olive & Ember",
      };
      await sendPersistedTurn({ payload: persistedPayload({ response_type: "restaurant" }) });
      expect(screen.getByTestId("ai-recommendations")).toBeTruthy();
      expect(screen.queryByTestId("ai-menu-items")).toBeNull();

      // Regenerate a restaurant answer as a menu answer: no restaurant cards.
      apiClient.post.mockResolvedValueOnce({
        data: {
          success: true,
          data: persistedPayload({
            response_type: "menu",
            assistant_message_id: SERVER_NEW_ASSISTANT_MESSAGE_ID,
            message: "Here are the dishes at Olive & Ember.",
            recommendations: [],
            menu_items: [menuItem],
            follow_up_question: null,
            follow_up_suggestions: [],
          }),
        },
      });
      fireEvent.click(screen.getByTestId("ai-regenerate-button"));

      await waitFor(() =>
        expect(screen.getByText("Here are the dishes at Olive & Ember.")).toBeTruthy()
      );
      expect(screen.queryByTestId("ai-recommendations")).toBeNull();
      expect(screen.getByTestId("ai-menu-items")).toBeTruthy();
      expect(screen.getByText("Margherita Pizza")).toBeTruthy();
      expect(screen.queryByText("I found a cozy Italian spot for you.")).toBeNull();

      // Edit the prompt and receive a menu answer again: the old restaurant
      // card never reappears.
      fireEvent.click(screen.getByTestId("ai-edit-button"));
      fireEvent.change(screen.getByTestId("ai-edit-input"), {
        target: { value: "Show me the menu again" },
      });
      apiClient.post.mockResolvedValueOnce({
        data: {
          success: true,
          data: persistedPayload({
            response_type: "menu",
            assistant_message_id: SERVER_EDIT_ASSISTANT_MESSAGE_ID,
            message: "Still just the menu.",
            recommendations: [],
            menu_items: [{ ...menuItem, item_id: "m2", name: "Tiramisu", price: 320 }],
            follow_up_question: null,
            follow_up_suggestions: [],
          }),
        },
      });
      fireEvent.click(screen.getByTestId("ai-edit-save"));

      await waitFor(() => expect(screen.getByText("Still just the menu.")).toBeTruthy());
      expect(screen.queryByTestId("ai-recommendations")).toBeNull();
      expect(screen.queryByTestId("ai-menu-item-card")).toBeTruthy();
      expect(screen.getByTestId("ai-menu-items")).toBeTruthy();
      expect(screen.getByText("Tiramisu")).toBeTruthy();
      expect(screen.queryByText("Margherita Pizza")).toBeNull();
      expect(screen.getByText("Show me the menu again")).toBeTruthy();
      expect(screen.getAllByTestId("ai-assistant-message")).toHaveLength(1);
    });

    it("preserves the active chat and history when an action reports CONVERSATION_NOT_FOUND", async () => {
      readyForJsonChat();
      await sendPersistedTurn();
      await waitFor(() =>
        expect(JSON.parse(window.localStorage.getItem(HISTORY_KEY) || "[]")).toHaveLength(1)
      );

      apiClient.post.mockRejectedValueOnce({
        status: 404,
        data: { code: "CONVERSATION_NOT_FOUND" },
      });
      fireEvent.click(screen.getByTestId("ai-regenerate-button"));

      await waitFor(() => expect(screen.getByTestId("ai-error-banner")).toBeTruthy());
      expect(screen.getByTestId("ai-error-banner").textContent).toMatch(
        /no longer available/i
      );
      expect(screen.getByTestId("ai-assistant-message")).toBeTruthy();
      expect(screen.getByTestId("ai-user-message")).toBeTruthy();
      expect(screen.queryByTestId("ai-chat-stop")).toBeNull();
      expect(screen.getByTestId("ai-chat-send")).toBeTruthy();
      expect(JSON.parse(window.localStorage.getItem(HISTORY_KEY) || "[]")).toHaveLength(1);
    });

    it("keeps Edit available on older user messages and reuses the same conversation id", async () => {
      readyForJsonChat();
      const secondUserMsgId = "user_msg_0002";
      const secondAssistantMsgId = "asst_msg_0002";

      apiClient.post
        .mockResolvedValueOnce({
          data: { success: true, data: persistedPayload() },
        })
        .mockResolvedValueOnce({
          data: {
            success: true,
            data: persistedPayload({
              user_message_id: secondUserMsgId,
              assistant_message_id: secondAssistantMsgId,
              message: "Here are the timings for Olive & Ember.",
              recommendations: [],
              follow_up_question: null,
              follow_up_suggestions: [],
            }),
          },
        });

      renderWidget();
      fireEvent.click(screen.getByTestId("ai-chat-launcher"));
      fireEvent.change(screen.getByTestId("ai-chat-input"), {
        target: { value: DEFAULT_PROMPT },
      });
      fireEvent.click(screen.getByTestId("ai-chat-send"));
      await waitFor(() =>
        expect(screen.getByText("I found a cozy Italian spot for you.")).toBeTruthy()
      );
      fireEvent.change(screen.getByTestId("ai-chat-input"), {
        target: { value: "What are the timings?" },
      });
      fireEvent.click(screen.getByTestId("ai-chat-send"));
      await waitFor(() =>
        expect(screen.getByText("Here are the timings for Olive & Ember.")).toBeTruthy()
      );

      // Both user messages show Edit controls.
      const editButtons = screen.getAllByTestId("ai-edit-button");
      expect(editButtons).toHaveLength(2);

      // Edit the older (first) user message.
      apiClient.post.mockResolvedValueOnce({
        data: {
          success: true,
          data: persistedPayload({
            user_message_id: SERVER_USER_MESSAGE_ID,
            assistant_message_id: SERVER_EDIT_ASSISTANT_MESSAGE_ID,
            message: "Updated Thai picks in Jaipur.",
            recommendations: [],
            follow_up_question: null,
            follow_up_suggestions: [],
          }),
        },
      });
      fireEvent.click(editButtons[0]);
      fireEvent.change(screen.getByTestId("ai-edit-input"), {
        target: { value: "Find Thai food in Jaipur" },
      });
      fireEvent.click(screen.getByTestId("ai-edit-save"));

      await waitFor(() =>
        expect(screen.getByText("Updated Thai picks in Jaipur.")).toBeTruthy()
      );
      // Same conversation id and target user message id were used.
      const [editUrl, editBody] = apiClient.post.mock.calls[2];
      expect(editUrl).toBe(
        `/ai/conversations/conv_12345678/messages/${SERVER_USER_MESSAGE_ID}/edit`
      );
      expect(editBody).toEqual({ message: "Find Thai food in Jaipur" });
      // Later stale turn was replaced and Edit remains available on the user message.
      expect(screen.queryByText("Here are the timings for Olive & Ember.")).toBeNull();
      expect(screen.getAllByTestId("ai-user-message")).toHaveLength(1);
      expect(screen.getAllByTestId("ai-assistant-message")).toHaveLength(1);
      expect(screen.getAllByTestId("ai-edit-button")).toHaveLength(1);
      expect(JSON.parse(window.localStorage.getItem(HISTORY_KEY) || "[]")).toHaveLength(1);
    });
  });

  describe("history management", () => {
    it("opens actions from the three-dot menu, closes on outside click, and keeps only one open", async () => {
      readyForJsonChat();
      const first = historyConversation();
      const second = historyConversation({
        conversation_id: "conv_87654321",
        title: "Rooftop cafe with wifi",
        preview: "Quiet rooftop picks",
        updated_at: "2026-12-28T08:00:00+00:00",
      });
      apiClient.get.mockResolvedValue(listEnvelope([first, second]));
      await openHistoryFromFreshWidget(2);

      // Rename and Delete are hidden until the three-dot menu is opened.
      expect(screen.queryByTestId("ai-history-rename")).toBeNull();
      expect(screen.queryByTestId("ai-history-delete")).toBeNull();

      const menuButtons = screen.getAllByTestId("ai-history-menu-button");
      expect(menuButtons).toHaveLength(2);

      fireEvent.click(menuButtons[0]);
      expect(screen.getAllByTestId("ai-history-menu")).toHaveLength(1);
      expect(screen.getByTestId("ai-history-rename")).toBeTruthy();
      expect(screen.getByTestId("ai-history-delete")).toBeTruthy();

      // Opening the second menu closes the first.
      fireEvent.click(menuButtons[1]);
      expect(screen.getAllByTestId("ai-history-menu")).toHaveLength(1);

      // Clicking outside closes the menu.
      fireEvent.mouseDown(document.body);
      expect(screen.queryByTestId("ai-history-menu")).toBeNull();
    });

    it("renames a conversation inline from the three-dot menu and cancels without saving", async () => {
      readyForJsonChat();
      const first = historyConversation();
      const second = historyConversation({
        conversation_id: "conv_87654321",
        title: "Rooftop cafe with wifi",
        preview: "Quiet rooftop picks",
        updated_at: "2026-12-28T08:00:00+00:00",
      });
      apiClient.get.mockResolvedValue(listEnvelope([first, second]));
      await openHistoryFromFreshWidget(2);

      fireEvent.click(screen.getAllByTestId("ai-history-menu-button")[0]);
      fireEvent.click(screen.getByTestId("ai-history-rename"));
      const renameInput = screen.getByTestId("ai-history-rename-input");
      expect(renameInput.value).toBe("Italian dinner in Jaipur");
      fireEvent.change(renameInput, { target: { value: "Unsaved title" } });
      fireEvent.click(screen.getByTestId("ai-history-rename-cancel"));
      expect(screen.queryByTestId("ai-history-rename-input")).toBeNull();
      expect(screen.getByText("Italian dinner in Jaipur")).toBeTruthy();
      expect(apiClient.patch).not.toHaveBeenCalled();

      apiClient.patch.mockResolvedValueOnce({
        data: {
          success: true,
          data: {
            ...first,
            title: "Date night",
            updated_at: "2026-12-28T12:00:00+00:00",
          },
        },
      });
      fireEvent.click(screen.getAllByTestId("ai-history-menu-button")[0]);
      fireEvent.click(screen.getByTestId("ai-history-rename"));
      fireEvent.change(screen.getByTestId("ai-history-rename-input"), {
        target: { value: "Date night" },
      });
      fireEvent.click(screen.getByTestId("ai-history-rename-save"));

      await waitFor(() => expect(screen.getByText("Date night")).toBeTruthy());
      expect(screen.queryByTestId("ai-history-rename-input")).toBeNull();
      expect(screen.getByText("Rooftop cafe with wifi")).toBeTruthy();
      expect(apiClient.patch).toHaveBeenCalledTimes(1);
      expect(apiClient.patch).toHaveBeenCalledWith(
        "/ai/conversations/conv_12345678",
        { title: "Date night" },
        expect.any(Object)
      );
    });

    it("requires inline confirmation before deleting a conversation from the three-dot menu", async () => {
      readyForJsonChat();
      const first = historyConversation();
      const second = historyConversation({
        conversation_id: "conv_87654321",
        title: "Rooftop cafe with wifi",
        preview: "Quiet rooftop picks",
        updated_at: "2026-12-28T08:00:00+00:00",
      });
      apiClient.get.mockResolvedValue(listEnvelope([first, second]));
      apiClient.delete.mockResolvedValue({
        data: {
          success: true,
          data: { conversation_id: "conv_12345678", deleted: true },
        },
      });
      await openHistoryFromFreshWidget(2);

      fireEvent.click(screen.getAllByTestId("ai-history-menu-button")[0]);
      fireEvent.click(screen.getByTestId("ai-history-delete"));
      expect(screen.getByTestId("ai-history-delete-confirm-box")).toBeTruthy();
      expect(screen.getByTestId("ai-history-delete-confirm-box").textContent).toMatch(
        /Italian dinner in Jaipur/
      );
      expect(apiClient.delete).not.toHaveBeenCalled();

      fireEvent.click(screen.getByTestId("ai-history-delete-cancel"));
      expect(screen.queryByTestId("ai-history-delete-confirm-box")).toBeNull();
      expect(screen.getAllByTestId("ai-history-item")).toHaveLength(2);
      expect(apiClient.delete).not.toHaveBeenCalled();

      fireEvent.click(screen.getAllByTestId("ai-history-menu-button")[0]);
      fireEvent.click(screen.getByTestId("ai-history-delete"));
      fireEvent.click(screen.getByTestId("ai-history-delete-confirm"));

      await waitFor(() => expect(apiClient.delete).toHaveBeenCalledTimes(1));
      await waitFor(() => expect(screen.getAllByTestId("ai-history-item")).toHaveLength(1));
      expect(apiClient.delete).toHaveBeenCalledWith(
        "/ai/conversations/conv_12345678",
        expect.any(Object)
      );
      expect(screen.queryByText("Italian dinner in Jaipur")).toBeNull();
      expect(screen.getByText("Rooftop cafe with wifi")).toBeTruthy();
      expect(screen.queryByTestId("ai-history-delete-confirm-box")).toBeNull();
    });

    it("searches history on the server, falls back to local filtering and shows an empty state", async () => {
      readyForJsonChat();
      const first = historyConversation();
      const second = historyConversation({
        conversation_id: "conv_87654321",
        title: "Rooftop cafe with wifi",
        preview: "Quiet rooftop picks",
        updated_at: "2026-12-28T08:00:00+00:00",
      });
      let failItalian = false;
      const listParams = [];
      apiClient.get.mockImplementation((url, options = {}) => {
        if (url !== "/ai/conversations") {
          return Promise.resolve({ data: { success: true, data: { messages: [] } } });
        }
        const q = options?.params?.q || "";
        listParams.push(options?.params);
        if (q === "roof") return Promise.resolve(listEnvelope([second], q));
        if (q === "zzz") return Promise.resolve(listEnvelope([], q));
        if (q === "italian" && failItalian) {
          return Promise.reject({ status: 503, data: { code: "AI_UNAVAILABLE" } });
        }
        return Promise.resolve(listEnvelope([first, second], q || null));
      });
      await openHistoryFromFreshWidget(2);

      const search = screen.getByTestId("ai-history-search");
      fireEvent.change(search, { target: { value: "roof" } });
      await waitFor(() => expect(screen.getAllByTestId("ai-history-item")).toHaveLength(1));
      expect(screen.getByText("Rooftop cafe with wifi")).toBeTruthy();
      expect(screen.queryByText("Italian dinner in Jaipur")).toBeNull();
      expect(apiClient.get).toHaveBeenCalledWith("/ai/conversations", {
        params: { q: "roof", limit: 20 },
        timeout: expect.any(Number),
      });

      fireEvent.change(search, { target: { value: "zzz" } });
      await waitFor(() => expect(screen.getByTestId("ai-history-empty")).toBeTruthy());
      expect(screen.getByTestId("ai-history-empty").textContent).toMatch(
        /No saved chat matches/i
      );

      // When the server search fails, the locally indexed conversations are
      // still filtered client-side instead of showing an error/empty screen.
      failItalian = true;
      fireEvent.change(search, { target: { value: "italian" } });
      await waitFor(() => expect(screen.getByText("Italian dinner in Jaipur")).toBeTruthy());
      await waitFor(() => expect(screen.queryByTestId("ai-history-loading")).toBeNull());
      expect(screen.getAllByTestId("ai-history-item")).toHaveLength(1);
      expect(screen.queryByTestId("ai-history-empty")).toBeNull();
      expect(screen.queryByRole("alert")).toBeNull();

      // Clearing the query reloads the unfiltered list (q is omitted).
      fireEvent.click(screen.getByTestId("ai-history-search-clear"));
      await waitFor(() => expect(screen.getAllByTestId("ai-history-item")).toHaveLength(2));
      await waitFor(() => expect(listParams.at(-1)).toEqual({ limit: 20 }));
      expect(screen.getByTestId("ai-history-search").value).toBe("");
      expect(screen.getByText("Italian dinner in Jaipur")).toBeTruthy();
    });

    it("shows a loading state while the server history request is pending", async () => {
      readyForJsonChat();
      let resolveList;
      const pending = new Promise((resolve) => {
        resolveList = resolve;
      });
      apiClient.get.mockImplementation(() => pending);

      renderWidget();
      fireEvent.click(screen.getByTestId("ai-chat-launcher"));
      fireEvent.click(screen.getByTestId("ai-history-toggle"));

      expect(screen.getByTestId("ai-history-loading")).toBeTruthy();
      expect(screen.getByTestId("ai-history-loading").textContent).toMatch(
        /Loading conversations/i
      );

      resolveList(listEnvelope([historyConversation()]));
      await waitFor(() => expect(screen.getAllByTestId("ai-history-item")).toHaveLength(1));
      expect(screen.queryByTestId("ai-history-loading")).toBeNull();
      expect(screen.getByText("Italian dinner in Jaipur")).toBeTruthy();
    });

    it("removes a conversation that returns 404 CONVERSATION_NOT_FOUND when opened", async () => {
      readyForJsonChat();
      const first = historyConversation();
      apiClient.get.mockImplementation((url) => {
        if (url === "/ai/conversations") return Promise.resolve(listEnvelope([first]));
        if (url === "/ai/conversations/conv_12345678") {
          return Promise.reject({
            status: 404,
            data: { code: "CONVERSATION_NOT_FOUND" },
          });
        }
        return Promise.resolve({ data: { success: true, data: {} } });
      });
      await openHistoryFromFreshWidget(1);

      fireEvent.click(screen.getByTestId("ai-history-open"));

      await waitFor(() => expect(screen.getByRole("alert")).toBeTruthy());
      expect(screen.getByRole("alert").textContent).toMatch(/no longer available/i);
      await waitFor(() => expect(screen.queryByTestId("ai-history-item")).toBeNull());
      expect(screen.queryByText("Italian dinner in Jaipur")).toBeNull();
      expect(screen.getByText("No conversations yet")).toBeTruthy();
      expect(JSON.parse(window.localStorage.getItem(HISTORY_KEY) || "[]")).toEqual([]);
      expect(apiClient.get).toHaveBeenCalledWith(
        "/ai/conversations/conv_12345678",
        expect.any(Object)
      );
    });
  });
});
