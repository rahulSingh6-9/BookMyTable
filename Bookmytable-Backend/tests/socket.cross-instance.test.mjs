import test, { after, before } from "node:test";
import assert from "node:assert/strict";
import crypto from "node:crypto";
import { fork } from "node:child_process";
import { fileURLToPath } from "node:url";
import jwt from "jsonwebtoken";
import { createFakeRedisServer } from "./helpers/fakeRedisServer.mjs";
import { connectRawSocket, waitFor } from "./helpers/socketClient.mjs";

const workerPath = fileURLToPath(new URL("./helpers/socketWorker.mjs", import.meta.url));
const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

let fakeRedis;
let workers = [];
let channel;
const JWT_SECRET = "cross-instance-socket-test-secret";

const spawnWorker = () => {
  return new Promise((resolve, reject) => {
    const child = fork(workerPath, [], {
      env: {
        ...process.env,
        REDIS_URL: fakeRedis.url,
        SOCKET_PUBSUB_CHANNEL: channel,
        JWT_SECRET,
      },
      stdio: ["ignore", "ignore", "pipe", "ipc"],
    });

    let stderr = "";
    child.stderr.on("data", (chunk) => {
      stderr += chunk.toString();
    });

    const timer = setTimeout(() => {
      child.kill();
      reject(new Error(`Worker startup timed out. ${stderr.slice(0, 500)}`));
    }, 10000);

    const onMessage = (message) => {
      if (message?.type === "ready") {
        clearTimeout(timer);
        child.off("message", onMessage);
        resolve({ child, port: message.port });
      } else if (message?.type === "startup_error") {
        clearTimeout(timer);
        child.off("message", onMessage);
        reject(new Error(`${message.message}. ${stderr.slice(0, 500)}`));
      }
    };

    child.on("message", onMessage);
    child.once("exit", (code) => {
      clearTimeout(timer);
      reject(new Error(`Worker exited before ready (code ${code}). ${stderr.slice(0, 500)}`));
    });
  });
};

const requestEmit = (worker, message) => {
  const id = crypto.randomUUID();
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      worker.child.off("message", onMessage);
      reject(new Error(`Timed out waiting for worker emit '${message.eventType}'`));
    }, 3000);

    const onMessage = (response) => {
      if (response?.id !== id) return;
      clearTimeout(timer);
      worker.child.off("message", onMessage);
      if (response.type === "emitted") resolve();
      else reject(new Error(response.message || "Worker emit failed"));
    };

    worker.child.on("message", onMessage);
    worker.child.send({ type: "emit", id, ...message });
  });
};

const shutdownWorker = async (worker) => {
  if (!worker?.child || worker.child.exitCode !== null) return;
  await new Promise((resolve) => {
    const timer = setTimeout(() => {
      worker.child.kill();
      resolve();
    }, 3000);
    worker.child.once("exit", () => {
      clearTimeout(timer);
      resolve();
    });
    try {
      worker.child.send({ type: "shutdown" });
    } catch {
      worker.child.kill();
    }
  });
};

before(async () => {
  fakeRedis = await createFakeRedisServer();
  channel = `bmt:test:cross:${crypto.randomUUID()}`;
  workers = await Promise.all([spawnWorker(), spawnWorker()]);
});

after(async () => {
  await Promise.all(workers.map(shutdownWorker));
  if (fakeRedis) await fakeRedis.close();
});

test("Redis Pub/Sub delivers rating, availability, and booking events across separate server instances without duplicates", async (t) => {
  const [workerA, workerB] = workers;
  const token = jwt.sign(
    { _id: "user-shared", roles: ["customer"], permissions: [], scope: "web" },
    JWT_SECRET,
    { expiresIn: "1h" }
  );

  const clientA = await connectRawSocket(workerA.port, { auth: { token } });
  const clientB = await connectRawSocket(workerB.port, { auth: { token } });
  t.after(() => clientA.close());
  t.after(() => clientB.close());

  assert.equal(clientA.upgradeStatus, 101);
  assert.equal(clientB.upgradeStatus, 101);

  clientB.emit("join_restaurant", "shared-rest");
  clientA.emit("join_user", "user-shared");
  await delay(200);

  const ratingPayload = {
    restaurantId: "shared-rest",
    averageRating: 4.6,
    totalReviews: 12,
    ratingBreakdown: { food: 4.7, ambience: 4.5, service: 4.6 },
    starDistribution: { 5: 8, 4: 3, 3: 1, 2: 0, 1: 0 },
  };

  await requestEmit(workerA, {
    eventType: "rating",
    restaurantId: "shared-rest",
    payload: ratingPayload,
  });

  const [restaurantRatingB, discoveryRatingA, discoveryRatingB] = await Promise.all([
    clientB.waitForEvent("restaurant_rating_updated"),
    clientA.waitForEvent("discovery_rating_updated"),
    clientB.waitForEvent("discovery_rating_updated"),
  ]);

  assert.deepEqual(restaurantRatingB, ratingPayload);
  assert.deepEqual(discoveryRatingA, ratingPayload);
  assert.deepEqual(discoveryRatingB, ratingPayload);
  assert.equal(clientA.hasEvent("restaurant_rating_updated"), false);

  await requestEmit(workerA, {
    eventType: "table_availability",
    payload: {
      restaurantId: "shared-rest",
      date: "2026-12-22",
      time: "20:00",
      tableIds: ["t-1"],
      status: "held",
    },
  });

  const availabilityB = await clientB.waitForEvent("table:availability_changed");
  assert.equal(availabilityB.tableIds[0], "t-1");
  assert.equal(availabilityB.status, "held");
  assert.equal(clientA.hasEvent("table:availability_changed"), false);

  const booking = {
    _id: "booking-cross-1",
    date: "2026-12-22",
    time: "20:00",
    guests: 4,
    status: "confirmed",
    createdAt: "2026-12-21T10:00:00.000Z",
  };
  await requestEmit(workerA, {
    eventType: "booking_created",
    payload: { restaurantId: "shared-rest", userId: "user-shared", booking },
  });

  const [bookingA, bookingB] = await Promise.all([
    clientA.waitForEvent("booking:created"),
    clientB.waitForEvent("booking:created"),
  ]);
  assert.deepEqual(bookingA, booking);
  assert.deepEqual(bookingB, booking);

  // Give any stray Redis echo a chance to arrive; sender filtering must prevent duplicates locally.
  await delay(200);
  for (const [eventName, expectedA, expectedB] of [
    ["restaurant_rating_updated", 0, 1],
    ["discovery_rating_updated", 1, 1],
    ["table:availability_changed", 0, 1],
    ["booking:created", 1, 1],
  ]) {
    assert.equal(
      clientA.events.filter((entry) => entry.event === eventName).length,
      expectedA,
      `instance A ${eventName}`
    );
    assert.equal(
      clientB.events.filter((entry) => entry.event === eventName).length,
      expectedB,
      `instance B ${eventName}`
    );
  }

  const publishedEvents = fakeRedis.published
    .filter((entry) => entry.channel === channel)
    .map((entry) => JSON.parse(entry.message));
  assert.ok(publishedEvents.some((entry) => entry.event === "restaurant_rating_updated" && entry.room === "restaurant_shared-rest"));
  assert.ok(publishedEvents.some((entry) => entry.event === "discovery_rating_updated" && entry.room === null));
  assert.ok(await waitFor(() => fakeRedis.published.some((entry) => entry.channel === channel && entry.subscribers >= 1), 2000));
});
