import express from "express";
import { optionalProtect } from "../../middleware/auth.middleware.js";
import { rateLimiter } from "../../middleware/rateLimit.middleware.js";
import { validate } from "../../middleware/validate.middleware.js";
import { createInteractionSchema } from "./interaction.joi.js";
import { createInteraction } from "./interaction.controller.js";

const router = express.Router();

/**
 * Anonymous requests must never be able to smuggle identity headers into
 * downstream middleware (rate limiter keys on `x-user-id`).
 */
const stripUntrustedIdentityHeaders = (req, res, next) => {
  if (!req.user?.id) {
    delete req.headers["x-user-id"];
    delete req.headers["x-user-roles"];
    delete req.headers["x-permissions"];
    delete req.headers["x-scope"];
  }
  next();
};

/**
 * POST /api/interactions
 * Public (optional auth) single-event tracking endpoint.
 * Rate limited per user (or IP for anonymous visitors): 60 events / 60s.
 */
router.post(
  "/",
  optionalProtect,
  stripUntrustedIdentityHeaders,
  rateLimiter(60, 60),
  validate(createInteractionSchema),
  createInteraction
);

export default router;
