import express from "express";
import {
  verifyToken,
  verifyAdmin,
  requireRole,
} from "../../../middleware/auth.middleware.js";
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

// All admin app-update routes require a valid JWT and admin role
router.use(verifyToken, verifyAdmin);

// High-impact write operations are restricted to super_admin / PLATFORM_ADMIN
router.post(
  "/",
  requireRole(RELEASE_MANAGER_ROLES),
  validateBody(publishReleaseSchema),
  publishRelease
);
router.get("/", validateQueryExpress5(listReleasesQuerySchema), listReleases);
router.get(
  "/active",
  validateQueryExpress5(activeReleaseQuerySchema),
  getActiveRelease
);
router.patch(
  "/:id/deactivate",
  requireRole(RELEASE_MANAGER_ROLES),
  validateParams(releaseIdParamSchema),
  deactivateRelease
);

export default router;
