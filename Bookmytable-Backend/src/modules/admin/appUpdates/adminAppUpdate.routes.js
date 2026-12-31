import express from "express";
import {
  verifyToken,
  verifyAdmin,
  requireRole,
} from "../../../middleware/auth.middleware.js";
import { verifyCiApiKey } from "../../../middleware/ciApiKey.middleware.js";
import {
  publishRelease,
  listReleases,
  getActiveRelease,
  deactivateRelease,
} from "../../app-update/appUpdate.controller.js";
import {
  publishReleaseSchema,
  releaseIdParamSchema,
  listReleasesQuerySchema,
  activeReleaseQuerySchema,
  validateBody,
  validateParams,
  validateQueryExpress5,
} from "../../app-update/appUpdate.validation.js";

const router = express.Router();

const RELEASE_MANAGER_ROLES = ["super_admin", "SUPER_ADMIN", "PLATFORM_ADMIN"];

// Release registration accepts the existing admin JWT flow or the dedicated
// CI API key. If the CI header is present, it is validated exclusively.
const authenticateReleasePublisher = (req, res, next) => {
  if (req.headers["x-ci-api-key"] !== undefined) {
    return verifyCiApiKey(req, res, next);
  }
  return verifyToken(req, res, () => {
    return verifyAdmin(req, res, () => {
      return requireRole(RELEASE_MANAGER_ROLES)(req, res, next);
    });
  });
};

// Release registration: existing Admin JWT (super_admin / PLATFORM_ADMIN) or CI key
router.post(
  "/",
  authenticateReleasePublisher,
  validateBody(publishReleaseSchema),
  publishRelease
);

// All other admin app-update routes require a valid JWT and admin role
router.get(
  "/",
  verifyToken,
  verifyAdmin,
  validateQueryExpress5(listReleasesQuerySchema),
  listReleases
);
router.get(
  "/active",
  verifyToken,
  verifyAdmin,
  validateQueryExpress5(activeReleaseQuerySchema),
  getActiveRelease
);
router.patch(
  "/:id/deactivate",
  verifyToken,
  verifyAdmin,
  requireRole(RELEASE_MANAGER_ROLES),
  validateParams(releaseIdParamSchema),
  deactivateRelease
);

export default router;
