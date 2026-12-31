/**
 * Rate limiter unit/integration tests.
 *
 * Fully isolated: Redis is disabled before importing config/env.js and every
 * test injects either a deterministic clock or a fake Redis client. No real
 * Redis or network dependency is used.
 */
import test from "node:test";
import assert from "node:assert/strict";
import express from "express";

process.env.REDIS_URL = "";
process.env.KV_URL = "";

const { createRateLimiter } = await import("../src/middleware/rateLimit.middleware.js");

const withServer = async (middleware, run) => {
  const app = express();
  app.get("/limited", middleware, (req, res) => {
    res.status(200).json({ ok: true });
  });
  const server = await new Promise((resolve) => {
    const instance = app.listen(0, "127.0.0.1", () => resolve(instance));
  });
  const baseUrl = `http://127.0.0.1:${server.address().port}`;
  try {
    await run(baseUrl);
  } finally {
    await new Promise((resolve) => server.close(resolve));
    server.closeAllConnections?.();
  }
};

const hit = (baseUrl, userId) =>
  fetch(`${baseUrl}/limited`, { headers: { "x-user-id": userId } });

test("local fallback enforces the limit, sets Retry-After, isolates users, and resets", async () => {
  let now = 1_000_000;
  const limiter = createRateLimiter({
    limit: 2,
    duration: 60,
    readyCheck: () => false,
    now: () => now,
  });

  await withServer(limiter, async (baseUrl) => {
    assert.equal((await hit(baseUrl, "user-a")).status, 200);
    assert.equal((await hit(baseUrl, "user-a")).status, 200);

    const blocked = await hit(baseUrl, "user-a");
    assert.equal(blocked.status, 429);
    assert.equal(blocked.headers.get("retry-after"), "60");
    assert.deepEqual(await blocked.json(), {
      success: false,
      message: "Too many requests. Please try again later.",
      retryAfter: 60,
    });

    // A different user has an independent bucket.
    assert.equal((await hit(baseUrl, "user-b")).status, 200);

    // The remaining window is reported as the remaining seconds.
    now += 25_000;
    const stillBlocked = await hit(baseUrl, "user-a");
    assert.equal(stillBlocked.status, 429);
    assert.equal(stillBlocked.headers.get("retry-after"), "35");
    assert.equal((await stillBlocked.json()).retryAfter, 35);

    // Once the fixed window expires, the same user is allowed again.
    now += 35_000;
    assert.equal((await hit(baseUrl, "user-a")).status, 200);
  });
});

test("local fallback bounds its bucket map by evicting the oldest entry", async () => {
  let now = 0;
  const limiter = createRateLimiter({
    limit: 1,
    duration: 60,
    readyCheck: () => false,
    now: () => now,
    maxLocalBuckets: 2,
  });

  await withServer(limiter, async (baseUrl) => {
    assert.equal((await hit(baseUrl, "user-a")).status, 200);
    assert.equal((await hit(baseUrl, "user-a")).status, 429);
    assert.equal((await hit(baseUrl, "user-b")).status, 200);

    // Inserting user-c reaches the cap and evicts the oldest bucket (user-a).
    assert.equal((await hit(baseUrl, "user-c")).status, 200);
    // Retained buckets still enforce the limit.
    assert.equal((await hit(baseUrl, "user-b")).status, 429);

    // user-a was evicted, so it starts a fresh bucket; that insertion evicts user-b.
    assert.equal((await hit(baseUrl, "user-a")).status, 200);
    assert.equal((await hit(baseUrl, "user-c")).status, 429);
  });
});

test("Redis path enforces the limit, sets expiry on first hit, and uses TTL for Retry-After", async () => {
  const store = new Map();
  const calls = [];
  const fakeRedis = {
    async incr(key) {
      calls.push(["incr", key]);
      const next = (store.get(key) || 0) + 1;
      store.set(key, next);
      return next;
    },
    async expire(key, seconds) {
      calls.push(["expire", key, seconds]);
      return 1;
    },
    async ttl(key) {
      calls.push(["ttl", key]);
      return 17;
    },
  };
  const limiter = createRateLimiter({
    limit: 2,
    duration: 60,
    readyCheck: () => true,
    redisClient: fakeRedis,
    now: () => 0,
  });

  await withServer(limiter, async (baseUrl) => {
    assert.equal((await hit(baseUrl, "user-r")).status, 200);
    assert.equal((await hit(baseUrl, "user-r")).status, 200);

    const blocked = await hit(baseUrl, "user-r");
    assert.equal(blocked.status, 429);
    assert.equal(blocked.headers.get("retry-after"), "17");
    assert.deepEqual(await blocked.json(), {
      success: false,
      message: "Too many requests. Please try again later.",
      retryAfter: 17,
    });
  });

  assert.deepEqual(calls, [
    ["incr", "rate_limit:user-r:/limited"],
    ["expire", "rate_limit:user-r:/limited", 60],
    ["incr", "rate_limit:user-r:/limited"],
    ["incr", "rate_limit:user-r:/limited"],
    ["ttl", "rate_limit:user-r:/limited"],
  ]);
});

test("Redis command errors use the local fallback instead of failing open", async () => {
  let redisCalls = 0;
  const failingRedis = {
    async incr() {
      redisCalls += 1;
      throw new Error("redis unavailable");
    },
    async expire() {
      throw new Error("redis unavailable");
    },
    async ttl() {
      throw new Error("redis unavailable");
    },
  };
  const limiter = createRateLimiter({
    limit: 2,
    duration: 60,
    readyCheck: () => true,
    redisClient: failingRedis,
    now: () => 0,
  });

  await withServer(limiter, async (baseUrl) => {
    assert.equal((await hit(baseUrl, "user-f")).status, 200);
    assert.equal((await hit(baseUrl, "user-f")).status, 200);

    const blocked = await hit(baseUrl, "user-f");
    assert.equal(blocked.status, 429);
    assert.equal(blocked.headers.get("retry-after"), "60");
    assert.equal((await blocked.json()).retryAfter, 60);
  });

  assert.equal(redisCalls, 3);
});
