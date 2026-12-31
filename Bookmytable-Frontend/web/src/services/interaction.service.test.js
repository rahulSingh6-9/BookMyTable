// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";

vi.mock("@/lib/api", () => ({
  default: {
    post: vi.fn(),
  },
}));

import apiClient from "@/lib/api";
import {
  trackInteraction,
  trackOncePerSession,
  getAnonymousId,
  buildInteractionRequestBody,
  resetInteractionTracker,
  CLIENT_TRACKABLE_ACTIONS,
} from "./interaction.service";

// jsdom in this project's vitest setup does not always expose working Web Storage,
// so provide an in-memory Storage implementation when it is missing/blocked.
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
    // fall through to the in-memory shim
  }
  Object.defineProperty(window, name, { value: createMemoryStorage(), configurable: true });
};

ensureStorage("localStorage");
ensureStorage("sessionStorage");

describe("interaction.service", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.localStorage.clear();
    window.sessionStorage.clear();
    resetInteractionTracker();
    apiClient.post.mockResolvedValue({ data: { success: true, data: { recorded: true } } });
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("generates and persists a valid anonymous id", () => {
    const first = getAnonymousId();
    expect(first).toMatch(/^[A-Za-z0-9_-]{8,64}$/);
    expect(window.localStorage.getItem("bmt_anonymous_id")).toBe(first);
    expect(getAnonymousId()).toBe(first);
  });

  it("sends a sanitized tracking request to POST /interactions", async () => {
    const result = await trackInteraction("restaurant_card_click", {
      restaurant_id: "64b7f0c2a1b2c3d4e5f60720",
      metadata: {
        source_page: "discover",
        position: 2,
        is_demo_slot: false,
        empty_value: "",
        nested: { bad: true },
        auth_token: "should-be-dropped",
      },
      // identity/source/timestamp fields from callers must never be forwarded
      user_id: "spoofed-user",
      source: "server",
      timestamp: "1999-01-01",
    });

    expect(result).toEqual({ recorded: true });
    expect(apiClient.post).toHaveBeenCalledTimes(1);
    const [url, body, config] = apiClient.post.mock.calls[0];
    expect(url).toBe("/interactions");
    expect(config).toMatchObject({ timeout: 5000 });

    expect(body.action).toBe("restaurant_card_click");
    expect(body.restaurant_id).toBe("64b7f0c2a1b2c3d4e5f60720");
    expect(body.anonymous_id).toMatch(/^[A-Za-z0-9_-]{8,64}$/);
    expect(body.client_event_id).toMatch(/^[A-Za-z0-9_-]{8,64}$/);
    expect(body.metadata).toEqual({ source_page: "discover", position: 2, is_demo_slot: false });
    expect(body.user_id).toBeUndefined();
    expect(body.source).toBeUndefined();
    expect(body.timestamp).toBeUndefined();
  });

  it("only allows browser-reportable actions", async () => {
    for (const action of ["favorite_add", "favorite_remove", "booking_complete", "booking_cancel", "admin_hack"]) {
      await expect(trackInteraction(action, { restaurant_id: "r1" })).resolves.toBeNull();
    }
    expect(apiClient.post).not.toHaveBeenCalled();
    expect(CLIENT_TRACKABLE_ACTIONS).not.toContain("booking_complete");
    expect(CLIENT_TRACKABLE_ACTIONS).not.toContain("favorite_add");
  });

  it("never tracks demo restaurants", async () => {
    await expect(
      trackInteraction("restaurant_card_click", { restaurant_id: "demo-1", isDemo: true })
    ).resolves.toBeNull();
    expect(apiClient.post).not.toHaveBeenCalled();
  });

  it("dedupes rapid identical events but allows distinct events", async () => {
    await trackInteraction("restaurant_card_click", {
      restaurant_id: "r1",
      metadata: { source_page: "discover" },
    });
    // Same event immediately again -> swallowed
    await trackInteraction("restaurant_card_click", {
      restaurant_id: "r1",
      metadata: { source_page: "discover" },
    });
    // Different restaurant -> allowed
    await trackInteraction("restaurant_card_click", {
      restaurant_id: "r2",
      metadata: { source_page: "discover" },
    });
    expect(apiClient.post).toHaveBeenCalledTimes(2);
  });

  it("allows the same event again after the dedupe window", async () => {
    await trackInteraction("restaurant_card_click", { restaurant_id: "r1" }, { dedupeWindowMs: 0 });
    await trackInteraction("restaurant_card_click", { restaurant_id: "r1" }, { dedupeWindowMs: 0 });
    expect(apiClient.post).toHaveBeenCalledTimes(2);
  });

  it("swallows API failures and never rejects", async () => {
    apiClient.post.mockRejectedValueOnce(new Error("network down"));
    await expect(
      trackInteraction("restaurant_search", { search_query: "biryani" })
    ).resolves.toBeNull();
  });

  it("swallows synchronous client failures", async () => {
    apiClient.post.mockImplementationOnce(() => {
      throw new Error("client crashed");
    });
    await expect(trackInteraction("restaurant_search", { search_query: "biryani" })).resolves.toBeNull();
  });

  it("fires once-per-session events only once per scope key", async () => {
    await trackOncePerSession("restaurant_view", "r1", { restaurant_id: "r1" });
    await trackOncePerSession("restaurant_view", "r1", { restaurant_id: "r1" });
    await trackOncePerSession("restaurant_view", "r2", { restaurant_id: "r2" });
    await trackOncePerSession("restaurant_details_open", "r1", {
      restaurant_id: "r1",
      metadata: { tab: "overview" },
    });

    expect(apiClient.post).toHaveBeenCalledTimes(3);
    expect(window.sessionStorage.getItem("bmt_tracked:restaurant_view:r1")).toBe("1");
  });

  it("does not fire once-per-session events when the session flag already exists", async () => {
    window.sessionStorage.setItem("bmt_tracked:restaurant_view:r9", "1");
    resetInteractionTracker();
    await expect(trackOncePerSession("restaurant_view", "r9", { restaurant_id: "r9" })).resolves.toBeNull();
    expect(apiClient.post).not.toHaveBeenCalled();
  });

  it("omits optional fields that are not provided", () => {
    const body = buildInteractionRequestBody("search_filter_apply", {
      metadata: { filter_type: "cuisine", filter_value: "Italian" },
    });
    expect(body.restaurant_id).toBeUndefined();
    expect(body.menu_item_id).toBeUndefined();
    expect(body.search_query).toBeUndefined();
    expect(body.metadata).toEqual({ filter_type: "cuisine", filter_value: "Italian" });
  });
});
