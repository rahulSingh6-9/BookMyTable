/**
 * Interaction tracking tests.
 *
 * Fully isolated: MongoDB is never contacted. `UserInteraction.create` is
 * mocked with `node:test` mock.method, and Redis is disabled (process.env.REDIS_URL
 * cleared before importing env.js) so the rate limiter uses its bounded local fallback.
 */
import test, { before, after, beforeEach, mock } from "node:test";
import assert from "node:assert/strict";
import express from "express";
import jwt from "jsonwebtoken";

// Must be set BEFORE importing any module that loads src/config/env.js
process.env.REDIS_URL = "";
process.env.KV_URL = "";

const { env } = await import("../src/config/env.js");
const { default: UserInteraction } = await import("../src/models/userInteraction.model.js");
const { default: interactionRouter } = await import("../src/modules/interaction/interaction.routes.js");
const {
  buildClientInteractionPayload,
  trackFavoriteAdded,
  trackFavoriteRemoved,
  trackBookingComplete,
  trackBookingCancel,
  recordInteractionSafe,
} = await import("../src/modules/interaction/interaction.service.js");

const TEST_USER_ID = "64b7f0c2a1b2c3d4e5f60718";
const TEST_OTHER_USER_ID = "64b7f0c2a1b2c3d4e5f60719";
const TEST_RESTAURANT_ID = "64b7f0c2a1b2c3d4e5f60720";
const TEST_MENU_ITEM_ID = "64b7f0c2a1b2c3d4e5f60721";
const TEST_FAVORITE_ID = "64b7f0c2a1b2c3d4e5f60722";
const TEST_BOOKING_ID = "64b7f0c2a1b2c3d4e5f60723";
const ANON_ID = "anon_session_12345";

let server;
let baseUrl;
let createdDocs = [];
let createMock;

const signToken = (payload = {}) =>
  jwt.sign({ id: TEST_USER_ID, roles: ["customer"], permissions: [], scope: "web", ...payload }, env.JWT_SECRET, {
    expiresIn: "1h",
  });

const postInteraction = async (body, headers = {}) => {
  const res = await fetch(`${baseUrl}/api/interactions`, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...headers },
    body: JSON.stringify(body),
  });
  const json = await res.json().catch(() => null);
  return { status: res.status, body: json };
};

before(async () => {
  const app = express();
  app.use(express.json());
  app.use("/api/interactions", interactionRouter);
  app.use((err, req, res, next) => {
    res.status(500).json({ success: false, message: err.message });
  });

  await new Promise((resolve) => {
    server = app.listen(0, "127.0.0.1", resolve);
  });
  baseUrl = `http://127.0.0.1:${server.address().port}`;
});

after(async () => {
  if (createMock) createMock.mock.restore();
  if (server) {
    await new Promise((resolve) => server.close(resolve));
  }
});

beforeEach(() => {
  createdDocs = [];
  if (createMock) createMock.mock.restore();
  createMock = mock.method(UserInteraction, "create", async (doc) => {
    createdDocs.push(doc);
    return { _id: "64b7f0c2a1b2c3d4e5f60799", ...doc };
  });
});

/* ------------------------------------------------------------------ */
/* Schema / model metadata                                            */
/* ------------------------------------------------------------------ */

test("model is bound to the user_interactions collection with required indexes", () => {
  assert.equal(UserInteraction.collection.collectionName, "user_interactions");

  const indexes = UserInteraction.schema.indexes();
  const byKey = (predicate) => indexes.find(([fields, opts]) => predicate(fields, opts || {}));

  const dedupe = byKey((fields, opts) => fields.dedupe_key === 1 && opts.unique === true);
  assert.ok(dedupe, "unique index on dedupe_key must exist");
  assert.deepEqual(dedupe[1].partialFilterExpression, { dedupe_key: { $type: "string" } });

  assert.ok(byKey((f) => f.user_id === 1 && f.timestamp === -1), "user_id + timestamp index");
  assert.ok(byKey((f) => f.anonymous_id === 1 && f.timestamp === -1), "anonymous_id + timestamp index");
  assert.ok(
    byKey((f) => f.restaurant_id === 1 && f.action === 1 && f.timestamp === -1),
    "restaurant_id + action + timestamp index"
  );
  assert.ok(byKey((f) => f.action === 1 && f.timestamp === -1), "action + timestamp index");
  assert.ok(byKey((f) => f.timestamp === -1), "timestamp index");

  const paths = Object.keys(UserInteraction.schema.paths);
  for (const field of ["action", "user_id", "anonymous_id", "restaurant_id", "source", "metadata", "dedupe_key", "timestamp"]) {
    assert.ok(paths.includes(field), `schema field ${field} should exist`);
  }
});

/* ------------------------------------------------------------------ */
/* HTTP tracking endpoint                                             */
/* ------------------------------------------------------------------ */

test("authenticated event derives user_id from JWT and strips spoofed fields", async () => {
  const { status, body } = await postInteraction(
    {
      action: "restaurant_view",
      restaurant_id: TEST_RESTAURANT_ID,
      user_id: TEST_OTHER_USER_ID, // spoof attempt
      source: "server", // spoof attempt
      timestamp: "1999-01-01T00:00:00.000Z", // spoof attempt
      metadata: { city: "Indore", source_page: "restaurant_detail", position: 2 },
    },
    { Authorization: `Bearer ${signToken()}` }
  );

  assert.equal(status, 201);
  assert.equal(body.success, true);
  assert.equal(body.data.recorded, true);
  assert.equal(createdDocs.length, 1);

  const doc = createdDocs[0];
  assert.equal(doc.action, "restaurant_view");
  assert.equal(doc.user_id, TEST_USER_ID);
  assert.equal(doc.source, "web");
  assert.equal(doc.anonymous_id, null);
  assert.equal(doc.restaurant_id, TEST_RESTAURANT_ID);
  assert.ok(doc.timestamp instanceof Date);
  assert.ok(Math.abs(Date.now() - doc.timestamp.getTime()) < 5000, "timestamp must be server UTC now");
  assert.deepEqual(doc.metadata, { city: "Indore", source_page: "restaurant_detail", position: 2 });
  assert.equal(doc.dedupe_key, undefined);
});

test("anonymous event accepts a validated anonymous_id from body", async () => {
  const { status } = await postInteraction({
    action: "restaurant_card_click",
    restaurant_id: TEST_RESTAURANT_ID,
    anonymous_id: ANON_ID,
    metadata: { source_page: "discover", position: 0 },
  });

  assert.equal(status, 201);
  const doc = createdDocs[0];
  assert.equal(doc.user_id, null);
  assert.equal(doc.anonymous_id, ANON_ID);
  assert.equal(doc.source, "web");
});

test("anonymous event accepts x-anonymous-id header and ignores smuggled x-user-id", async () => {
  const { status } = await postInteraction(
    { action: "restaurant_details_open", restaurant_id: TEST_RESTAURANT_ID },
    { "x-anonymous-id": ANON_ID, "x-user-id": TEST_USER_ID }
  );

  assert.equal(status, 201);
  const doc = createdDocs[0];
  assert.equal(doc.user_id, null, "unverified x-user-id must never become user_id");
  assert.equal(doc.anonymous_id, ANON_ID);
});

test("invalid/expired bearer token falls back to validated anonymous identity", async () => {
  const { status } = await postInteraction(
    { action: "restaurant_search", anonymous_id: ANON_ID, search_query: "  paneer tikka  " },
    { Authorization: "Bearer not-a-real-token" }
  );
  assert.equal(status, 201);
  const doc = createdDocs[0];
  assert.equal(doc.user_id, null);
  assert.equal(doc.anonymous_id, ANON_ID);
  assert.equal(doc.search_query, "paneer tikka");
});

test("anonymous event without anonymous_id is rejected with 400", async () => {
  const { status, body } = await postInteraction({
    action: "restaurant_search",
    search_query: "pizza",
    user_id: TEST_USER_ID,
  });
  assert.equal(status, 400);
  assert.equal(body.code, "ANONYMOUS_ID_REQUIRED");
  assert.equal(createdDocs.length, 0);
});

test("anonymous_id must match the safe pattern", async () => {
  for (const bad of ["short", "has spaces in it", "bad<script>id", "a".repeat(65), "bad/id/12345"]) {
    const { status } = await postInteraction({
      action: "restaurant_search",
      search_query: "pizza",
      anonymous_id: bad,
    });
    assert.equal(status, 400, `anonymous_id "${bad}" should be rejected`);
  }
  assert.equal(createdDocs.length, 0);
});

test("server-only actions are rejected from the browser endpoint", async () => {
  for (const action of ["favorite_add", "favorite_remove", "booking_complete", "booking_cancel"]) {
    const { status, body } = await postInteraction(
      {
        action,
        restaurant_id: TEST_RESTAURANT_ID,
        anonymous_id: ANON_ID,
        metadata: { booking_id: TEST_BOOKING_ID },
      },
      { Authorization: `Bearer ${signToken()}` }
    );
    assert.equal(status, 400, `${action} must be rejected`);
    assert.equal(body.success, false);
    assert.match(body.errors?.[0]?.message || "", /server-only/i);
  }
  assert.equal(createdDocs.length, 0);
});

test("unknown actions, missing restaurant_id and malformed ids are rejected", async () => {
  const cases = [
    { action: "admin_override", anonymous_id: ANON_ID },
    { action: "restaurant_view", anonymous_id: ANON_ID }, // missing restaurant_id
    { action: "restaurant_view", restaurant_id: "../secret", anonymous_id: ANON_ID },
    { action: "restaurant_view", restaurant_id: "has space", anonymous_id: ANON_ID },
    { action: "menu_item_view", restaurant_id: TEST_RESTAURANT_ID, anonymous_id: ANON_ID }, // missing menu_item_id
    { action: "menu_item_view", restaurant_id: TEST_RESTAURANT_ID, menu_item_id: "not-an-objectid", anonymous_id: ANON_ID },
    { action: "restaurant_search", anonymous_id: ANON_ID, search_query: "x".repeat(200) },
  ];

  for (const payload of cases) {
    const { status } = await postInteraction(payload);
    assert.equal(status, 400, `payload ${JSON.stringify(payload)} should be rejected`);
  }
  assert.equal(createdDocs.length, 0);
});

test("menu_item_view accepts ObjectId menu_item_id and valid metadata", async () => {
  const { status } = await postInteraction({
    action: "menu_item_view",
    restaurant_id: "spice-garden-indore",
    menu_item_id: TEST_MENU_ITEM_ID,
    anonymous_id: ANON_ID,
    metadata: { item_name: "Paneer Tikka", category: "Starters", price_band: 2, is_veg: true },
  });
  assert.equal(status, 201);
  const doc = createdDocs[0];
  assert.equal(doc.restaurant_id, "spice-garden-indore");
  assert.equal(doc.menu_item_id, TEST_MENU_ITEM_ID);
  assert.equal(doc.metadata.item_name, "Paneer Tikka");
  assert.equal(doc.metadata.is_veg, true);
});

test("metadata rejects credential/PII-style keys, nested values and oversized objects", async () => {
  const forbiddenKeys = [
    "password",
    "user_pass",
    "auth_token",
    "client_secret",
    "user_email",
    "phone_number",
    "card_number",
    "payment_id",
    "authorization_header",
    "otp_code",
    "cvv",
    "$where",
    "dotted.key",
  ];

  for (const key of forbiddenKeys) {
    const { status } = await postInteraction({
      action: "restaurant_search",
      anonymous_id: ANON_ID,
      search_query: "pasta",
      metadata: { [key]: "sensitive" },
    });
    assert.equal(status, 400, `metadata key "${key}" must be rejected`);
  }

  const nested = await postInteraction({
    action: "restaurant_search",
    anonymous_id: ANON_ID,
    search_query: "pasta",
    metadata: { filter: { city: "Indore" } },
  });
  assert.equal(nested.status, 400);

  const arrayValue = await postInteraction({
    action: "restaurant_search",
    anonymous_id: ANON_ID,
    search_query: "pasta",
    metadata: { filters: ["Indore"] },
  });
  assert.equal(arrayValue.status, 400);

  const tooMany = {};
  for (let i = 0; i < 30; i += 1) tooMany[`filter_${i}`] = "x";
  const many = await postInteraction({
    action: "restaurant_search",
    anonymous_id: ANON_ID,
    search_query: "pasta",
    metadata: tooMany,
  });
  assert.equal(many.status, 400);

  const tooLong = await postInteraction({
    action: "restaurant_search",
    anonymous_id: ANON_ID,
    search_query: "pasta",
    metadata: { note: "x".repeat(301) },
  });
  assert.equal(tooLong.status, 400);

  assert.equal(createdDocs.length, 0);
});

test("client_event_id produces a scoped dedupe_key and duplicate key errors resolve as 200", async () => {
  const first = await postInteraction(
    {
      action: "restaurant_card_click",
      restaurant_id: TEST_RESTAURANT_ID,
      client_event_id: "evt_12345678",
    },
    { Authorization: `Bearer ${signToken()}` }
  );
  assert.equal(first.status, 201);
  assert.equal(createdDocs[0].dedupe_key, `client:u:${TEST_USER_ID}:evt_12345678`);

  // Simulate MongoDB unique index rejection on retry
  createMock.mock.restore();
  createMock = mock.method(UserInteraction, "create", async () => {
    const err = new Error("E11000 duplicate key error");
    err.code = 11000;
    throw err;
  });

  const retry = await postInteraction(
    {
      action: "restaurant_card_click",
      restaurant_id: TEST_RESTAURANT_ID,
      client_event_id: "evt_12345678",
    },
    { Authorization: `Bearer ${signToken()}` }
  );
  assert.equal(retry.status, 200);
  assert.equal(retry.body.success, true);
  assert.equal(retry.body.data.duplicate, true);
  assert.equal(retry.body.data.recorded, false);
});

test("database failure is isolated: endpoint returns 202 success and never 500", async () => {
  createMock.mock.restore();
  createMock = mock.method(UserInteraction, "create", async () => {
    throw new Error("simulated database outage");
  });

  const { status, body } = await postInteraction({
    action: "restaurant_view",
    restaurant_id: TEST_RESTAURANT_ID,
    anonymous_id: ANON_ID,
  });

  assert.equal(status, 202);
  assert.equal(body.success, true);
  assert.equal(body.data.recorded, false);
});

/* ------------------------------------------------------------------ */
/* Payload builder + server-side hooks                                */
/* ------------------------------------------------------------------ */

test("buildClientInteractionPayload rejects server-only actions and invalid metadata", () => {
  assert.throws(
    () => buildClientInteractionPayload({ body: { action: "booking_complete" }, user: { id: TEST_USER_ID } }),
    /server-only/i
  );
  assert.throws(
    () =>
      buildClientInteractionPayload({
        body: { action: "restaurant_search", metadata: { secret_value: "x" } },
        user: { id: TEST_USER_ID },
      }),
    /not allowed/i
  );
});

test("favorite_add hook persists a trusted server event with dedupe key", async () => {
  const result = await trackFavoriteAdded({
    userId: TEST_USER_ID,
    restaurantId: TEST_RESTAURANT_ID,
    favoriteId: TEST_FAVORITE_ID,
  });
  assert.equal(result.recorded, true);
  const doc = createdDocs[0];
  assert.equal(doc.action, "favorite_add");
  assert.equal(doc.source, "server");
  assert.equal(doc.user_id, TEST_USER_ID);
  assert.equal(doc.restaurant_id, TEST_RESTAURANT_ID);
  assert.equal(doc.dedupe_key, `favorite_add:${TEST_FAVORITE_ID}`);
  assert.deepEqual(doc.metadata, { favorite_id: TEST_FAVORITE_ID });
  assert.equal(doc.anonymous_id, null);
});

test("favorite_remove hook persists a trusted server event with dedupe key", async () => {
  await trackFavoriteRemoved({
    userId: TEST_USER_ID,
    restaurantId: TEST_RESTAURANT_ID,
    favoriteId: TEST_FAVORITE_ID,
  });
  const doc = createdDocs[0];
  assert.equal(doc.action, "favorite_remove");
  assert.equal(doc.source, "server");
  assert.equal(doc.dedupe_key, `favorite_remove:${TEST_FAVORITE_ID}`);
  assert.equal(doc.metadata.favorite_id, TEST_FAVORITE_ID);
});

test("booking_complete hook handles populated user refs and stores safe metadata", async () => {
  await trackBookingComplete({
    booking: {
      _id: TEST_BOOKING_ID,
      userId: { _id: TEST_USER_ID, name: "Test User", email: "hidden@example.com" },
      restaurantId: TEST_RESTAURANT_ID,
      grandTotal: 1250,
      currency: "INR",
      paymentMethod: "razorpay",
      tables: [{ tableId: "t1" }, { tableId: "t2" }],
    },
  });
  const doc = createdDocs[0];
  assert.equal(doc.action, "booking_complete");
  assert.equal(doc.source, "server");
  assert.equal(doc.user_id, TEST_USER_ID);
  assert.equal(doc.restaurant_id, TEST_RESTAURANT_ID);
  assert.equal(doc.dedupe_key, `booking_complete:${TEST_BOOKING_ID}`);
  assert.deepEqual(doc.metadata, {
    booking_id: TEST_BOOKING_ID,
    grand_total: 1250,
    currency: "INR",
    method: "razorpay",
    table_count: 2,
  });
  assert.ok(!JSON.stringify(doc).includes("hidden@example.com"), "no reviewer/user PII in metadata");
});

test("booking_cancel hook records customer and staff cancellations with shared dedupe key", async () => {
  const booking = { _id: TEST_BOOKING_ID, userId: TEST_USER_ID, restaurantId: TEST_RESTAURANT_ID };

  await trackBookingCancel({ booking, cancelledBy: "customer" });
  await trackBookingCancel({ booking, cancelledBy: "staff" });

  assert.equal(createdDocs.length, 2);
  for (const doc of createdDocs) {
    assert.equal(doc.action, "booking_cancel");
    assert.equal(doc.source, "server");
    assert.equal(doc.dedupe_key, `booking_cancel:${TEST_BOOKING_ID}`);
    assert.equal(doc.metadata.booking_id, TEST_BOOKING_ID);
  }
  assert.equal(createdDocs[0].metadata.cancelled_by, "customer");
  assert.equal(createdDocs[1].metadata.cancelled_by, "staff");
});

test("server hooks never throw when persistence fails (failure isolation)", async () => {
  createMock.mock.restore();
  createMock = mock.method(UserInteraction, "create", async () => {
    throw new Error("simulated write failure");
  });

  const results = await Promise.all([
    trackFavoriteAdded({ userId: TEST_USER_ID, restaurantId: TEST_RESTAURANT_ID, favoriteId: TEST_FAVORITE_ID }),
    trackFavoriteRemoved({ userId: TEST_USER_ID, restaurantId: TEST_RESTAURANT_ID, favoriteId: TEST_FAVORITE_ID }),
    trackBookingComplete({ booking: { _id: TEST_BOOKING_ID, userId: TEST_USER_ID, restaurantId: TEST_RESTAURANT_ID } }),
    trackBookingCancel({ booking: { _id: TEST_BOOKING_ID, userId: TEST_USER_ID, restaurantId: TEST_RESTAURANT_ID } }),
    recordInteractionSafe({ action: "restaurant_view", user_id: TEST_USER_ID, restaurant_id: TEST_RESTAURANT_ID }),
  ]);

  for (const result of results) {
    assert.equal(result.recorded, false);
    assert.equal(result.failed, true);
  }
});

test("server hooks skip malformed inputs without touching the database", async () => {
  const skipped = await Promise.all([
    trackFavoriteAdded({ userId: "not-an-objectid", restaurantId: TEST_RESTAURANT_ID, favoriteId: TEST_FAVORITE_ID }),
    trackBookingComplete({}),
    trackBookingCancel({ booking: null }),
  ]);
  assert.equal(createdDocs.length, 0);
  for (const result of skipped) {
    assert.equal(result.recorded, false);
    assert.equal(result.skipped, true);
  }
});
