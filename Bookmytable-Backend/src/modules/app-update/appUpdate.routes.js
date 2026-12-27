import express from "express";
import { checkAndroidUpdate } from "./appUpdate.controller.js";
import {
  checkUpdateQuerySchema,
  validateQueryExpress5,
} from "./appUpdate.validation.js";
import { rateLimiter } from "../../middleware/rateLimit.middleware.js";

const router = express.Router();

// Public: GET /api/app-updates/android?currentVersionCode=1&currentVersionName=1.0
router.get(
  "/android",
  rateLimiter(60, 60),
  validateQueryExpress5(checkUpdateQuerySchema),
  checkAndroidUpdate
);

export default router;
