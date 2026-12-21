import test, { after, before } from "node:test";
import assert from "node:assert/strict";
import crypto from "node:crypto";
import { createFakeRedisServer } from "./helpers/fakeRedisServer.mjs";
import { connectRawSocket, waitFor } from "./helpers/socketClient.mjs";

let fakeRedis;
let http;
let jwt;
let server;
let port;
let channel;
let socketModule;
let dbModule;

const signToken = (payload) =>
  jwt.sign(
    {
      permissions: [],
      scope: "web",
      ...payload,
    },
    process.env.JWT_SECRET,
    { expiresIn: "1h" }
  );

const openClient = async (t, options) => {
  const client = await connectRawSocket(port, options);
  t.after(() => client.close());
  return client;
};

const roomsOf = (client) => socketModule.getIO().sockets.sockets.get(client.sid)?.rooms ?? new Set();

const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

before(async () => {
  fakeRedis = await createFakeRedisServer();
  channel = `bmt:test:${crypto.randomUUID()}`;
  process.env.REDIS_URL = fakeRedis.url;
  process.env.SOCKET_PUBSUB_CHANNEL = channel;
  process.env.JWT_SECRET = "socket-integration-test-secret";

  http = await import("node:http");
  jwt = (await import("jsonwebtoken")).default;
  socketModule = await import("../src/config/socket.js");
  dbModule = await import("../src/config/db.js");

  server = http.createServer((req, res) => {
    res.writeHead(404, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ success: false, message: "Not found" }));
  });

  socketModule.initSocket(server);

  // Emitted before Redis clients become ready: must be queued and flushed on ready.
  socketModule.broadcastCrossInstance("restaurant_readiness", "readiness:test", { ok: true });

  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  port = server.address().port;

  await dbModule.connectDB();

  const ready = await waitFor(() => socketModule.isCrossInstanceReady(), 5000);
  assert.equal(ready, true, "Redis Pub/Sub should become ready");

  const queuedMessage = await fakeRedis.waitForPublished(
    (entry) => entry.channel === channel && JSON.parse(entry.message).event === "readiness:test"
  );
  const parsedQueued = JSON.parse(queuedMessage.message);
  assert.equal(parsedQueued.room, "restaurant_readiness");
  assert.deepEqual(parsedQueued.payload, { ok: true });
});

after(async () => {
  if (socketModule) await socketModule.shutdownSocket();
  if (server?.listening) {
    await new Promise((resolve) => server.close(() => resolve()));
  }
  if (dbModule) await dbModule.disconnectDB();
  if (fakeRedis) await fakeRedis.close();
});

test("Socket.IO completes an HTTP 101 WebSocket handshake for anonymous and authenticated clients", async (t) => {
  const anonymous = await openClient(t);
  assert.equal(anonymous.upgradeStatus, 101);
  assert.ok(anonymous.sid);

  const userToken = signToken({ _id: "user-handshake", roles: ["customer"] });
  const authenticated = await openClient(t, { auth: { token: userToken } });
  assert.equal(authenticated.upgradeStatus, 101);
  assert.ok(authenticated.sid);
});

test("invalid or expired handshake tokens are rejected; anonymous guests remain allowed", async () => {
  await assert.rejects(
    () => connectRawSocket(port, { auth: { token: "not-a-valid-jwt" } }),
    (error) => error.message === "Invalid or expired token" && error.data?.code === "SOCKET_AUTH_INVALID"
  );

  const expiredToken = jwt.sign({ _id: "user-expired", roles: ["customer"] }, process.env.JWT_SECRET, {
    expiresIn: -10,
  });
  await assert.rejects(
    () => connectRawSocket(port, { auth: { token: expiredToken } }),
    (error) => error.message === "Invalid or expired token"
  );

  const guest = await connectRawSocket(port);
  assert.equal(guest.upgradeStatus, 101);
  await guest.close();
});

test("join_user requires a valid token and only joins the authenticated user's own room", async (t) => {
  const tokenA = signToken({ _id: "user-a", roles: ["customer"] });
  const tokenB = signToken({ _id: "user-b", roles: ["customer"] });
  const userA = await openClient(t, { auth: { token: tokenA } });
  const userB = await openClient(t, { auth: { token: tokenB } });
  const guest = await openClient(t);

  userA.emit("join_user", "user-b");
  guest.emit("join_user", "user-b");
  userA.emit("join_user", "user-a");
  userB.emit("join_user", "user-b");

  assert.equal(await waitFor(() => roomsOf(userA).has("user_user-a")), true);
  assert.equal(await waitFor(() => roomsOf(userB).has("user_user-b")), true);
  await delay(100);

  assert.equal(roomsOf(userA).has("user_user-b"), false);
  assert.equal(roomsOf(guest).has("user_user-b"), false);
  assert.equal(roomsOf(userA).has("user_user-a"), true);

  socketModule.emitBookingCreated({
    restaurantId: "rest-booking",
    userId: "user-b",
    booking: {
      _id: "booking-1",
      date: "2026-12-22",
      time: "19:30",
      guests: 2,
      status: "payment_pending",
      createdAt: "2026-12-21T10:00:00.000Z",
    },
  });

  const received = await userB.waitForEvent("booking:created");
  assert.deepEqual(received, {
    _id: "booking-1",
    date: "2026-12-22",
    time: "19:30",
    guests: 2,
    status: "payment_pending",
    createdAt: "2026-12-21T10:00:00.000Z",
  });
  await delay(100);
  assert.equal(userA.hasEvent("booking:created"), false);
  assert.equal(guest.hasEvent("booking:created"), false);
});

test("join_admin requires an admin JWT and never trusts an arbitrary admin ID", async (t) => {
  const customerToken = signToken({ _id: "user-a", roles: ["customer"] });
  const adminToken = signToken({ _id: "admin-a", roles: ["SUPER_ADMIN"], permissions: ["*"], scope: "admin" });
  const customer = await openClient(t, { auth: { token: customerToken } });
  const admin = await openClient(t, { auth: { token: adminToken } });
  const guest = await openClient(t);

  customer.emit("join_admin", "admin-a");
  guest.emit("join_admin", "admin-a");
  admin.emit("join_admin", "admin-other");
  await delay(100);

  assert.equal(roomsOf(customer).has("admin_admin-a"), false);
  assert.equal(roomsOf(customer).has("admin_global"), false);
  assert.equal(roomsOf(guest).has("admin_global"), false);
  assert.equal(roomsOf(admin).has("admin_admin-other"), false);
  assert.equal(roomsOf(admin).has("admin_global"), false);

  admin.emit("join_admin", "admin-a");
  assert.equal(await waitFor(() => roomsOf(admin).has("admin_admin-a")), true);
  assert.equal(roomsOf(admin).has("admin_global"), true);
});

test("public restaurant rooms stay available to anonymous guests and preserve availability payloads", async (t) => {
  const guest = await openClient(t);
  guest.emit("join_restaurant", "public-cafe");
  assert.equal(await waitFor(() => roomsOf(guest).has("restaurant_public-cafe")), true);

  socketModule.emitTableAvailabilityChanged({
    restaurantId: "public-cafe",
    date: "2026-12-22",
    time: "20:00",
    tableIds: ["table-1", "table-2"],
    status: "held",
  });

  const payload = await guest.waitForEvent("table:availability_changed");
  assert.equal(payload.restaurantId, "public-cafe");
  assert.equal(payload.date, "2026-12-22");
  assert.equal(payload.time, "20:00");
  assert.deepEqual(payload.tableIds, ["table-1", "table-2"]);
  assert.equal(payload.status, "held");

  guest.emit("leave_restaurant", "public-cafe");
  assert.equal(await waitFor(() => !roomsOf(guest).has("restaurant_public-cafe")), true);

  // Malformed identifiers are ignored instead of creating arbitrary rooms.
  guest.emit("join_restaurant", { id: "x" });
  guest.emit("join_restaurant", "   ");
  await delay(100);
  assert.equal(roomsOf(guest).has("restaurant_[object Object]"), false);
});

test("leave_restaurant cleans canonical alias rooms and keeps rooms still referenced by another join", async (t) => {
  const { default: DiscoveryRestaurant } = await import("../src/models/discovery.model.js");
  const disc = await DiscoveryRestaurant.findOne({}).select("_id restaurantId slug").lean();
  assert.ok(disc, "A DiscoveryRestaurant document is required to verify alias resolution");

  const branchId = String(disc.restaurantId);
  const discoveryId = String(disc._id);
  const slugRoom = `restaurant_${disc.slug}`;
  const branchRoom = `restaurant_${branchId}`;
  const discoveryRoom = `restaurant_${discoveryId}`;

  const guest = await openClient(t);
  guest.emit("join_restaurant", branchId);

  assert.equal(
    await waitFor(
      () => roomsOf(guest).has(branchRoom) && roomsOf(guest).has(discoveryRoom) && roomsOf(guest).has(slugRoom),
      5000
    ),
    true,
    "branch ID should resolve branch, discovery, and slug alias rooms"
  );

  // Join the same restaurant separately by slug; rooms are now referenced by two request keys.
  guest.emit("join_restaurant", disc.slug);
  assert.equal(await waitFor(() => roomsOf(guest).has(slugRoom)), true);

  guest.emit("leave_restaurant", branchId);
  assert.equal(await waitFor(() => !roomsOf(guest).has(branchRoom) && !roomsOf(guest).has(discoveryRoom)), true);
  assert.equal(roomsOf(guest).has(slugRoom), true, "slug subscription should keep its room joined");

  guest.emit("leave_restaurant", disc.slug);
  assert.equal(await waitFor(() => !roomsOf(guest).has(slugRoom)), true);
  assert.equal(roomsOf(guest).has(branchRoom), false);
  assert.equal(roomsOf(guest).has(discoveryRoom), false);
});
