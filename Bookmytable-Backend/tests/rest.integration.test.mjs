import test, { after, before } from "node:test";
import assert from "node:assert/strict";
import crypto from "node:crypto";
import net from "node:net";
import { spawn } from "node:child_process";
import { fileURLToPath } from "node:url";
import jwt from "jsonwebtoken";
import { createFakeRedisServer } from "./helpers/fakeRedisServer.mjs";
import { connectRawSocket } from "./helpers/socketClient.mjs";

const backendDir = fileURLToPath(new URL("..", import.meta.url));
const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

let fakeRedis;
let channel;
let server;
let port;
let env;
let socketModule;
let dbModule;
let apiServerModule;

const request = async (path, options = {}) => {
  const response = await fetch(`http://127.0.0.1:${port}${path}`, options);
  const text = await response.text();
  let body = null;
  try {
    body = text ? JSON.parse(text) : null;
  } catch {
    body = text;
  }
  return { response, body };
};

const signToken = (payload, options = { expiresIn: "1h" }) =>
  jwt.sign(
    {
      permissions: [],
      scope: "web",
      ...payload,
    },
    env.JWT_SECRET,
    options
  );

const signWebhook = (rawBody, secret) =>
  crypto.createHmac("sha256", secret).update(rawBody).digest("hex");

before(async () => {
  fakeRedis = await createFakeRedisServer();
  channel = `bmt:test:rest:${crypto.randomUUID()}`;
  process.env.REDIS_URL = fakeRedis.url;
  process.env.SOCKET_PUBSUB_CHANNEL = channel;
  process.env.JWT_SECRET = "rest-integration-test-secret";

  // Importing the Vercel Function entrypoint must load the shared Express app + Socket.IO
  // without starting a listener by itself.
  apiServerModule = await import("../api/server.js");
  server = apiServerModule.default;

  env = (await import("../src/config/env.js")).env;
  socketModule = await import("../src/config/socket.js");
  dbModule = await import("../src/config/db.js");

  assert.equal(server.listening, false, "Vercel entrypoint must export a non-listening http.Server");
  assert.equal(typeof server.listen, "function");

  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  port = server.address().port;

  await dbModule.connectDB();
});

after(async () => {
  if (socketModule) await socketModule.shutdownSocket();
  if (server?.listening) {
    await new Promise((resolve) => server.close(() => resolve()));
  }
  if (dbModule) await dbModule.disconnectDB();
  if (fakeRedis) await fakeRedis.close();
});

test("health endpoints connect MongoDB on cold start and return stable JSON", async () => {
  for (const path of ["/health", "/api/health"]) {
    const { response, body } = await request(path);
    assert.equal(response.status, 200, `${path} status`);
    assert.equal(body.status, "healthy");
    assert.equal(body.database, "connected");
    assert.equal(body.architecture, "modular-monolith");
    assert.equal(typeof body.timestamp, "string");
  }
});

test("CORS preflight preserves allowed origin, credentials, methods, and headers", async () => {
  const { response } = await request("/api/health", {
    method: "OPTIONS",
    headers: {
      Origin: "http://localhost:5173",
      "Access-Control-Request-Method": "GET",
      "Access-Control-Request-Headers": "content-type,authorization",
    },
  });

  assert.equal(response.status, 204);
  assert.equal(response.headers.get("access-control-allow-origin"), "http://localhost:5173");
  assert.equal(response.headers.get("access-control-allow-credentials"), "true");
  assert.match(response.headers.get("access-control-allow-methods") || "", /GET/);
  const allowedHeaders = (response.headers.get("access-control-allow-headers") || "").toLowerCase();
  assert.match(allowedHeaders, /content-type/);
  assert.match(allowedHeaders, /authorization/);
});

test("unknown API paths keep the existing 404 envelope and query string", async () => {
  const { response, body } = await request("/api/does-not-exist?foo=bar&x=1");
  assert.equal(response.status, 404);
  assert.deepEqual(body, {
    success: false,
    message: "Route GET /api/does-not-exist?foo=bar&x=1 not found",
  });
});

test("rewritten Vercel entrypoint paths restore original path and query", async () => {
  const first = await request("/api/server?foo=bar", {
    headers: { "x-matched-path": "/api/does-not-exist" },
  });
  assert.equal(first.response.status, 404);
  assert.deepEqual(first.body, {
    success: false,
    message: "Route GET /api/does-not-exist?foo=bar not found",
  });

  const second = await request("/server.js?x=1", {
    headers: { "x-invoke-path": "/api/does-not-exist" },
  });
  assert.equal(second.response.status, 404);
  assert.deepEqual(second.body, {
    success: false,
    message: "Route GET /api/does-not-exist?x=1 not found",
  });
});

test("Razorpay webhook preserves raw-body HMAC verification and ignores events without orders", async () => {
  const missing = await request("/api/payments/razorpay/webhook", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: "{}",
  });
  assert.equal(missing.response.status, 400);
  assert.deepEqual(missing.body, { success: false, message: "Missing webhook signature" });

  const invalid = await request("/api/payments/razorpay/webhook", {
    method: "POST",
    headers: { "Content-Type": "application/json", "x-razorpay-signature": "deadbeef" },
    body: "{}",
  });
  assert.equal(invalid.response.status, 400);
  assert.deepEqual(invalid.body, { success: false, message: "Invalid webhook signature" });

  const aliasMissing = await request("/api/payments/webhook", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: "{}",
  });
  assert.equal(aliasMissing.response.status, 400);
  assert.deepEqual(aliasMissing.body, { success: false, message: "Missing webhook signature" });

  const webhookSecret = env.RAZORPAY_WEBHOOK_SECRET || env.RAZORPAY_KEY_SECRET;
  assert.ok(webhookSecret, "Razorpay webhook secret must be configured for this test");

  const rawPayload = JSON.stringify({
    id: `evt_test_rest_${Date.now()}`,
    event: "payment.captured",
    payload: { payment: { entity: { id: "pay_test", status: "captured" } } },
  });
  const validSignature = signWebhook(rawPayload, webhookSecret);

  // Signature computed over compact JSON must not verify when the exact raw bytes differ.
  const reformattedPayload = rawPayload.replace("{", "{ ");
  const tampered = await request("/api/payments/razorpay/webhook", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "x-razorpay-signature": validSignature,
      "x-razorpay-event-id": `evt_test_rest_${Date.now()}`,
    },
    body: reformattedPayload,
  });
  assert.equal(tampered.response.status, 400);
  assert.deepEqual(tampered.body, { success: false, message: "Invalid webhook signature" });

  // Valid signature + unknown/absent order returns 200 without database writes.
  const accepted = await request("/api/payments/razorpay/webhook", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "x-razorpay-signature": validSignature,
      "x-razorpay-event-id": `evt_test_rest_${Date.now()}`,
    },
    body: rawPayload,
  });
  assert.equal(accepted.response.status, 200);
  assert.deepEqual(accepted.body, { status: "ignored", reason: "no_order_id" });
});

test("protected REST routes still enforce JWT auth and Joi validation", async () => {
  const missing = await request("/api/reviews", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: "{}",
  });
  assert.equal(missing.response.status, 401);
  assert.deepEqual(missing.body, { success: false, message: "No token provided" });

  const invalid = await request("/api/reviews", {
    method: "POST",
    headers: { "Content-Type": "application/json", Authorization: "Bearer not-a-jwt" },
    body: "{}",
  });
  assert.equal(invalid.response.status, 401);
  assert.deepEqual(invalid.body, { success: false, message: "Invalid or expired token" });

  const expired = await request("/api/reviews", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${signToken({ _id: "user-rest-test", roles: ["customer"] }, { expiresIn: -10 })}`,
    },
    body: "{}",
  });
  assert.equal(expired.response.status, 401);
  assert.deepEqual(expired.body, { success: false, message: "Invalid or expired token" });

  const valid = await request("/api/reviews", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${signToken({ _id: "user-rest-test", roles: ["customer"] })}`,
    },
    body: "{}",
  });
  assert.equal(valid.response.status, 400);
  assert.equal(valid.body.success, false);
  assert.equal(valid.body.message, "Validation error");
  assert.ok(Array.isArray(valid.body.errors));
  assert.ok(valid.body.errors.length > 0);
  assert.equal(typeof valid.body.errors[0].field, "string");
});

test("direct server.js startup still serves REST + WebSocket locally", { timeout: 30000 }, async (t) => {
  const probe = net.createServer();
  await new Promise((resolve) => probe.listen(0, "127.0.0.1", resolve));
  const localPort = probe.address().port;
  await new Promise((resolve) => probe.close(() => resolve()));

  const childEnv = { ...process.env, PORT: String(localPort) };
  delete childEnv.VERCEL;

  const child = spawn(process.execPath, ["server.js"], {
    cwd: backendDir,
    env: childEnv,
    stdio: ["ignore", "ignore", "pipe"],
  });
  let stderr = "";
  child.stderr.on("data", (chunk) => {
    stderr += chunk.toString();
  });
  t.after(() => {
    if (child.exitCode === null) child.kill();
  });

  let isHealthy = false;
  const startedAt = Date.now();
  while (Date.now() - startedAt < 20000) {
    if (child.exitCode !== null) break;
    try {
      const response = await fetch(`http://127.0.0.1:${localPort}/health`);
      if (response.status === 200) {
        isHealthy = true;
        break;
      }
    } catch {
      // Server still starting.
    }
    await delay(200);
  }
  assert.equal(isHealthy, true, `Local server did not become healthy. ${stderr.slice(0, 500)}`);

  const client = await connectRawSocket(localPort);
  assert.equal(client.upgradeStatus, 101);
  assert.ok(client.sid);
  await client.close();

  child.kill();
  await Promise.race([
    new Promise((resolve) => child.once("exit", resolve)),
    delay(5000).then(() => {
      if (child.exitCode === null) child.kill("SIGKILL");
    }),
  ]);
});
