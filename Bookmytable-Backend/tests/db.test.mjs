import test, { before, after } from "node:test";
import assert from "node:assert/strict";
import mongoose from "mongoose";
import { connectDB, disconnectDB, getDatabaseStatus } from "../src/config/db.js";

const originalConnect = mongoose.connect;

before(async () => {
  await disconnectDB().catch(() => {});
});

after(async () => {
  mongoose.connect = originalConnect;
  await disconnectDB().catch(() => {});
});

test("concurrent connectDB calls share a single mongoose.connect attempt", async () => {
  await disconnectDB().catch(() => {});
  assert.notEqual(mongoose.connection.readyState, 1);

  let connectCalls = 0;
  let releaseConnect;
  const connectGate = new Promise((resolve) => {
    releaseConnect = resolve;
  });

  mongoose.connect = async (...args) => {
    connectCalls += 1;
    await connectGate;
    return originalConnect.apply(mongoose, args);
  };

  try {
    const first = connectDB();
    const second = connectDB();
    const third = connectDB();
    await Promise.resolve();
    await Promise.resolve();

    assert.equal(connectCalls, 1, "only one mongoose.connect should be started");
    releaseConnect();

    const [a, b, c] = await Promise.all([first, second, third]);
    assert.equal(connectCalls, 1);
    assert.equal(a, b);
    assert.equal(b, c);
    assert.equal(mongoose.connection.readyState, 1);
    assert.equal(getDatabaseStatus().isConnected, true);

    // Already connected: no further mongoose.connect call.
    const again = await connectDB();
    assert.equal(connectCalls, 1);
    assert.equal(again, a);
  } finally {
    mongoose.connect = originalConnect;
  }
});

test("a failed connectDB attempt clears its cache so later attempts can retry", async () => {
  await disconnectDB().catch(() => {});
  assert.notEqual(mongoose.connection.readyState, 1);

  let connectCalls = 0;
  mongoose.connect = async () => {
    connectCalls += 1;
    throw new Error("simulated connect failure");
  };

  try {
    await assert.rejects(() => connectDB(), /simulated connect failure/);
    assert.equal(connectCalls, 1);
    assert.equal(getDatabaseStatus().isConnected, false);

    await assert.rejects(() => connectDB(), /simulated connect failure/);
    assert.equal(connectCalls, 2, "failed connection must not remain cached");
  } finally {
    mongoose.connect = originalConnect;
  }
});
