/**
 * AI Restaurant Discovery assistant — Node proxy + availability bridge tests.
 *
 * Fully isolated:
 *  - A local fake FastAPI upstream is started on an ephemeral port.
 *  - Redis is disabled (env cleared before env.js import) so the rate limiter
 *    uses its bounded in-process fallback (not fail-open).
 *  - MongoDB is never contacted: the existing availability service's Mongoose
 *    model statics are mocked with node:test `mock.method`.
 */
import test, { before, after, beforeEach, afterEach, mock } from "node:test";
import assert from "node:assert/strict";
import http from "node:http";
import express from "express";
import jwt from "jsonwebtoken";

// Identity/secret values are test-only and set BEFORE importing env.js so the
// project's real `.env` file can never leak into or override them.
const TEST_INTERNAL_SECRET = "test-ai-internal-secret";
const TEST_JWT_SECRET = "test-ai-jwt-secret";
process.env.REDIS_URL = "";
process.env.KV_URL = "";
process.env.JWT_SECRET = TEST_JWT_SECRET;
process.env.AI_INTERNAL_SECRET = TEST_INTERNAL_SECRET;
process.env.AI_CHAT_TIMEOUT_MS = "1000";
process.env.AI_STREAM_TIMEOUT_MS = "1200";
process.env.AI_HEALTH_TIMEOUT_MS = "700";

const TEST_USER_ID = "64b7f0c2a1b2c3d4e5f60718";
const TEST_OTHER_USER_ID = "64b7f0c2a1b2c3d4e5f60719";
const TEST_CORRELATION_USER_ID = "64b7f0c2a1b2c3d4e5f60721";
const TEST_CONVERSATION_ID = "conv_12345678";
const TEST_BRANCH_ID = "64b7f0c2a1b2c3d4e5f60730";
const TEST_DATE = "2026-12-28"; // Monday

/* ------------------------------------------------------------------ */
/* Fake FastAPI upstream                                              */
/* ------------------------------------------------------------------ */
const received = [];
let upstreamOverride = null;
const upstreamStreams = { opened: 0, last: null };

const defaultUpstream = (info) => {
  if (info.method === "POST" && info.url === "/ai/chat") {
    return {
      status: 200,
      body: {
        conversation_id: TEST_CONVERSATION_ID,
        message: "Here are some great picks for you.",
        intent: "cuisine_search",
        preferences: { city: "Jaipur", cuisines: ["Italian"] },
        recommendations: [
          {
            restaurant_id: "64b7f0c2a1b2c3d4e5f60720",
            name: "Olive & Ember",
            slug: "olive-ember",
            cuisines: ["Italian"],
            average_rating: 4.6,
            total_reviews: 128,
            cost_for_two: 1400,
            city: "Jaipur",
            area: "C-Scheme",
            detail_url: "/restaurant/olive-ember",
            booking_url: "/restaurant/olive-ember/book",
            reason: "Romantic Italian setting in C-Scheme.",
            matched_preferences: ["Cuisine: Italian"],
            score_source: "structured_fallback",
          },
        ],
        follow_up_question: "Want a budget-friendly option too?",
        follow_up_suggestions: ["Under ₹1,000"],
        sources: [],
        metadata: {
          rag_used: false,
          ml_used: false,
          ranking_mode: "structured_fallback",
          degraded: false,
          latency_ms: {},
          token_usage: {},
        },
      },
    };
  }
  if (info.method === "GET" && info.url.startsWith("/ai/conversations/")) {
    return {
      status: 200,
      body: {
        conversation_id: TEST_CONVERSATION_ID,
        title: "Italian dinner in Jaipur",
        created_at: "2026-12-24T10:00:00+00:00",
        updated_at: "2026-12-24T10:00:05+00:00",
        expires_at: "2027-01-23T10:00:05+00:00",
        preferences: { city: "Jaipur" },
        messages: [
          { role: "user", content: "Italian in Jaipur", at: "2026-12-24T10:00:00+00:00", recommendations: [] },
          {
            role: "assistant",
            content: "Here are some great picks for you.",
            at: "2026-12-24T10:00:05+00:00",
            recommendations: [],
          },
        ],
      },
    };
  }
  if (info.method === "DELETE" && info.url.startsWith("/ai/conversations/")) {
    return { status: 200, body: { conversation_id: TEST_CONVERSATION_ID, deleted: true } };
  }
  if (info.method === "GET" && info.url.startsWith("/ai/health")) {
    return {
      status: 200,
      body: {
        status: "ok",
        service: "bookmytable-ai-assistant",
        checks: { mongo: true, gemini: { configured: true }, rag_enabled: true },
      },
    };
  }
  return { status: 404, body: { code: "NOT_FOUND", message: "Unknown upstream route" } };
};

const upstreamServer = http.createServer(async (req, res) => {
  let raw = "";
  for await (const chunk of req) raw += chunk;
  let body = null;
  if (raw) {
    try {
      body = JSON.parse(raw);
    } catch {
      body = raw;
    }
  }
  const info = { method: req.method, url: req.url, headers: req.headers, body };
  received.push(info);
  const result = upstreamOverride ? await upstreamOverride(info) : defaultUpstream(info);
  if (result.delayMs) {
    await new Promise((resolve) => setTimeout(resolve, result.delayMs));
  }
  if (res.writableEnded || res.destroyed) return;

  if (result.sse) {
    // Server-Sent Events fake: optional per-frame delay, mid-stream socket
    // drop and an open-ended stream to exercise timeout / client disconnect.
    upstreamStreams.opened += 1;
    let finishedNormally = false;
    const handle = { closedEarly: false, completed: false };
    upstreamStreams.last = handle;
    res.on("close", () => {
      if (finishedNormally) handle.completed = true;
      else handle.closedEarly = true;
    });
    res.writeHead(result.status ?? 200, {
      "Content-Type": "text/event-stream; charset=utf-8",
      "Cache-Control": "no-cache",
    });
    const frames = Array.isArray(result.sse) ? result.sse : [result.sse];
    for (const frame of frames) {
      if (res.destroyed || res.writableEnded) return;
      res.write(typeof frame === "string" ? frame : frame.raw);
      const delay = typeof frame === "object" && frame.delayMs ? frame.delayMs : result.chunkDelayMs;
      if (delay) await new Promise((resolve) => setTimeout(resolve, delay));
    }
    if (result.hangAfterChunks) {
      await new Promise((resolve) => res.on("close", resolve));
      return;
    }
    if (result.destroyAfterChunks) {
      res.destroy();
      return;
    }
    finishedNormally = true;
    res.end();
    return;
  }

  res.writeHead(result.status ?? 200, { "Content-Type": "application/json" });
  res.end(result.rawBody !== undefined ? result.rawBody : JSON.stringify(result.body ?? {}));
});

await new Promise((resolve) => upstreamServer.listen(0, "127.0.0.1", resolve));
const upstreamBaseUrl = `http://127.0.0.1:${upstreamServer.address().port}`;
process.env.AI_SERVICE_URL = upstreamBaseUrl;

const { env } = await import("../src/config/env.js");
const { default: aiRouter } = await import("../src/modules/ai/routes/ai.routes.js");
const { errorHandler } = await import("../src/middleware/error.middleware.js");
const { correlationMiddleware } = await import("../src/middleware/correlation.middleware.js");
const { default: RestaurantBranch } = await import("../src/models/restaurant.model.js");
const { default: RestaurantSettings } = await import("../src/models/restaurantSettings.model.js");
const { default: Table } = await import("../src/models/table.model.js");
const { default: Booking } = await import("../src/models/booking.model.js");

/* ------------------------------------------------------------------ */
/* Test HTTP app                                                       */
/* ------------------------------------------------------------------ */
let server;
let baseUrl;

const signToken = (payload = {}) =>
  jwt.sign(
    { id: TEST_USER_ID, roles: ["customer"], permissions: [], scope: "web", ...payload },
    env.JWT_SECRET,
    { expiresIn: "1h" }
  );

const request = async (method, path, { body, headers = {} } = {}) => {
  const res = await fetch(`${baseUrl}${path}`, {
    method,
    headers: {
      ...(body !== undefined ? { "Content-Type": "application/json" } : {}),
      ...headers,
    },
    ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
  });
  const json = await res.json().catch(() => null);
  return { status: res.status, body: json, headers: res.headers };
};

const authHeaders = (payload) => ({ Authorization: `Bearer ${signToken(payload)}` });

const defaultOpeningHours = () => ({
  sun: { open: 600, close: 1320, isClosed: false },
  mon: { open: 600, close: 1320, isClosed: false },
  tue: { open: 600, close: 1320, isClosed: false },
  wed: { open: 600, close: 1320, isClosed: false },
  thu: { open: 600, close: 1320, isClosed: false },
  fri: { open: 600, close: 1320, isClosed: false },
  sat: { open: 600, close: 1320, isClosed: false },
});

const mockAvailabilityModels = ({ branch, settings = {}, tables = [], bookings = [] }) => {
  mock.method(RestaurantBranch, "findOne", () => ({ lean: async () => branch }));
  mock.method(RestaurantSettings, "findOne", () => ({ lean: async () => settings }));
  mock.method(Table, "find", () => ({ lean: async () => tables }));
  mock.method(Booking, "find", () => ({ lean: async () => bookings }));
};

const makeTable = (overrides = {}) => ({
  _id: "table-1",
  tableCode: "T1",
  capacity: 4,
  type: "Indoor",
  status: "active",
  resolvedPrice: 0,
  priceSource: "none",
  floorLabel: "Main Floor",
  sectionLabel: "General",
  ...overrides,
});

before(async () => {
  const app = express();
  app.use(correlationMiddleware);
  app.use(express.json());
  app.use("/api/ai", aiRouter);
  app.use(errorHandler);
  await new Promise((resolve) => {
    server = app.listen(0, "127.0.0.1", resolve);
  });
  baseUrl = `http://127.0.0.1:${server.address().port}`;
});

after(async () => {
  if (server) {
    await new Promise((resolve) => server.close(resolve));
    server.closeAllConnections?.();
  }
  upstreamServer.closeAllConnections?.();
  await new Promise((resolve) => upstreamServer.close(resolve));
});

beforeEach(() => {
  received.length = 0;
  upstreamOverride = null;
  upstreamStreams.opened = 0;
  upstreamStreams.last = null;
});

afterEach(() => {
  mock.restoreAll();
});

/* ------------------------------------------------------------------ */
/* Configuration + route preservation                                  */
/* ------------------------------------------------------------------ */

test("AI runtime env is configured from AI_* variables with safe defaults", () => {
  assert.equal(env.AI_SERVICE_URL, upstreamBaseUrl);
  assert.equal(env.AI_INTERNAL_SECRET, TEST_INTERNAL_SECRET);
  assert.equal(env.AI_CHAT_TIMEOUT_MS, 1000);
  assert.equal(env.AI_STREAM_TIMEOUT_MS, 1200);
  assert.equal(env.AI_HEALTH_TIMEOUT_MS, 700);
});

test("existing POST /generate-description route is preserved alongside new AI routes", () => {
  const routes = aiRouter.stack
    .filter((layer) => layer.route)
    .map((layer) => `${Object.keys(layer.route.methods).join(",")} ${layer.route.path}`);
  assert.ok(routes.includes("post /generate-description"), "legacy route must remain");
  assert.ok(routes.includes("post /chat"));
  assert.ok(routes.includes("post /chat/stream"));
  assert.ok(routes.includes("get /conversations"));
  assert.ok(routes.includes("get /conversations/:id"));
  assert.ok(routes.includes("patch /conversations/:id"));
  assert.ok(routes.includes("delete /conversations/:id"));
  assert.ok(routes.includes("post /conversations/:id/messages/:messageId/edit"));
  assert.ok(routes.includes("post /conversations/:id/messages/:messageId/regenerate"));
  assert.ok(routes.includes("put /conversations/:id/messages/:messageId/feedback"));
  assert.ok(routes.includes("get /health"));
  assert.ok(routes.includes("get /internal/availability"));
});

/* ------------------------------------------------------------------ */
/* Proxy auth + identity                                               */
/* ------------------------------------------------------------------ */

test("POST /api/ai/chat requires an authenticated user", async () => {
  const { status, body } = await request("POST", "/api/ai/chat", {
    body: { message: "Italian in Jaipur" },
  });
  assert.equal(status, 401);
  assert.equal(body.success, false);
  assert.equal(received.length, 0);
});

test("AI error responses carry a valid correlation id and never expose stack traces", async () => {
  const userAuth = authHeaders({ id: TEST_CORRELATION_USER_ID });

  const unauth = await request("POST", "/api/ai/chat", {
    headers: { "X-Correlation-Id": "corr-unauth-12345" },
    body: { message: "Hi" },
  });
  assert.equal(unauth.status, 401);
  assert.equal(unauth.headers.get("x-correlation-id"), "corr-unauth-12345");
  assert.equal(unauth.body.correlationId, "corr-unauth-12345");

  const validation = await request("POST", "/api/ai/chat", {
    headers: { ...userAuth, "X-Correlation-Id": "corr-validation-12345" },
    body: { message: "" },
  });
  assert.equal(validation.status, 400);
  assert.equal(validation.headers.get("x-correlation-id"), "corr-validation-12345");
  assert.equal(validation.body.correlationId, "corr-validation-12345");

  upstreamOverride = () => ({ status: 404, body: { code: "conversation_not_found" } });
  const notFound = await request("POST", "/api/ai/chat", {
    headers: { ...userAuth, "X-Correlation-Id": "corr-notfound-12345" },
    body: { message: "Hi" },
  });
  assert.equal(notFound.status, 404);
  assert.equal(notFound.headers.get("x-correlation-id"), "corr-notfound-12345");
  assert.equal(notFound.body.correlationId, "corr-notfound-12345");

  const previousNodeEnv = process.env.NODE_ENV;
  process.env.NODE_ENV = "development";
  try {
    mock.method(console, "error", () => {});
    upstreamOverride = () => ({
      status: 503,
      body: { code: "gemini_unavailable", message: "busy" },
    });
    const unavailable = await request("POST", "/api/ai/chat", {
      headers: { ...userAuth, "X-Correlation-Id": "corr-unavailable-12345" },
      body: { message: "Hi" },
    });
    assert.equal(unavailable.status, 503);
    assert.equal(unavailable.headers.get("x-correlation-id"), "corr-unavailable-12345");
    assert.equal(unavailable.body.correlationId, "corr-unavailable-12345");
    assert.equal("stack" in unavailable.body, false);
    assert.equal(JSON.stringify(unavailable.body).includes("at "), false);
  } finally {
    if (previousNodeEnv === undefined) delete process.env.NODE_ENV;
    else process.env.NODE_ENV = previousNodeEnv;
  }

  // Missing or unsafe client IDs are replaced, and the generated ID is echoed.
  const absent = await request("POST", "/api/ai/chat", {
    headers: userAuth,
    body: { message: "" },
  });
  assert.equal(absent.status, 400);
  const absentId = absent.headers.get("x-correlation-id");
  assert.match(absentId, /^[A-Za-z0-9_-]{8,64}$/);
  assert.equal(absent.body.correlationId, absentId);

  const malformed = await request("POST", "/api/ai/chat", {
    headers: { ...userAuth, "X-Correlation-Id": "bad id!" },
    body: { message: "" },
  });
  assert.equal(malformed.status, 400);
  const malformedId = malformed.headers.get("x-correlation-id");
  assert.match(malformedId, /^[A-Za-z0-9_-]{8,64}$/);
  assert.notEqual(malformedId, "bad id!");
  assert.equal(malformed.body.correlationId, malformedId);
});

test("chat proxies with server-derived identity and hides the internal secret from the response", async () => {
  const { status, body, headers } = await request("POST", "/api/ai/chat", {
    headers: { ...authHeaders(), "X-Correlation-Id": "corr-test-12345" },
    body: {
      message: "  Romantic Italian in Jaipur  ",
      conversationId: TEST_CONVERSATION_ID,
      clientContext: { city: "Jaipur", area: "C-Scheme" },
    },
  });

  assert.equal(status, 200);
  assert.equal(body.success, true);
  assert.equal(body.data.conversation_id, TEST_CONVERSATION_ID);
  assert.equal(body.data.recommendations[0].name, "Olive & Ember");
  assert.equal(body.meta.correlationId, "corr-test-12345");
  assert.equal(headers.get("x-correlation-id"), "corr-test-12345");

  assert.equal(received.length, 1);
  const upstream = received[0];
  assert.equal(upstream.method, "POST");
  assert.equal(upstream.url, "/ai/chat");
  assert.equal(upstream.headers["x-internal-secret"], TEST_INTERNAL_SECRET);
  assert.equal(upstream.headers["x-user-id"], TEST_USER_ID);
  assert.equal(upstream.headers["x-correlation-id"], "corr-test-12345");
  assert.deepEqual(upstream.body, {
    message: "Romantic Italian in Jaipur",
    conversation_id: TEST_CONVERSATION_ID,
    client_context: { city: "Jaipur", area: "C-Scheme" },
  });
  assert.equal(JSON.stringify(body).includes(TEST_INTERNAL_SECRET), false);
});

test("a spoofed x-user-id header is overwritten by the verified JWT identity", async () => {
  const { status, body } = await request("POST", "/api/ai/chat", {
    headers: { ...authHeaders(), "X-User-Id": TEST_OTHER_USER_ID },
    body: { message: "Best biryani in Kota" },
  });
  assert.equal(status, 200);
  assert.equal(body.success, true);
  assert.equal(received.length, 1);
  assert.equal(received[0].headers["x-user-id"], TEST_USER_ID);
  assert.notEqual(received[0].headers["x-user-id"], TEST_OTHER_USER_ID);
});

test("client-supplied user_id in the body is rejected (never silently trusted)", async () => {
  const { status, body } = await request("POST", "/api/ai/chat", {
    headers: authHeaders(),
    body: { message: "Italian in Jaipur", user_id: TEST_OTHER_USER_ID },
  });
  assert.equal(status, 400);
  assert.equal(body.code, "VALIDATION_ERROR");
  assert.equal(received.length, 0);
});

test("chat body is strictly validated", async () => {
  const cases = [
    {},
    { message: "" },
    { message: "   " },
    { message: "x".repeat(2001) },
    { message: "ok", extra_field: true },
    { message: "ok", conversationId: "bad id!" },
    { message: "ok", clientContext: { city: "Jaipur", user_id: "x" } },
  ];
  for (const payload of cases) {
    const { status, body } = await request("POST", "/api/ai/chat", {
      headers: authHeaders(),
      body: payload,
    });
    assert.equal(status, 400, `payload should be rejected: ${JSON.stringify(payload).slice(0, 60)}`);
    assert.equal(body.code, "VALIDATION_ERROR");
  }
  assert.equal(received.length, 0);
});

test("blank clientContext fields are omitted from the upstream payload", async () => {
  const { status } = await request("POST", "/api/ai/chat", {
    headers: authHeaders(),
    body: { message: "Hello", clientContext: { city: "  ", area: "" } },
  });
  assert.equal(status, 200);
  assert.deepEqual(received[0].body, { message: "Hello" });
});

/* ------------------------------------------------------------------ */
/* Proxy error mapping                                                 */
/* ------------------------------------------------------------------ */

test("upstream 404 maps to CONVERSATION_NOT_FOUND", async () => {
  upstreamOverride = () => ({
    status: 404,
    body: { code: "conversation_not_found", message: "Conversation not found" },
  });
  const { status, body } = await request("POST", "/api/ai/chat", {
    headers: authHeaders(),
    body: { message: "Hi", conversationId: TEST_CONVERSATION_ID },
  });
  assert.equal(status, 404);
  assert.equal(body.code, "CONVERSATION_NOT_FOUND");
});

test("uncoded upstream 404 maps to 503 AI_UNAVAILABLE instead of CONVERSATION_NOT_FOUND", async () => {
  upstreamOverride = () => ({
    status: 404,
    body: { detail: "Not Found" },
  });
  const { status, body } = await request("POST", "/api/ai/chat", {
    headers: authHeaders({ id: "user_404_check_0001" }),
    body: { message: "Hi", conversationId: TEST_CONVERSATION_ID },
  });
  assert.equal(status, 503);
  assert.equal(body.code, "AI_UNAVAILABLE");
});

test("upstream 422 validation errors map to 400 VALIDATION_ERROR", async () => {
  upstreamOverride = () => ({
    status: 422,
    body: { detail: [{ msg: "field required", loc: ["body", "message"] }] },
  });
  const { status, body } = await request("POST", "/api/ai/chat", {
    headers: authHeaders(),
    body: { message: "Hi" },
  });
  assert.equal(status, 400);
  assert.equal(body.code, "VALIDATION_ERROR");
  assert.equal(body.message, "Please check your message and try again.");
});

test("upstream 429 maps to AI_RATE_LIMITED", async () => {
  upstreamOverride = () => ({
    status: 429,
    body: { code: "rate_limited", message: "Slow down" },
  });
  const { status, body } = await request("POST", "/api/ai/chat", {
    headers: authHeaders(),
    body: { message: "Hi" },
  });
  assert.equal(status, 429);
  assert.equal(body.code, "AI_RATE_LIMITED");
});

test("upstream 401/403 become 503 AI_UNAVAILABLE so browser sessions are never logged out", async () => {
  for (const upstreamStatus of [401, 403]) {
    upstreamOverride = () => ({ status: upstreamStatus, body: { message: "bad secret" } });
    const { status, body } = await request("POST", "/api/ai/chat", {
      headers: authHeaders(),
      body: { message: "Hi" },
    });
    assert.equal(status, 503);
    assert.equal(body.code, "AI_UNAVAILABLE");
    assert.equal(body.message.includes("bad secret"), false);
  }
});

test("upstream 5xx maps to 503 AI_UNAVAILABLE (or the upstream safe code)", async () => {
  upstreamOverride = () => ({
    status: 503,
    body: { code: "gemini_unavailable", message: "The AI assistant is temporarily unavailable." },
  });
  const { status, body } = await request("POST", "/api/ai/chat", {
    headers: authHeaders(),
    body: { message: "Hi" },
  });
  assert.equal(status, 503);
  assert.equal(body.code, "gemini_unavailable");

  upstreamOverride = () => ({ status: 500, body: { message: "Traceback secret.py" } });
  const second = await request("POST", "/api/ai/chat", {
    headers: authHeaders(),
    body: { message: "Hi" },
  });
  assert.equal(second.status, 503);
  assert.equal(second.body.code, "AI_UNAVAILABLE");
  assert.equal(second.body.message.includes("Traceback"), false);
});

test("a slow upstream request times out with 504 AI_TIMEOUT", async () => {
  upstreamOverride = () => ({
    status: 200,
    delayMs: 1400,
    body: { conversation_id: TEST_CONVERSATION_ID, message: "late" },
  });
  const started = Date.now();
  const { status, body } = await request("POST", "/api/ai/chat", {
    headers: authHeaders(),
    body: { message: "Hi" },
  });
  const elapsed = Date.now() - started;
  assert.equal(status, 504);
  assert.equal(body.code, "AI_TIMEOUT");
  assert.ok(elapsed < 1400, `should abort before upstream responds (took ${elapsed}ms)`);
});

test("non-JSON 2xx upstream responses are treated as unavailable", async () => {
  upstreamOverride = () => ({ status: 200, rawBody: "<html>not json</html>" });
  const { status, body } = await request("POST", "/api/ai/chat", {
    headers: authHeaders(),
    body: { message: "Hi" },
  });
  assert.equal(status, 503);
  assert.equal(body.code, "AI_UNAVAILABLE");
});

/* ------------------------------------------------------------------ */
/* Conversations + health                                              */
/* ------------------------------------------------------------------ */

test("GET and DELETE conversation forward the verified user id and validate ids", async () => {
  const got = await request("GET", `/api/ai/conversations/${TEST_CONVERSATION_ID}`, {
    headers: authHeaders(),
  });
  assert.equal(got.status, 200);
  assert.equal(got.body.data.conversation_id, TEST_CONVERSATION_ID);
  assert.equal(got.body.data.messages.length, 2);
  assert.equal(received[0].method, "GET");
  assert.equal(received[0].url, `/ai/conversations/${TEST_CONVERSATION_ID}`);
  assert.equal(received[0].headers["x-user-id"], TEST_USER_ID);
  assert.equal(received[0].headers["x-internal-secret"], TEST_INTERNAL_SECRET);

  const deleted = await request("DELETE", `/api/ai/conversations/${TEST_CONVERSATION_ID}`, {
    headers: authHeaders(),
  });
  assert.equal(deleted.status, 200);
  assert.equal(deleted.body.data.deleted, true);
  assert.equal(received[1].method, "DELETE");
  assert.equal(received[1].url, `/ai/conversations/${TEST_CONVERSATION_ID}`);

  const before = received.length;
  const bad = await request("GET", "/api/ai/conversations/bad", { headers: authHeaders() });
  assert.equal(bad.status, 400);
  assert.equal(bad.body.code, "VALIDATION_ERROR");
  const badDelete = await request("DELETE", "/api/ai/conversations/..%2Fother", {
    headers: authHeaders(),
  });
  assert.equal(badDelete.status, 400);
  assert.equal(received.length, before, "invalid ids must not reach upstream");
});

test("DELETE of a missing/foreign conversation maps upstream 404 to CONVERSATION_NOT_FOUND", async () => {
  upstreamOverride = () => ({ status: 404, body: { code: "conversation_not_found" } });
  const { status, body } = await request("DELETE", `/api/ai/conversations/${TEST_CONVERSATION_ID}`, {
    headers: authHeaders(),
  });
  assert.equal(status, 404);
  assert.equal(body.code, "CONVERSATION_NOT_FOUND");
  // The upstream must receive the caller identity (ownership is enforced upstream)
  assert.equal(received[0].headers["x-user-id"], TEST_USER_ID);
});

test("health is proxied and live Gemini probing is restricted to admins", async () => {
  const regular = await request("GET", "/api/ai/health?probe=gemini", {
    headers: authHeaders({ id: TEST_USER_ID, roles: ["customer"] }),
  });
  assert.equal(regular.status, 200);
  assert.equal(regular.body.data.status, "ok");
  assert.equal(received[0].url, "/ai/health");
  assert.equal(received[0].headers["x-user-id"], undefined, "health does not need user identity");

  const admin = await request("GET", "/api/ai/health?probe=gemini", {
    headers: authHeaders({ id: TEST_USER_ID, roles: ["admin"] }),
  });
  assert.equal(admin.status, 200);
  assert.equal(received[1].url, "/ai/health?probe=gemini");
});

/* ------------------------------------------------------------------ */
/* Internal availability bridge (reuses generateAvailability)          */
/* ------------------------------------------------------------------ */

test("internal availability rejects missing or invalid internal secrets", async () => {
  const missing = await request(
    "GET",
    `/api/ai/internal/availability?branchSlug=olive-ember&date=${TEST_DATE}&guests=2`
  );
  assert.equal(missing.status, 401);

  const wrong = await request(
    "GET",
    `/api/ai/internal/availability?branchSlug=olive-ember&date=${TEST_DATE}&guests=2`,
    { headers: { "X-Internal-Secret": "wrong-secret" } }
  );
  assert.equal(wrong.status, 401);
});

test("internal availability validates query parameters before touching the database", async () => {
  const headers = { "X-Internal-Secret": TEST_INTERNAL_SECRET };
  const cases = [
    "branchSlug=olive-ember&date=2026-13-40&guests=2",
    "branchSlug=olive-ember&date=not-a-date&guests=2",
    "branchSlug=olive-ember&date=2026-12-28&guests=0",
    "branchSlug=olive-ember&date=2026-12-28&guests=2&extra=1",
    "date=2026-12-28&guests=2",
    "branchSlug=../etc&date=2026-12-28&guests=2",
  ];
  for (const query of cases) {
    const { status } = await request("GET", `/api/ai/internal/availability?${query}`, { headers });
    assert.equal(status, 400, `query should be rejected: ${query}`);
  }
});

test("internal availability returns real table/slot data from generateAvailability", async () => {
  mockAvailabilityModels({
    branch: { _id: TEST_BRANCH_ID, slug: "olive-ember", openingHours: defaultOpeningHours() },
    settings: { timeSlotInterval: 30, slotDuration: 60, tableBufferMinutes: 15 },
    tables: [
      makeTable({ _id: "table-1", tableCode: "T1", capacity: 4, type: "Indoor" }),
      makeTable({ _id: "table-2", tableCode: "T2", capacity: 2, type: "Outdoor" }),
      makeTable({ _id: "table-3", tableCode: "T3", capacity: 1, type: "Indoor" }),
    ],
    bookings: [],
  });

  const { status, body, headers } = await request(
    "GET",
    `/api/ai/internal/availability?branchSlug=olive-ember&date=${TEST_DATE}&guests=2`,
    { headers: { "X-Internal-Secret": TEST_INTERNAL_SECRET } }
  );

  assert.equal(status, 200);
  assert.equal(body.success, true);
  assert.equal(headers.get("cache-control"), "no-store");
  // table-3 (capacity 1) is filtered out by the existing service
  assert.equal(body.data.tables.length, 2);
  assert.deepEqual(
    body.data.tables.map((t) => t.name).sort(),
    ["T1", "T2"]
  );
  // 10:00 -> 21:00 every 30 minutes, last seating needs 60 minutes before 22:00
  assert.equal(body.data.slots.length, 23);
  assert.equal(body.data.slots[0], "10:00");
  assert.equal(body.data.slots[body.data.slots.length - 1], "21:00");
  assert.equal(body.data.tables[0].availableSlots.length, 23);
});

test("internal availability filters by tableType and respects existing bookings", async () => {
  mockAvailabilityModels({
    branch: { _id: TEST_BRANCH_ID, slug: "olive-ember", openingHours: defaultOpeningHours() },
    settings: { timeSlotInterval: 30, slotDuration: 60, tableBufferMinutes: 15 },
    tables: [
      makeTable({ _id: "table-1", tableCode: "T1", capacity: 4, type: "Indoor" }),
      makeTable({ _id: "table-2", tableCode: "T2", capacity: 2, type: "Outdoor" }),
    ],
    bookings: [
      {
        tableId: "table-1",
        restaurantId: TEST_BRANCH_ID,
        date: TEST_DATE,
        time: "12:00",
        status: "confirmed",
      },
    ],
  });

  const outdoor = await request(
    "GET",
    `/api/ai/internal/availability?branchSlug=olive-ember&date=${TEST_DATE}&guests=2&tableType=outdoor`,
    { headers: { "X-Internal-Secret": TEST_INTERNAL_SECRET } }
  );
  assert.equal(outdoor.status, 200);
  assert.deepEqual(
    outdoor.body.data.tables.map((t) => t.name),
    ["T2"]
  );

  const indoor = await request(
    "GET",
    `/api/ai/internal/availability?branchSlug=olive-ember&date=${TEST_DATE}&guests=2&tableType=Indoor`,
    { headers: { "X-Internal-Secret": TEST_INTERNAL_SECRET } }
  );
  assert.equal(indoor.status, 200);
  assert.equal(indoor.body.data.tables.length, 1);
  const indoorTable = indoor.body.data.tables[0];
  // 12:00 booking (+60 min slot +15 min buffer) blocks 11:00..13:00
  for (const blocked of ["11:00", "11:30", "12:00", "12:30", "13:00"]) {
    assert.equal(indoorTable.availableSlots.includes(blocked), false, `${blocked} should be blocked`);
  }
  for (const free of ["10:00", "10:30", "13:30", "14:00", "21:00"]) {
    assert.equal(indoorTable.availableSlots.includes(free), true, `${free} should be available`);
  }
  assert.equal(indoorTable.availableSlots.length, 18);
});

test("internal availability returns empty results for an unknown branch", async () => {
  mockAvailabilityModels({ branch: null });
  const { status, body } = await request(
    "GET",
    `/api/ai/internal/availability?branchSlug=missing-branch&date=${TEST_DATE}&guests=2`,
    { headers: { "X-Internal-Secret": TEST_INTERNAL_SECRET } }
  );
  assert.equal(status, 200);
  assert.deepEqual(body.data, { tables: [], slots: [] });
});

test("internal availability maps database failures to 503 AVAILABILITY_UNAVAILABLE", async () => {
  mock.method(RestaurantBranch, "findOne", () => {
    throw new Error("mongo connection failed");
  });
  const { status, body } = await request(
    "GET",
    `/api/ai/internal/availability?branchSlug=olive-ember&date=${TEST_DATE}&guests=2`,
    { headers: { "X-Internal-Secret": TEST_INTERNAL_SECRET } }
  );
  assert.equal(status, 503);
  assert.equal(body.code, "AVAILABILITY_UNAVAILABLE");
});

/* ------------------------------------------------------------------ */
/* SSE streaming proxy (POST /api/ai/chat/stream)                      */
/* ------------------------------------------------------------------ */

const SSE_STATUS = 'event: status\ndata: {"stage":"accepted","status":"started","label":"Connecting to the assistant"}\n\n';
const SSE_TOKEN_1 = 'event: token\ndata: {"token":"Hello ","index":0}\n\n';
const SSE_TOKEN_2 = 'event: token\ndata: {"token":"there.","index":1}\n\n';
const SSE_DONE =
  'event: done\ndata: {"conversation_id":"conv_12345678","message":"Hello there.","intent":"general_conversation","recommendations":[]}\n\n';

/** Raw POST helper that keeps the SSE byte stream intact. */
const streamRequest = (body, headers = {}) =>
  fetch(`${baseUrl}/api/ai/chat/stream`, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...headers },
    body: JSON.stringify(body),
  });

test("POST /api/ai/chat/stream requires auth, strict body and never trusts client identity", async () => {
  const anonymous = await streamRequest({ message: "Hi" });
  assert.equal(anonymous.status, 401);
  assert.equal((await anonymous.json()).success, false);
  assert.equal(received.length, 0);

  const spoofed = await streamRequest(
    { message: "Hi", user_id: TEST_OTHER_USER_ID },
    authHeaders()
  );
  assert.equal(spoofed.status, 400);
  assert.equal((await spoofed.json()).code, "VALIDATION_ERROR");

  const blank = await streamRequest({ message: "   " }, authHeaders());
  assert.equal(blank.status, 400);

  const extra = await streamRequest({ message: "ok", extra_field: true }, authHeaders());
  assert.equal(extra.status, 400);

  assert.equal(received.length, 0);
});

test("stream proxies raw SSE frames with server-derived identity and frame-friendly headers", async () => {
  upstreamOverride = () => ({
    sse: [SSE_STATUS, SSE_TOKEN_1, SSE_TOKEN_2, SSE_DONE],
  });

  const response = await streamRequest(
    {
      message: "Hello",
      conversationId: TEST_CONVERSATION_ID,
      clientContext: { city: "Jaipur", area: "C-Scheme" },
    },
    { ...authHeaders(), "X-Correlation-Id": "corr-stream-12345", "X-User-Id": TEST_OTHER_USER_ID }
  );
  const text = await response.text();

  assert.equal(response.status, 200);
  assert.match(response.headers.get("content-type"), /^text\/event-stream/);
  assert.equal(response.headers.get("cache-control"), "no-cache, no-transform");
  assert.equal(response.headers.get("x-accel-buffering"), "no");
  assert.equal(response.headers.get("x-correlation-id"), "corr-stream-12345");
  assert.equal(text, SSE_STATUS + SSE_TOKEN_1 + SSE_TOKEN_2 + SSE_DONE);

  assert.equal(received.length, 1);
  const upstream = received[0];
  assert.equal(upstream.method, "POST");
  assert.equal(upstream.url, "/ai/chat/stream");
  assert.equal(upstream.headers["x-internal-secret"], TEST_INTERNAL_SECRET);
  assert.equal(upstream.headers["x-user-id"], TEST_USER_ID);
  assert.equal(upstream.headers["x-correlation-id"], "corr-stream-12345");
  assert.equal(upstream.headers.accept, "text/event-stream");
  assert.deepEqual(upstream.body, {
    message: "Hello",
    conversation_id: TEST_CONVERSATION_ID,
    client_context: { city: "Jaipur", area: "C-Scheme" },
  });
  assert.equal("user_id" in upstream.body, false);
  assert.equal(text.includes(TEST_INTERNAL_SECRET), false);
});

test("stream streams frames incrementally as upstream emits them", async () => {
  upstreamOverride = () => ({
    sse: [SSE_STATUS, { raw: SSE_TOKEN_1, delayMs: 40 }, SSE_TOKEN_2, SSE_DONE],
  });
  const response = await streamRequest({ message: "Hello" }, authHeaders());
  assert.equal(response.status, 200);
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  const reads = [];
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    reads.push({ at: Date.now(), text: decoder.decode(value, { stream: true }) });
  }
  const combined = reads.map((r) => r.text).join("");
  assert.equal(combined, SSE_STATUS + SSE_TOKEN_1 + SSE_TOKEN_2 + SSE_DONE);
  // Frames are forwarded as they arrive, not buffered until upstream ends.
  assert.ok(reads[0].text.includes(SSE_STATUS));
  assert.ok(reads.length >= 2, "expected more than one downstream read");
});

test("stream maps upstream errors before the stream opens to the same JSON envelope as /chat", async () => {
  const cases = [
    { status: 429, body: { code: "rate_limited", message: "Too many AI requests. Please wait." }, expectedStatus: 429, expectedCode: "AI_RATE_LIMITED" },
    { status: 404, body: { code: "conversation_not_found", message: "Conversation not found" }, expectedStatus: 404, expectedCode: "CONVERSATION_NOT_FOUND" },
    { status: 503, body: { code: "ai_unavailable", message: "upstream details must not leak" }, expectedStatus: 503, expectedCode: "ai_unavailable" },
    { status: 401, body: { code: "unauthorized", message: "bad secret" }, expectedStatus: 503, expectedCode: "AI_UNAVAILABLE" },
    { status: 422, body: { detail: [{ msg: "bad" }] }, expectedStatus: 400, expectedCode: "VALIDATION_ERROR" },
  ];
  for (const item of cases) {
    upstreamOverride = () => ({ status: item.status, body: item.body });
    const response = await streamRequest({ message: "Hello" }, authHeaders());
    const json = await response.json();
    assert.equal(response.status, item.expectedStatus, `upstream ${item.status}`);
    assert.match(response.headers.get("content-type"), /application\/json/);
    assert.equal(json.success, false);
    assert.equal(json.code, item.expectedCode, `upstream ${item.status}`);
    assert.equal(json.message.includes("upstream details"), false);
  }
});

test("stream treats an upstream 2xx that is not text/event-stream as unavailable", async () => {
  upstreamOverride = () => ({ status: 200, body: { message: "not a stream" } });
  const response = await streamRequest({ message: "Hello" }, authHeaders());
  const json = await response.json();
  assert.equal(response.status, 503);
  assert.equal(json.code, "AI_UNAVAILABLE");
});

test("stream maps a slow upstream that never starts to 504 AI_TIMEOUT JSON", async () => {
  upstreamOverride = () => ({ delayMs: 1600, sse: [SSE_STATUS] });
  const response = await streamRequest({ message: "Hello" }, authHeaders());
  const json = await response.json();
  assert.equal(response.status, 504);
  assert.equal(json.success, false);
  assert.equal(json.code, "AI_TIMEOUT");
});

test("stream forwards a FastAPI mid-stream error event verbatim and does not append another one", async () => {
  const errorFrame =
    'event: error\ndata: {"success":false,"code":"ai_unavailable","message":"The AI assistant took too long to respond. Please try again."}\n\n';
  upstreamOverride = () => ({ sse: [SSE_STATUS, errorFrame] });
  const response = await streamRequest({ message: "Hello" }, authHeaders());
  const text = await response.text();
  assert.equal(response.status, 200);
  assert.equal(text, SSE_STATUS + errorFrame);
  assert.equal((text.match(/event: error/g) || []).length, 1);
  assert.equal(text.includes("event: done"), false);
});

test("stream turns an upstream socket drop after chunks into a final SSE error frame", async () => {
  upstreamOverride = () => ({
    sse: [SSE_STATUS, { raw: SSE_TOKEN_1, delayMs: 40 }],
    destroyAfterChunks: true,
  });
  const response = await streamRequest({ message: "Hello" }, authHeaders());
  const text = await response.text();
  assert.equal(response.status, 200);
  assert.ok(text.startsWith(SSE_STATUS + SSE_TOKEN_1));
  const errorFrames = text.split("\n\n").filter((frame) => frame.startsWith("event: error"));
  assert.equal(errorFrames.length, 1);
  const payload = JSON.parse(errorFrames[0].split("data: ")[1]);
  assert.equal(payload.success, false);
  assert.equal(payload.code, "AI_UNAVAILABLE");
  assert.equal(payload.correlationId, response.headers.get("x-correlation-id"));
  assert.match(payload.correlationId, /^[A-Za-z0-9_-]{8,64}$/);
  assert.equal(text.includes("event: done"), false);
  assert.equal(text.includes(TEST_INTERNAL_SECRET), false);
});

test("stream emits an AI_TIMEOUT error frame when the upstream stalls after the stream opened", async () => {
  upstreamOverride = () => ({
    sse: [SSE_STATUS, SSE_TOKEN_1],
    hangAfterChunks: true,
  });
  const started = Date.now();
  const response = await streamRequest({ message: "Hello" }, authHeaders());
  const text = await response.text();
  assert.equal(response.status, 200);
  assert.ok(Date.now() - started >= 1000);
  const errorFrames = text.split("\n\n").filter((frame) => frame.startsWith("event: error"));
  assert.equal(errorFrames.length, 1);
  const payload = JSON.parse(errorFrames[0].split("data: ")[1]);
  assert.equal(payload.code, "AI_TIMEOUT");
});

test("stream aborts the upstream request when the browser disconnects", async () => {
  upstreamOverride = () => ({
    sse: [SSE_STATUS, SSE_TOKEN_1],
    hangAfterChunks: true,
  });
  const controller = new AbortController();
  const response = await fetch(`${baseUrl}/api/ai/chat/stream`, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify({ message: "Hello" }),
    signal: controller.signal,
  });
  const reader = response.body.getReader();
  const first = await reader.read();
  assert.ok(first.value && first.value.byteLength > 0);
  assert.equal(upstreamStreams.opened, 1);
  const handle = upstreamStreams.last;
  assert.equal(handle.closedEarly, false);

  controller.abort();
  await reader.cancel().catch(() => {});
  const deadline = Date.now() + 3000;
  while (Date.now() < deadline && !handle.closedEarly) {
    await new Promise((resolve) => setTimeout(resolve, 25));
  }
  assert.equal(handle.closedEarly, true, "upstream connection should be closed on client abort");
});

/* ------------------------------------------------------------------ */
/* Conversation history + message actions                              */
/* ------------------------------------------------------------------ */

const TEST_MESSAGE_ID = "a1b2c3d4e5f60718293a4b5c6d7e8f90";
const listBody = {
  conversations: [
    {
      conversation_id: TEST_CONVERSATION_ID,
      title: "Italian dinner in Jaipur",
      preview: "Here are some great picks for you.",
      message_count: 2,
      created_at: "2026-12-24T10:00:00+00:00",
      updated_at: "2026-12-24T10:00:05+00:00",
      expires_at: "2027-01-23T10:00:05+00:00",
    },
  ],
  total: 1,
  query: "italian",
};
const summaryBody = {
  conversation_id: TEST_CONVERSATION_ID,
  title: "Renamed chat",
  preview: "Here are some great picks for you.",
  message_count: 2,
  created_at: "2026-12-24T10:00:00+00:00",
  updated_at: "2026-12-24T10:00:05+00:00",
  expires_at: "2027-01-23T10:00:05+00:00",
};
const actionResponseBody = {
  conversation_id: TEST_CONVERSATION_ID,
  response_type: "restaurant",
  message: "A fresh reply.",
  intent: "cuisine_search",
  preferences: {},
  recommendations: [],
  menu_items: [],
  tables: [],
  timings: null,
  availability: null,
  follow_up_question: null,
  follow_up_suggestions: [],
  sources: [],
  metadata: {
    rag_used: false,
    rag_attempted: false,
    rag_empty: false,
    ml_used: false,
    ranking_mode: "structured_fallback",
    fallback_reason: null,
    degraded: false,
    latency_ms: {},
    token_usage: {},
    errors: [],
  },
  user_message_id: TEST_MESSAGE_ID,
  assistant_message_id: "b1b2c3d4e5f60718293a4b5c6d7e8f90",
};
const feedbackResponseBody = {
  conversation_id: TEST_CONVERSATION_ID,
  message_id: TEST_MESSAGE_ID,
  rating: "down",
  reason: "Wrong area",
  updated_at: "2026-12-24T10:00:05+00:00",
};

test("GET /api/ai/conversations lists/searches with server-derived identity", async () => {
  upstreamOverride = (info) => {
    if (info.method === "GET" && info.url.startsWith("/ai/conversations")) {
      return { status: 200, body: listBody };
    }
    return defaultUpstream(info);
  };
  const { status, body, headers } = await request(
    "GET",
    "/api/ai/conversations?q=italian&limit=5",
    {
      headers: {
        ...authHeaders(),
        "X-Correlation-Id": "corr-list-12345",
        "X-User-Id": TEST_OTHER_USER_ID,
      },
    }
  );
  assert.equal(status, 200);
  assert.equal(body.success, true);
  assert.equal(body.data.total, 1);
  assert.equal(body.data.conversations[0].conversation_id, TEST_CONVERSATION_ID);
  assert.equal(body.meta.correlationId, "corr-list-12345");
  assert.equal(headers.get("x-correlation-id"), "corr-list-12345");

  assert.equal(received.length, 1);
  const upstream = received[0];
  assert.equal(upstream.method, "GET");
  assert.equal(upstream.url, "/ai/conversations?q=italian&limit=5");
  assert.equal(upstream.headers["x-user-id"], TEST_USER_ID);
  assert.equal(upstream.headers["x-internal-secret"], TEST_INTERNAL_SECRET);
  assert.equal(upstream.headers["x-correlation-id"], "corr-list-12345");

  // Blank/omitted filters are not forwarded; the schema default limit is.
  const unfiltered = await request("GET", "/api/ai/conversations", {
    headers: authHeaders(),
  });
  assert.equal(unfiltered.status, 200);
  assert.equal(received[1].url, "/ai/conversations?limit=20");

  // Invalid query parameters are rejected before reaching upstream.
  for (const query of ["q=" + "x".repeat(81), "limit=0", "limit=51", "limit=abc", "extra=1"]) {
    const bad = await request("GET", `/api/ai/conversations?${query}`, {
      headers: authHeaders(),
    });
    assert.equal(bad.status, 400, query);
    assert.equal(bad.body.code, "VALIDATION_ERROR", query);
  }
  assert.equal(received.length, 2);
});

test("PATCH /api/ai/conversations/:id proxies rename with a strict title body", async () => {
  upstreamOverride = (info) => {
    if (info.method === "PATCH" && info.url === `/ai/conversations/${TEST_CONVERSATION_ID}`) {
      return { status: 200, body: summaryBody };
    }
    return defaultUpstream(info);
  };
  const { status, body } = await request(
    "PATCH",
    `/api/ai/conversations/${TEST_CONVERSATION_ID}`,
    {
      headers: authHeaders(),
      body: { title: "Renamed chat" },
    }
  );
  assert.equal(status, 200);
  assert.equal(body.success, true);
  assert.equal(body.data.title, "Renamed chat");
  assert.equal(received.length, 1);
  assert.equal(received[0].method, "PATCH");
  assert.equal(received[0].url, `/ai/conversations/${TEST_CONVERSATION_ID}`);
  assert.deepEqual(received[0].body, { title: "Renamed chat" });
  assert.equal(received[0].headers["x-user-id"], TEST_USER_ID);
  assert.equal(received[0].headers["x-internal-secret"], TEST_INTERNAL_SECRET);

  const invalidBodies = [
    {},
    { title: "" },
    { title: "   " },
    { title: "x".repeat(81) },
    { title: "ok", user_id: TEST_OTHER_USER_ID },
    { title: "ok", extra: true },
  ];
  for (const payload of invalidBodies) {
    const bad = await request(
      "PATCH",
      `/api/ai/conversations/${TEST_CONVERSATION_ID}`,
      { headers: authHeaders(), body: payload }
    );
    assert.equal(bad.status, 400, JSON.stringify(payload));
    assert.equal(bad.body.code, "VALIDATION_ERROR");
  }
  const badId = await request("PATCH", "/api/ai/conversations/bad", {
    headers: authHeaders(),
    body: { title: "ok" },
  });
  assert.equal(badId.status, 400);
  assert.equal(received.length, 1, "invalid rename requests must not reach upstream");
});

test("edit message proxies body + ids and validates both", async () => {
  upstreamOverride = (info) => {
    if (info.method === "POST" && info.url.endsWith("/edit")) {
      return { status: 200, body: actionResponseBody };
    }
    return defaultUpstream(info);
  };
  const path = `/api/ai/conversations/${TEST_CONVERSATION_ID}/messages/${TEST_MESSAGE_ID}/edit`;
  const { status, body, headers } = await request("POST", path, {
    headers: { ...authHeaders(), "X-Correlation-Id": "corr-edit-12345" },
    body: { message: "Updated prompt" },
  });
  assert.equal(status, 200, JSON.stringify(body));
  assert.equal(body.success, true);
  assert.equal(body.data.user_message_id, TEST_MESSAGE_ID);
  assert.equal(body.data.assistant_message_id, actionResponseBody.assistant_message_id);
  assert.equal(body.meta.correlationId, "corr-edit-12345");
  assert.equal(headers.get("x-correlation-id"), "corr-edit-12345");

  assert.equal(received.length, 1);
  assert.equal(received[0].method, "POST");
  assert.equal(received[0].url, `/ai/conversations/${TEST_CONVERSATION_ID}/messages/${TEST_MESSAGE_ID}/edit`);
  assert.deepEqual(received[0].body, { message: "Updated prompt" });
  assert.equal(received[0].headers["x-user-id"], TEST_USER_ID);
  assert.equal(received[0].headers["x-internal-secret"], TEST_INTERNAL_SECRET);
  assert.equal(received[0].headers["x-correlation-id"], "corr-edit-12345");

  for (const payload of [
    {},
    { message: "" },
    { message: "   " },
    { message: "x".repeat(2001) },
    { message: "ok", user_id: TEST_OTHER_USER_ID },
    { message: "ok", extra_field: true },
  ]) {
    const bad = await request("POST", path, { headers: authHeaders(), body: payload });
    assert.equal(bad.status, 400, JSON.stringify(payload).slice(0, 60));
    assert.equal(bad.body.code, "VALIDATION_ERROR");
  }
  for (const badPath of [
    `/api/ai/conversations/bad/messages/${TEST_MESSAGE_ID}/edit`,
    `/api/ai/conversations/${TEST_CONVERSATION_ID}/messages/ab/edit`,
    `/api/ai/conversations/${TEST_CONVERSATION_ID}/messages/bad%20id/edit`,
  ]) {
    const bad = await request("POST", badPath, {
      headers: authHeaders(),
      body: { message: "ok" },
    });
    assert.equal(bad.status, 400, badPath);
    assert.equal(bad.body.code, "VALIDATION_ERROR");
    assert.equal(bad.body.message, "Invalid conversation or message id");
  }
  assert.equal(received.length, 1, "invalid edit requests must not reach upstream");
});

test("regenerate accepts only an empty JSON object and sends {}", async () => {
  upstreamOverride = (info) => {
    if (info.method === "POST" && info.url.endsWith("/regenerate")) {
      return { status: 200, body: actionResponseBody };
    }
    return defaultUpstream(info);
  };
  const path = `/api/ai/conversations/${TEST_CONVERSATION_ID}/messages/${TEST_MESSAGE_ID}/regenerate`;
  const { status, body } = await request("POST", path, {
    headers: authHeaders(),
    body: {},
  });
  assert.equal(status, 200, JSON.stringify(body));
  assert.equal(body.success, true);
  assert.equal(body.data.assistant_message_id, actionResponseBody.assistant_message_id);
  assert.equal(received.length, 1);
  assert.equal(received[0].method, "POST");
  assert.equal(received[0].url, `/ai/conversations/${TEST_CONVERSATION_ID}/messages/${TEST_MESSAGE_ID}/regenerate`);
  assert.deepEqual(received[0].body, {});
  assert.equal(received[0].headers["x-user-id"], TEST_USER_ID);

  for (const payload of [
    { message: "spoof" },
    { user_id: TEST_OTHER_USER_ID },
    { extra: true },
    [],
  ]) {
    const bad = await request("POST", path, { headers: authHeaders(), body: payload });
    assert.equal(bad.status, 400, JSON.stringify(payload));
    assert.equal(bad.body.code, "VALIDATION_ERROR");
  }
  // A JSON `null` body is rejected by the strict JSON parser (still a 400).
  const nullBody = await request("POST", path, { headers: authHeaders(), body: null });
  assert.equal(nullBody.status, 400);
  assert.equal(nullBody.body.success, false);
  // No body at all is also rejected.
  const missing = await request("POST", path, { headers: authHeaders() });
  assert.equal(missing.status, 400);
  assert.equal(missing.body.code, "VALIDATION_ERROR");

  for (const badPath of [
    `/api/ai/conversations/bad/messages/${TEST_MESSAGE_ID}/regenerate`,
    `/api/ai/conversations/${TEST_CONVERSATION_ID}/messages/ab/regenerate`,
  ]) {
    const bad = await request("POST", badPath, { headers: authHeaders(), body: {} });
    assert.equal(bad.status, 400, badPath);
    assert.equal(bad.body.message, "Invalid conversation or message id");
  }
  assert.equal(received.length, 1, "invalid regenerate requests must not reach upstream");
});

test("feedback proxies rating and only sends a reason for thumbs down", async () => {
  upstreamOverride = (info) => {
    if (info.method === "PUT" && info.url.endsWith("/feedback")) {
      return { status: 200, body: feedbackResponseBody };
    }
    return defaultUpstream(info);
  };
  const path = `/api/ai/conversations/${TEST_CONVERSATION_ID}/messages/${TEST_MESSAGE_ID}/feedback`;
  const down = await request("PUT", path, {
    headers: authHeaders(),
    body: { rating: "down", reason: "  Wrong area  " },
  });
  assert.equal(down.status, 200, JSON.stringify(down.body));
  assert.equal(down.body.data.rating, "down");
  assert.equal(down.body.data.reason, "Wrong area");
  assert.equal(received[0].method, "PUT");
  assert.equal(received[0].url, `/ai/conversations/${TEST_CONVERSATION_ID}/messages/${TEST_MESSAGE_ID}/feedback`);
  assert.deepEqual(received[0].body, { rating: "down", reason: "Wrong area" });
  assert.equal(received[0].headers["x-user-id"], TEST_USER_ID);

  // Up-votes never forward a reason (even if the client sends one).
  const up = await request("PUT", path, {
    headers: authHeaders(),
    body: { rating: "up", reason: "ignored" },
  });
  assert.equal(up.status, 200);
  assert.deepEqual(received[1].body, { rating: "up" });

  const upBlank = await request("PUT", path, {
    headers: authHeaders(),
    body: { rating: "up", reason: "   " },
  });
  assert.equal(upBlank.status, 200);
  assert.deepEqual(received[2].body, { rating: "up" });

  const downBlank = await request("PUT", path, {
    headers: authHeaders(),
    body: { rating: "down", reason: "   " },
  });
  assert.equal(downBlank.status, 200);
  assert.deepEqual(received[3].body, { rating: "down" });

  for (const payload of [
    {},
    { rating: "meh" },
    { rating: "up", extra: true },
    { rating: "down", reason: "x".repeat(301) },
    { rating: "down", user_id: TEST_OTHER_USER_ID },
  ]) {
    const bad = await request("PUT", path, { headers: authHeaders(), body: payload });
    assert.equal(bad.status, 400, JSON.stringify(payload).slice(0, 60));
    assert.equal(bad.body.code, "VALIDATION_ERROR");
  }
  for (const badPath of [
    `/api/ai/conversations/bad/messages/${TEST_MESSAGE_ID}/feedback`,
    `/api/ai/conversations/${TEST_CONVERSATION_ID}/messages/ab/feedback`,
  ]) {
    const bad = await request("PUT", badPath, {
      headers: authHeaders(),
      body: { rating: "up" },
    });
    assert.equal(bad.status, 400, badPath);
    assert.equal(bad.body.message, "Invalid conversation or message id");
  }
  assert.equal(received.length, 4, "invalid feedback requests must not reach upstream");
});

test("message action upstream 404s distinguish MESSAGE_NOT_FOUND from CONVERSATION_NOT_FOUND", async () => {
  const editPath = `/api/ai/conversations/${TEST_CONVERSATION_ID}/messages/${TEST_MESSAGE_ID}/edit`;
  const regenPath = `/api/ai/conversations/${TEST_CONVERSATION_ID}/messages/${TEST_MESSAGE_ID}/regenerate`;
  const feedbackPath = `/api/ai/conversations/${TEST_CONVERSATION_ID}/messages/${TEST_MESSAGE_ID}/feedback`;

  upstreamOverride = () => ({
    status: 404,
    body: { code: "message_not_found", message: "Message not found." },
  });
  for (const [method, path, body] of [
    ["POST", editPath, { message: "Edited" }],
    ["POST", regenPath, {}],
    ["PUT", feedbackPath, { rating: "down" }],
  ]) {
    const result = await request(method, path, { headers: authHeaders(), body });
    assert.equal(result.status, 404, `${method} ${path}`);
    assert.equal(result.body.code, "MESSAGE_NOT_FOUND");
    assert.equal(result.body.message, "Message not found.");
  }

  upstreamOverride = () => ({
    status: 404,
    body: { code: "conversation_not_found", message: "Conversation not found." },
  });
  for (const [method, path, body] of [
    ["POST", editPath, { message: "Edited" }],
    ["POST", regenPath, {}],
    ["PUT", feedbackPath, { rating: "down" }],
    ["PATCH", `/api/ai/conversations/${TEST_CONVERSATION_ID}`, { title: "Renamed" }],
  ]) {
    const result = await request(method, path, { headers: authHeaders(), body });
    assert.equal(result.status, 404, `${method} ${path}`);
    assert.equal(result.body.code, "CONVERSATION_NOT_FOUND");
  }

  const listNotFound = await request("GET", "/api/ai/conversations", {
    headers: authHeaders(),
  });
  assert.equal(listNotFound.status, 404);
  assert.equal(listNotFound.body.code, "CONVERSATION_NOT_FOUND");
});

test("new conversation/action routes require auth before reaching upstream", async () => {
  const calls = [
    ["GET", "/api/ai/conversations", undefined],
    ["PATCH", `/api/ai/conversations/${TEST_CONVERSATION_ID}`, { title: "Renamed" }],
    ["POST", `/api/ai/conversations/${TEST_CONVERSATION_ID}/messages/${TEST_MESSAGE_ID}/edit`, { message: "Edited" }],
    ["POST", `/api/ai/conversations/${TEST_CONVERSATION_ID}/messages/${TEST_MESSAGE_ID}/regenerate`, {}],
    ["PUT", `/api/ai/conversations/${TEST_CONVERSATION_ID}/messages/${TEST_MESSAGE_ID}/feedback`, { rating: "up" }],
  ];
  for (const [method, path, body] of calls) {
    const result = await request(method, path, { body });
    assert.equal(result.status, 401, `${method} ${path}`);
    assert.equal(result.body.success, false);
  }
  assert.equal(received.length, 0);
});

test("edit message route applies the per-user rate limit", async () => {
  const rateUser = authHeaders({ id: "64b7f0c2a1b2c3d4e5f60722" });
  upstreamOverride = () => ({ status: 200, body: actionResponseBody });
  const path = `/api/ai/conversations/${TEST_CONVERSATION_ID}/messages/${TEST_MESSAGE_ID}/edit`;
  for (let i = 0; i < 20; i += 1) {
    const ok = await request("POST", path, {
      headers: rateUser,
      body: { message: `Edit ${i}` },
    });
    assert.equal(ok.status, 200, `request ${i + 1}`);
  }
  const limited = await request("POST", path, {
    headers: rateUser,
    body: { message: "One too many" },
  });
  assert.equal(limited.status, 429);
  assert.equal(limited.body.success, false);
  assert.equal(limited.body.message, "Too many requests. Please try again later.");
  assert.ok(Number(limited.headers.get("retry-after")) >= 1);
  assert.equal(received.length, 20, "rate-limited request must not reach upstream");
});
