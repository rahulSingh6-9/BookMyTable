import {
  checkAndroidUpdateService,
  publishAppReleaseService,
  listAppReleasesService,
  getActiveReleaseService,
  deactivateAppReleaseService,
} from "./appUpdate.service.js";

const sendKnownOrForward = (res, next, error, fallbackCode, fallbackMessage) => {
  if (error?.statusCode) {
    return res.status(error.statusCode).json({
      success: false,
      code: error.code || fallbackCode,
      message: error.message || fallbackMessage,
    });
  }
  const safeError = new Error(fallbackMessage);
  safeError.statusCode = 500;
  safeError.code = fallbackCode;
  safeError.cause = error;
  return next(safeError);
};

/**
 * GET /api/app-updates/android?currentVersionCode=1&currentVersionName=1.0
 */
export const checkAndroidUpdate = async (req, res, next) => {
  try {
    const data = await checkAndroidUpdateService({
      currentVersionCode: req.query.currentVersionCode,
      currentVersionName: req.query.currentVersionName,
    });
    return res.status(200).json({
      success: true,
      data,
    });
  } catch (error) {
    return sendKnownOrForward(
      res,
      next,
      error,
      "UPDATE_CHECK_FAILED",
      "Failed to check for app updates."
    );
  }
};

/**
 * POST /api/admin/app-updates
 */
export const publishRelease = async (req, res, next) => {
  try {
    const adminUserId = req.user?.id || req.user?._id || null;
    const data = await publishAppReleaseService(req.body, adminUserId);
    return res.status(201).json({
      success: true,
      message: "App release published successfully.",
      data,
    });
  } catch (error) {
    return sendKnownOrForward(
      res,
      next,
      error,
      "RELEASE_PUBLISH_FAILED",
      "Failed to publish app release."
    );
  }
};

/**
 * GET /api/admin/app-updates
 */
export const listReleases = async (req, res, next) => {
  try {
    const result = await listAppReleasesService({
      platform: req.query.platform || "android",
      page: req.query.page,
      limit: req.query.limit,
    });
    return res.status(200).json({
      success: true,
      data: result.items,
      pagination: result.pagination,
    });
  } catch (error) {
    return sendKnownOrForward(
      res,
      next,
      error,
      "RELEASE_LIST_FAILED",
      "Failed to list app releases."
    );
  }
};

/**
 * GET /api/admin/app-updates/active
 */
export const getActiveRelease = async (req, res, next) => {
  try {
    const platform = String(req.query.platform || "android").toLowerCase();
    const data = await getActiveReleaseService(platform);
    return res.status(200).json({
      success: true,
      data,
    });
  } catch (error) {
    return sendKnownOrForward(
      res,
      next,
      error,
      "ACTIVE_RELEASE_FETCH_FAILED",
      "Failed to get active release."
    );
  }
};

/**
 * PATCH /api/admin/app-updates/:id/deactivate
 */
export const deactivateRelease = async (req, res, next) => {
  try {
    const data = await deactivateAppReleaseService(req.params.id);
    return res.status(200).json({
      success: true,
      message: "App release deactivated successfully.",
      data,
    });
  } catch (error) {
    return sendKnownOrForward(
      res,
      next,
      error,
      "RELEASE_DEACTIVATE_FAILED",
      "Failed to deactivate app release."
    );
  }
};
