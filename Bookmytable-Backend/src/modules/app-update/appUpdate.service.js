import mongoose from "mongoose";
import AppVersion from "../../models/appVersion.model.js";

const makeError = (statusCode, code, message) => {
  const err = new Error(message);
  err.statusCode = statusCode;
  err.code = code;
  return err;
};

const isDuplicateKeyError = (error) =>
  error?.code === 11000 ||
  error?.cause?.code === 11000 ||
  (Array.isArray(error?.writeErrors) &&
    error.writeErrors.some((we) => we?.code === 11000));

const isTransactionsUnsupportedError = (error) => {
  const code = error?.code ?? error?.cause?.code;
  const message = String(error?.message || "");
  return (
    code === 20 ||
    /Transaction numbers are only allowed on a replica set member or mongos/i.test(
      message
    ) ||
    /Sessions are not supported/i.test(message) ||
    /does not support retryable writes/i.test(message)
  );
};

const mapPublishError = (error, platform, versionCode) => {
  if (error?.statusCode) {
    return error;
  }
  if (isDuplicateKeyError(error)) {
    const keyPattern = error?.keyPattern || {};
    const message = String(error?.message || "");
    const isActiveConflict =
      Boolean(keyPattern.isActive) || /isActive/i.test(message);
    if (isActiveConflict) {
      return makeError(
        409,
        "ACTIVE_RELEASE_CONFLICT",
        `Another active ${platform} release was published concurrently. Please retry.`
      );
    }
    return makeError(
      409,
      "VERSION_ALREADY_EXISTS",
      `Release versionCode ${versionCode} already exists for ${platform}.`
    );
  }
  return error;
};

/**
 * Check whether a newer active release exists for the given Android app version.
 * Never returns inactive releases or binary payloads.
 */
export const checkAndroidUpdateService = async ({ currentVersionCode }) => {
  const installedCode = Number(currentVersionCode);
  if (!Number.isInteger(installedCode) || installedCode < 1) {
    throw makeError(
      400,
      "INVALID_VERSION_CODE",
      "currentVersionCode must be a positive integer."
    );
  }

  const latest = await AppVersion.findOne({
    platform: "android",
    isActive: true,
  })
    .sort({ versionCode: -1 })
    .lean();

  if (!latest) {
    return {
      updateAvailable: false,
      isMandatory: false,
      latestVersionName: null,
      latestVersionCode: null,
      releaseNotes: "",
      downloadUrl: null,
      checksum: null,
      minSupportedVersionCode: null,
      publishedAt: null,
    };
  }

  const updateAvailable = latest.versionCode > installedCode;
  const isMandatory =
    updateAvailable &&
    (Boolean(latest.isMandatory) ||
      installedCode < Number(latest.minSupportedVersionCode || 1));

  return {
    updateAvailable,
    isMandatory,
    latestVersionName: latest.versionName,
    latestVersionCode: latest.versionCode,
    releaseNotes: updateAvailable ? latest.releaseNotes || "" : "",
    downloadUrl: updateAvailable ? latest.downloadUrl : null,
    checksum: updateAvailable ? latest.checksum : null,
    minSupportedVersionCode: latest.minSupportedVersionCode,
    publishedAt: latest.publishedAt || null,
  };
};

/**
 * Publish a new app release for a platform.
 * - Rejects duplicate versionCode.
 * - Rejects publishing an older/equal versionCode over an existing newer version.
 * - Deactivates any previous active release so only one active release exists.
 */
export const publishAppReleaseService = async (payload, adminUserId = null) => {
  const platform = String(payload.platform || "android").toLowerCase();
  const versionCode = Number(payload.versionCode);
  const minSupportedVersionCode = Number(payload.minSupportedVersionCode || 1);

  if (minSupportedVersionCode > versionCode) {
    throw makeError(
      400,
      "INVALID_MIN_SUPPORTED_VERSION",
      "minSupportedVersionCode cannot exceed versionCode."
    );
  }

  const createdBy =
    adminUserId && mongoose.Types.ObjectId.isValid(String(adminUserId))
      ? new mongoose.Types.ObjectId(String(adminUserId))
      : null;

  const newReleaseDoc = {
    platform,
    versionName: String(payload.versionName).trim(),
    versionCode,
    downloadUrl: String(payload.downloadUrl).trim(),
    releaseNotes: String(payload.releaseNotes || "").trim(),
    isMandatory: Boolean(payload.isMandatory),
    minSupportedVersionCode,
    checksum: String(payload.checksum).trim().toLowerCase(),
    isActive: true,
    publishedAt: new Date(),
    createdBy,
  };

  const findOneWithSession = (filter, sortSpec, session) => {
    const query = AppVersion.findOne(filter);
    if (sortSpec) query.sort(sortSpec);
    if (session && typeof query.session === "function") {
      query.session(session);
    }
    return query.lean();
  };

  const executePublishInSession = async (session) => {
    const dup = await findOneWithSession({ platform, versionCode }, null, session);
    if (dup) {
      throw makeError(
        409,
        "VERSION_ALREADY_EXISTS",
        `Release versionCode ${versionCode} already exists for ${platform}.`
      );
    }

    const latest = await findOneWithSession({ platform }, { versionCode: -1 }, session);
    if (latest && versionCode <= latest.versionCode) {
      throw makeError(
        409,
        "VERSION_NOT_NEWER",
        `Cannot publish versionCode ${versionCode}; latest existing ${platform} versionCode is ${latest.versionCode}.`
      );
    }

    // Deactivate previous active release(s) before inserting the new active release
    // so the partial unique index `{ platform: 1, isActive: 1 }` is always respected.
    await AppVersion.updateMany(
      { platform, isActive: true },
      { $set: { isActive: false } },
      { session }
    );

    const created = await AppVersion.create([newReleaseDoc], { session });
    const release = Array.isArray(created) ? created[0] : created;
    return release.toObject();
  };

  const executePublishWithRollback = async () => {
    const dup = await findOneWithSession({ platform, versionCode }, null, null);
    if (dup) {
      throw makeError(
        409,
        "VERSION_ALREADY_EXISTS",
        `Release versionCode ${versionCode} already exists for ${platform}.`
      );
    }

    const latest = await findOneWithSession({ platform }, { versionCode: -1 }, null);
    if (latest && versionCode <= latest.versionCode) {
      throw makeError(
        409,
        "VERSION_NOT_NEWER",
        `Cannot publish versionCode ${versionCode}; latest existing ${platform} versionCode is ${latest.versionCode}.`
      );
    }

    const prevActiveDocs = await AppVersion.find({ platform, isActive: true }).lean();
    const prevActiveIds = prevActiveDocs.map((doc) => doc._id).filter(Boolean);

    await AppVersion.updateMany(
      { platform, isActive: true },
      { $set: { isActive: false } }
    );

    try {
      const release = await AppVersion.create(newReleaseDoc);
      return release.toObject();
    } catch (createError) {
      if (prevActiveIds.length > 0) {
        try {
          await AppVersion.updateMany(
            { _id: { $in: prevActiveIds } },
            { $set: { isActive: true } }
          );
        } catch {
          // Best-effort rollback on standalone MongoDB deployments
        }
      }
      throw createError;
    }
  };

  let session = null;
  try {
    session = await mongoose.startSession();
  } catch {
    session = null;
  }

  try {
    if (session && typeof session.withTransaction === "function") {
      try {
        let published = null;
        await session.withTransaction(async () => {
          published = await executePublishInSession(session);
        });
        return published;
      } catch (txError) {
        if (!isTransactionsUnsupportedError(txError)) {
          throw mapPublishError(txError, platform, versionCode);
        }
        // Standalone MongoDB fallback (transactions unavailable): use compensating rollback.
        return await executePublishWithRollback();
      }
    }
    return await executePublishWithRollback();
  } catch (error) {
    throw mapPublishError(error, platform, versionCode);
  } finally {
    if (session && typeof session.endSession === "function") {
      try {
        await session.endSession();
      } catch {
        // Ignore session cleanup errors
      }
    }
  }
};

export const listAppReleasesService = async ({
  platform = "android",
  page = 1,
  limit = 20,
} = {}) => {
  const safePage = Math.max(1, Number(page) || 1);
  const safeLimit = Math.min(100, Math.max(1, Number(limit) || 20));
  const skip = (safePage - 1) * safeLimit;
  const filter = { platform: String(platform).toLowerCase() };

  const [items, total] = await Promise.all([
    AppVersion.find(filter)
      .sort({ versionCode: -1 })
      .skip(skip)
      .limit(safeLimit)
      .lean(),
    AppVersion.countDocuments(filter),
  ]);

  return {
    items,
    pagination: {
      total,
      page: safePage,
      limit: safeLimit,
      pages: Math.ceil(total / safeLimit),
    },
  };
};

export const getActiveReleaseService = async (platform = "android") => {
  return AppVersion.findOne({
    platform: String(platform).toLowerCase(),
    isActive: true,
  })
    .sort({ versionCode: -1 })
    .lean();
};

export const deactivateAppReleaseService = async (releaseId) => {
  if (!mongoose.Types.ObjectId.isValid(String(releaseId))) {
    throw makeError(400, "INVALID_RELEASE_ID", "Invalid release ID.");
  }

  const release = await AppVersion.findById(releaseId);
  if (!release) {
    throw makeError(404, "RELEASE_NOT_FOUND", "App release not found.");
  }

  release.isActive = false;
  await release.save();
  return release.toObject();
};
