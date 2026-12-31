import test from "node:test";
import assert from "node:assert/strict";
import http from "node:http";
import express from "express";
import jwt from "jsonwebtoken";
import mongoose from "mongoose";

// Set JWT_SECRET BEFORE dynamically importing modules that evaluate src/config/env.js.
// This ensures tests pass in clean/CI environments with no local .env file.
process.env.JWT_SECRET = process.env.JWT_SECRET || "app-update-unit-test-secret";
const TEST_CI_API_KEY = "app-update-ci-unit-test-key-not-a-secret";
process.env.BMT_CI_API_KEY = TEST_CI_API_KEY;

const { default: AppVersion } = await import("../src/models/appVersion.model.js");
const { default: appUpdateRoutes } = await import("../src/modules/app-update/appUpdate.routes.js");
const { default: adminAppUpdateRoutes } = await import("../src/modules/admin/appUpdates/adminAppUpdate.routes.js");
const { errorHandler } = await import("../src/middleware/error.middleware.js");

const VALID_SHA = "a".repeat(64);
const VALID_SHA_UPPER = "A".repeat(64);
const VALID_URL =
  "https://github.com/OWNER/REPO/releases/download/v1.0.1/BookMyTable.apk";

const sign = (roles = ["customer"], id = "650000000000000000000001") =>
  jwt.sign(
    { _id: id, roles, scope: roles.some((r) => /admin/i.test(r)) ? "admin" : "web" },
    process.env.JWT_SECRET,
    { expiresIn: "1h" }
  );

const createTestServer = async () => {
  const app = express();
  app.set("trust proxy", 1);
  app.use(express.json());
  app.use("/api/app-updates", appUpdateRoutes);
  app.use("/api/admin/app-updates", adminAppUpdateRoutes);
  app.use(errorHandler);
  const server = http.createServer(app);
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address();
  return {
    baseUrl: `http://127.0.0.1:${port}`,
    close: () => new Promise((resolve) => server.close(resolve)),
  };
};

// Simple in-memory mock store for AppVersion + mongoose.startSession so we NEVER touch MongoDB.
const withMockDb = (initial = []) => {
  let docs = initial.map((d) => ({ ...d }));
  const orig = {
    findOne: AppVersion.findOne,
    find: AppVersion.find,
    updateMany: AppVersion.updateMany,
    create: AppVersion.create,
    countDocuments: AppVersion.countDocuments,
    findById: AppVersion.findById,
    startSession: mongoose.startSession,
  };

  let sessionMode = "standalone"; // "standalone" | "transaction"
  let createImpl = null;
  let findOneError = null;
  let findError = null;
  let txStats = { started: 0, committed: 0, aborted: 0, ended: 0 };

  const matchesFilter = (doc, filter = {}) =>
    Object.entries(filter).every(([k, v]) => {
      if (v && typeof v === "object" && Array.isArray(v.$in)) {
        return v.$in.some((item) => String(item) === String(doc[k]));
      }
      return doc[k] === v;
    });

  mongoose.startSession = async () => {
    txStats.started += 1;
    if (sessionMode === "standalone") {
      return {
        async withTransaction() {
          const err = new Error(
            "Transaction numbers are only allowed on a replica set member or mongos"
          );
          err.code = 20;
          throw err;
        },
        async endSession() {
          txStats.ended += 1;
        },
      };
    }

    let snapshot = null;
    return {
      async withTransaction(fn) {
        snapshot = docs.map((d) => ({ ...d }));
        try {
          await fn();
          txStats.committed += 1;
        } catch (err) {
          docs = snapshot;
          txStats.aborted += 1;
          throw err;
        }
      },
      async endSession() {
        txStats.ended += 1;
      },
    };
  };

  AppVersion.findOne = (filter = {}) => {
    let matches = docs.filter((d) => matchesFilter(d, filter));
    const chain = {
      sort(spec = {}) {
        const [[field, dir]] = Object.entries(spec);
        matches = [...matches].sort((a, b) =>
          dir < 0 ? b[field] - a[field] : a[field] - b[field]
        );
        return chain;
      },
      session() {
        return chain;
      },
      async lean() {
        if (findOneError) throw findOneError;
        return matches[0] ? { ...matches[0] } : null;
      },
    };
    return chain;
  };

  AppVersion.find = (filter = {}) => {
    let matches = docs.filter((d) => matchesFilter(d, filter));
    const chain = {
      sort(spec = {}) {
        const [[field, dir]] = Object.entries(spec);
        matches = [...matches].sort((a, b) =>
          dir < 0 ? b[field] - a[field] : a[field] - b[field]
        );
        return chain;
      },
      skip(n) {
        matches = matches.slice(n);
        return chain;
      },
      limit(n) {
        matches = matches.slice(0, n);
        return chain;
      },
      session() {
        return chain;
      },
      async lean() {
        if (findError) throw findError;
        return matches.map((d) => ({ ...d }));
      },
    };
    return chain;
  };

  AppVersion.countDocuments = async (filter = {}) =>
    docs.filter((d) => matchesFilter(d, filter)).length;

  AppVersion.updateMany = async (filter = {}, update = {}) => {
    let modifiedCount = 0;
    docs = docs.map((d) => {
      if (matchesFilter(d, filter)) {
        modifiedCount += 1;
        return { ...d, ...(update.$set || {}) };
      }
      return d;
    });
    return { modifiedCount };
  };

  AppVersion.create = async (input) => {
    if (createImpl) {
      return createImpl(input, docs);
    }
    const isArray = Array.isArray(input);
    const items = isArray ? input : [input];
    const createdDocs = items.map((data) => {
      const created = {
        _id: `6500000000000000000000${String(docs.length + 10).padStart(2, "0")}`,
        ...data,
      };
      docs.push(created);
      return { toObject: () => ({ ...created }) };
    });
    return isArray ? createdDocs : createdDocs[0];
  };

  AppVersion.findById = async (id) => {
    const found = docs.find((d) => String(d._id) === String(id));
    if (!found) return null;
    return {
      ...found,
      async save() {
        const idx = docs.findIndex((d) => String(d._id) === String(id));
        docs[idx] = { ...docs[idx], isActive: this.isActive };
      },
      toObject() {
        return { ...found, isActive: this.isActive };
      },
    };
  };

  return {
    getDocs: () => docs,
    getTxStats: () => ({ ...txStats }),
    setSessionMode: (mode) => {
      sessionMode = mode;
    },
    setCreateImpl: (fn) => {
      createImpl = fn;
    },
    setFindOneError: (err) => {
      findOneError = err;
    },
    setFindError: (err) => {
      findError = err;
    },
    restore: () => {
      mongoose.startSession = orig.startSession;
      AppVersion.findOne = orig.findOne;
      AppVersion.find = orig.find;
      AppVersion.updateMany = orig.updateMany;
      AppVersion.create = orig.create;
      AppVersion.countDocuments = orig.countDocuments;
      AppVersion.findById = orig.findById;
    },
  };
};

test("AppVersion model registers unique and partial unique indexes safely", () => {
  const indexes = AppVersion.schema.indexes();
  const versionIdx = indexes.find(
    ([fields]) => fields.platform === 1 && fields.versionCode === 1
  );
  const activeIdx = indexes.find(
    ([fields]) => fields.platform === 1 && fields.isActive === 1
  );
  assert.ok(versionIdx, "Expected { platform, versionCode } index");
  assert.equal(versionIdx[1].unique, true);
  assert.ok(activeIdx, "Expected { platform, isActive } index");
  assert.equal(activeIdx[1].unique, true);
  assert.deepEqual(activeIdx[1].partialFilterExpression, { isActive: true });
});

test("App update APIs enforce auth, role restrictions, validation, versioning, mandatory logic, listing, and deactivation", async (t) => {
  const srv = await createTestServer();
  const mockDb = withMockDb([]);
  t.after(async () => {
    mockDb.restore();
    await srv.close();
  });

  const superAdminToken = sign(["super_admin"]);
  const platformAdminToken = sign(["PLATFORM_ADMIN"]);
  const plainAdminToken = sign(["admin"]);
  const supportAdminToken = sign(["SUPPORT_ADMIN"]);
  const userToken = sign(["customer"]);

  const basePayload = {
    platform: "android",
    versionName: "1.0.1",
    versionCode: 2,
    downloadUrl: VALID_URL,
    checksum: VALID_SHA,
  };

  // 0. Public check with no active release
  let res = await fetch(`${srv.baseUrl}/api/app-updates/android?currentVersionCode=1`);
  assert.equal(res.status, 200);
  let body = await res.json();
  assert.equal(body.data.updateAvailable, false);
  assert.equal(body.data.latestVersionCode, null);
  assert.equal(body.data.downloadUrl, null);

  // 1. Unauthorized & forbidden publish requests rejected
  res = await fetch(`${srv.baseUrl}/api/admin/app-updates`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(basePayload),
  });
  assert.equal(res.status, 401);

  for (const token of [userToken, plainAdminToken, supportAdminToken]) {
    res = await fetch(`${srv.baseUrl}/api/admin/app-updates`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${token}`,
      },
      body: JSON.stringify(basePayload),
    });
    assert.equal(res.status, 403);
  }

  // 2. Invalid parameters rejected (HTTP URL, bad checksum, minSupported > versionCode, unknown field, invalid versionName)
  for (const badBody of [
    { ...basePayload, downloadUrl: "http://insecure.example.com/app.apk" },
    { ...basePayload, checksum: "not-a-sha256" },
    { ...basePayload, minSupportedVersionCode: 5 },
    { ...basePayload, unknownExtraField: true },
    { ...basePayload, versionName: "bad version name!" },
  ]) {
    res = await fetch(`${srv.baseUrl}/api/admin/app-updates`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${superAdminToken}`,
      },
      body: JSON.stringify(badBody),
    });
    assert.equal(res.status, 400);
  }

  // 3. Invalid public & admin query params rejected
  res = await fetch(`${srv.baseUrl}/api/app-updates/android?currentVersionCode=abc`);
  assert.equal(res.status, 400);

  res = await fetch(`${srv.baseUrl}/api/admin/app-updates/active?platform=ios`, {
    headers: { Authorization: `Bearer ${plainAdminToken}` },
  });
  assert.equal(res.status, 400);

  res = await fetch(`${srv.baseUrl}/api/admin/app-updates/active?extra=1`, {
    headers: { Authorization: `Bearer ${plainAdminToken}` },
  });
  assert.equal(res.status, 400);

  res = await fetch(`${srv.baseUrl}/api/admin/app-updates?limit=999`, {
    headers: { Authorization: `Bearer ${plainAdminToken}` },
  });
  assert.equal(res.status, 400);

  // Active release when none exists
  res = await fetch(`${srv.baseUrl}/api/admin/app-updates/active`, {
    headers: { Authorization: `Bearer ${plainAdminToken}` },
  });
  assert.equal(res.status, 200);
  body = await res.json();
  assert.equal(body.data, null);

  // 4. Create v2 release via super_admin with uppercase checksum (normalized to lowercase)
  res = await fetch(`${srv.baseUrl}/api/admin/app-updates`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${superAdminToken}`,
    },
    body: JSON.stringify({
      ...basePayload,
      releaseNotes: "Bug fixes",
      isMandatory: false,
      minSupportedVersionCode: 1,
      checksum: VALID_SHA_UPPER,
    }),
  });
  assert.equal(res.status, 201);
  const createdV2 = (await res.json()).data;
  assert.equal(createdV2.isActive, true);
  assert.equal(createdV2.checksum, VALID_SHA);

  // 5. Duplicate & older versionCode rejected with 409
  for (const conflictBody of [
    { ...basePayload, versionName: "1.0.1-dup", versionCode: 2 },
    { ...basePayload, versionName: "1.0.0", versionCode: 1 },
  ]) {
    res = await fetch(`${srv.baseUrl}/api/admin/app-updates`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${platformAdminToken}`,
      },
      body: JSON.stringify(conflictBody),
    });
    assert.equal(res.status, 409);
  }

  // 6. Public check: v1 gets optional update, v2 gets no update
  res = await fetch(`${srv.baseUrl}/api/app-updates/android?currentVersionCode=1`);
  body = await res.json();
  assert.equal(body.data.updateAvailable, true);
  assert.equal(body.data.isMandatory, false);
  assert.equal(body.data.latestVersionCode, 2);

  res = await fetch(`${srv.baseUrl}/api/app-updates/android?currentVersionCode=2`);
  body = await res.json();
  assert.equal(body.data.updateAvailable, false);
  assert.equal(body.data.downloadUrl, null);

  // 7. Publish v3 via PLATFORM_ADMIN with minSupportedVersionCode=2
  res = await fetch(`${srv.baseUrl}/api/admin/app-updates`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${platformAdminToken}`,
    },
    body: JSON.stringify({
      platform: "android",
      versionName: "1.1.0",
      versionCode: 3,
      downloadUrl: VALID_URL,
      releaseNotes: "Major update",
      isMandatory: false,
      minSupportedVersionCode: 2,
      checksum: VALID_SHA,
    }),
  });
  assert.equal(res.status, 201);
  const createdV3 = (await res.json()).data;
  assert.equal(mockDb.getDocs().filter((d) => d.isActive).length, 1);

  res = await fetch(`${srv.baseUrl}/api/app-updates/android?currentVersionCode=1`);
  body = await res.json();
  assert.equal(body.data.updateAvailable, true);
  assert.equal(body.data.isMandatory, true);

  res = await fetch(`${srv.baseUrl}/api/app-updates/android?currentVersionCode=2`);
  body = await res.json();
  assert.equal(body.data.updateAvailable, true);
  assert.equal(body.data.isMandatory, false);

  // 8. Publish v4 with explicit isMandatory: true even when currentVersionCode >= minSupportedVersionCode
  res = await fetch(`${srv.baseUrl}/api/admin/app-updates`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${superAdminToken}`,
    },
    body: JSON.stringify({
      platform: "android",
      versionName: "1.2.0",
      versionCode: 4,
      downloadUrl: VALID_URL,
      releaseNotes: "Critical security patch",
      isMandatory: true,
      minSupportedVersionCode: 1,
      checksum: VALID_SHA,
    }),
  });
  assert.equal(res.status, 201);
  const createdV4 = (await res.json()).data;

  res = await fetch(`${srv.baseUrl}/api/app-updates/android?currentVersionCode=3`);
  body = await res.json();
  assert.equal(body.data.updateAvailable, true);
  assert.equal(body.data.isMandatory, true);

  // 9. List & active endpoints (read-only admin access allowed)
  res = await fetch(`${srv.baseUrl}/api/admin/app-updates?page=1&limit=2`, {
    headers: { Authorization: `Bearer ${supportAdminToken}` },
  });
  assert.equal(res.status, 200);
  body = await res.json();
  assert.equal(body.data.length, 2);
  assert.equal(body.data[0].versionCode, 4);
  assert.equal(body.pagination.total, 3);
  assert.equal(body.pagination.pages, 2);

  res = await fetch(`${srv.baseUrl}/api/admin/app-updates/active?platform=android`, {
    headers: { Authorization: `Bearer ${supportAdminToken}` },
  });
  assert.equal(res.status, 200);
  body = await res.json();
  assert.equal(body.data.versionCode, 4);

  // 10. Deactivate authorization, validation, 404, and success
  res = await fetch(`${srv.baseUrl}/api/admin/app-updates/${createdV4._id}/deactivate`, {
    method: "PATCH",
  });
  assert.equal(res.status, 401);

  for (const token of [plainAdminToken, supportAdminToken]) {
    res = await fetch(`${srv.baseUrl}/api/admin/app-updates/${createdV4._id}/deactivate`, {
      method: "PATCH",
      headers: { Authorization: `Bearer ${token}` },
    });
    assert.equal(res.status, 403);
  }

  res = await fetch(`${srv.baseUrl}/api/admin/app-updates/not-an-object-id/deactivate`, {
    method: "PATCH",
    headers: { Authorization: `Bearer ${superAdminToken}` },
  });
  assert.equal(res.status, 400);

  res = await fetch(
    `${srv.baseUrl}/api/admin/app-updates/650000000000000000009999/deactivate`,
    {
      method: "PATCH",
      headers: { Authorization: `Bearer ${superAdminToken}` },
    }
  );
  assert.equal(res.status, 404);

  res = await fetch(`${srv.baseUrl}/api/admin/app-updates/${createdV4._id}/deactivate`, {
    method: "PATCH",
    headers: { Authorization: `Bearer ${platformAdminToken}` },
  });
  assert.equal(res.status, 200);

  // Verify no active release remains after deactivation of latest
  res = await fetch(`${srv.baseUrl}/api/app-updates/android?currentVersionCode=1`);
  body = await res.json();
  assert.equal(body.data.updateAvailable, false);
  assert.ok(createdV3._id);
});

test("CI API key can publish releases only, preserving admin JWT and payload validation", async (t) => {
  const srv = await createTestServer();
  const mockDb = withMockDb([]);
  t.after(async () => {
    mockDb.restore();
    await srv.close();
  });

  const registerUrl = `${srv.baseUrl}/api/admin/app-updates`;
  const basePayload = {
    platform: "android",
    versionName: "2.0.0",
    versionCode: 2,
    downloadUrl: VALID_URL,
    releaseNotes: "CI release",
    isMandatory: false,
    minSupportedVersionCode: 1,
    checksum: VALID_SHA,
  };
  const ciHeaders = {
    "Content-Type": "application/json",
    "X-CI-API-Key": TEST_CI_API_KEY,
    "X-Forwarded-Proto": "https",
  };

  // Missing and invalid CI credentials return 401 and never echo the key.
  let res = await fetch(registerUrl, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(basePayload),
  });
  assert.equal(res.status, 401);

  res = await fetch(registerUrl, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-CI-API-Key": "wrong-ci-key",
      "X-Forwarded-Proto": "https",
    },
    body: JSON.stringify(basePayload),
  });
  assert.equal(res.status, 401);

  // Existing payload validation still applies to CI-authenticated requests.
  res = await fetch(registerUrl, {
    method: "POST",
    headers: ciHeaders,
    body: JSON.stringify({
      ...basePayload,
      downloadUrl: "http://insecure.example.com/app.apk",
    }),
  });
  assert.equal(res.status, 400);

  // Valid CI key can register a release without an admin JWT.
  res = await fetch(registerUrl, {
    method: "POST",
    headers: ciHeaders,
    body: JSON.stringify(basePayload),
  });
  assert.equal(res.status, 201);
  let body = await res.json();
  assert.equal(body.data.versionCode, 2);
  assert.equal(body.data.isActive, true);
  assert.equal(body.data.createdBy, null);
  assert.ok(!JSON.stringify(body).includes(TEST_CI_API_KEY));
  const createdId = body.data._id;

  // CI key cannot access list, active, or deactivate admin routes.
  for (const [method, path] of [
    ["GET", ""],
    ["GET", "/active"],
    ["PATCH", `/${createdId}/deactivate`],
  ]) {
    res = await fetch(`${registerUrl}${path}`, {
      method,
      headers: {
        "X-CI-API-Key": TEST_CI_API_KEY,
        "X-Forwarded-Proto": "https",
      },
    });
    assert.equal(res.status, 401, `${method} ${path} must reject the CI API key`);
  }
  assert.equal(mockDb.getDocs().find((d) => d.versionCode === 2).isActive, true);

  // Existing super-admin JWT release registration flow remains intact.
  const superAdminToken = sign(["super_admin"]);
  res = await fetch(registerUrl, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${superAdminToken}`,
    },
    body: JSON.stringify({
      ...basePayload,
      versionName: "2.0.1",
      versionCode: 3,
    }),
  });
  assert.equal(res.status, 201);
  body = await res.json();
  assert.equal(body.data.versionCode, 3);
  assert.equal(body.data.createdBy, "650000000000000000000001");

  // Public update check remains public.
  res = await fetch(`${srv.baseUrl}/api/app-updates/android?currentVersionCode=2`);
  assert.equal(res.status, 200);
  body = await res.json();
  assert.equal(body.data.latestVersionCode, 3);
});

test("Publish handles MongoDB transactions, rollback on create failure, and E11000 conflict as HTTP 409", async (t) => {
  const srv = await createTestServer();
  const initialRelease = {
    _id: "650000000000000000000001",
    platform: "android",
    versionName: "1.0.0",
    versionCode: 1,
    downloadUrl: VALID_URL,
    releaseNotes: "Initial",
    isMandatory: false,
    minSupportedVersionCode: 1,
    checksum: VALID_SHA,
    isActive: true,
    publishedAt: new Date(),
  };
  const mockDb = withMockDb([initialRelease]);
  t.after(async () => {
    mockDb.restore();
    await srv.close();
  });

  const superAdminToken = sign(["super_admin"]);
  const nextPayload = {
    platform: "android",
    versionName: "1.0.1",
    versionCode: 2,
    downloadUrl: VALID_URL,
    checksum: VALID_SHA,
  };

  // A. Transaction mode: failure during create() aborts tx & keeps v1 active
  mockDb.setSessionMode("transaction");
  mockDb.setCreateImpl(async () => {
    const err = new Error("E11000 duplicate key error collection: app_versions index: platform_1_versionCode_1");
    err.code = 11000;
    err.keyPattern = { platform: 1, versionCode: 1 };
    throw err;
  });

  let res = await fetch(`${srv.baseUrl}/api/admin/app-updates`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${superAdminToken}`,
    },
    body: JSON.stringify(nextPayload),
  });
  assert.equal(res.status, 409);
  let body = await res.json();
  assert.equal(body.code, "VERSION_ALREADY_EXISTS");
  assert.equal(mockDb.getDocs().find((d) => d.versionCode === 1).isActive, true);
  assert.equal(mockDb.getTxStats().aborted, 1);
  assert.equal(mockDb.getTxStats().ended, 1);

  // B. Transaction mode: concurrent active-release E11000 maps to ACTIVE_RELEASE_CONFLICT (409)
  mockDb.setCreateImpl(async () => {
    const err = new Error("E11000 duplicate key error index: platform_1_isActive_1");
    err.code = 11000;
    err.keyPattern = { platform: 1, isActive: 1 };
    throw err;
  });
  res = await fetch(`${srv.baseUrl}/api/admin/app-updates`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${superAdminToken}`,
    },
    body: JSON.stringify(nextPayload),
  });
  assert.equal(res.status, 409);
  body = await res.json();
  assert.equal(body.code, "ACTIVE_RELEASE_CONFLICT");
  assert.equal(mockDb.getDocs().find((d) => d.versionCode === 1).isActive, true);

  // C. Standalone fallback: failure during create() restores previous active release
  mockDb.setSessionMode("standalone");
  mockDb.setCreateImpl(async () => {
    throw new Error("Simulated transient write error");
  });
  res = await fetch(`${srv.baseUrl}/api/admin/app-updates`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${superAdminToken}`,
    },
    body: JSON.stringify(nextPayload),
  });
  assert.equal(res.status, 500);
  body = await res.json();
  assert.equal(body.message, "Failed to publish app release.");
  assert.equal(mockDb.getDocs().find((d) => d.versionCode === 1).isActive, true);

  // D. Transaction mode: successful publish commits & leaves only new release active
  mockDb.setSessionMode("transaction");
  mockDb.setCreateImpl(null);
  res = await fetch(`${srv.baseUrl}/api/admin/app-updates`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${superAdminToken}`,
    },
    body: JSON.stringify(nextPayload),
  });
  assert.equal(res.status, 201);
  assert.equal(mockDb.getTxStats().committed, 1);
  assert.equal(mockDb.getDocs().filter((d) => d.isActive).length, 1);
  assert.equal(mockDb.getDocs().find((d) => d.isActive).versionCode, 2);
});

test("Unexpected DB errors route through global errorHandler without leaking raw messages", async (t) => {
  const srv = await createTestServer();
  const mockDb = withMockDb([]);
  t.after(async () => {
    mockDb.restore();
    await srv.close();
  });

  const adminToken = sign(["admin"]);
  mockDb.setFindError(new Error("mongodb://user:secret@cluster0/raw-internal-error"));
  mockDb.setFindOneError(new Error("mongodb://user:secret@cluster0/raw-internal-error"));

  let res = await fetch(`${srv.baseUrl}/api/admin/app-updates`, {
    headers: { Authorization: `Bearer ${adminToken}` },
  });
  assert.equal(res.status, 500);
  let body = await res.json();
  assert.equal(body.success, false);
  assert.equal(body.code, "RELEASE_LIST_FAILED");
  assert.equal(body.message, "Failed to list app releases.");
  assert.ok(!JSON.stringify(body).includes("mongodb://"));

  res = await fetch(`${srv.baseUrl}/api/admin/app-updates/active`, {
    headers: { Authorization: `Bearer ${adminToken}` },
  });
  assert.equal(res.status, 500);
  body = await res.json();
  assert.equal(body.success, false);
  assert.equal(body.code, "ACTIVE_RELEASE_FETCH_FAILED");
  assert.equal(body.message, "Failed to get active release.");
  assert.ok(!JSON.stringify(body).includes("mongodb://"));
});

test("Public update check endpoint enforces rate limiting (429 + Retry-After)", async (t) => {
  const srv = await createTestServer();
  const mockDb = withMockDb([]);
  t.after(async () => {
    mockDb.restore();
    await srv.close();
  });

  const testIp = "203.0.113.42";
  let lastStatus = 200;
  let retryAfter = null;

  for (let i = 0; i < 61; i += 1) {
    const res = await fetch(`${srv.baseUrl}/api/app-updates/android?currentVersionCode=1`, {
      headers: { "X-Forwarded-For": testIp },
    });
    lastStatus = res.status;
    retryAfter = res.headers.get("retry-after");
  }

  assert.equal(lastStatus, 429);
  assert.ok(Number(retryAfter) >= 1);
});
