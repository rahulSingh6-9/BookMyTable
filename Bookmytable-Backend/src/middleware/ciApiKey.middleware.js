import crypto from "node:crypto";
import { env } from "../config/env.js";

const digest = (value) =>
  crypto.createHash("sha256").update(value, "utf8").digest();

/**
 * Dedicated CI API-key authentication for the app-update release
 * registration endpoint only. Fails closed when no key is configured.
 */
export const verifyCiApiKey = (req, res, next) => {
  const expected = String(env.BMT_CI_API_KEY || "").trim();
  const header = req.headers["x-ci-api-key"];
  const provided = typeof header === "string" ? header.trim() : "";

  if (!expected || !provided) {
    return res.status(401).json({
      success: false,
      message: "Invalid or missing CI API key",
    });
  }

  // Hash both values first so timingSafeEqual always compares equal-length buffers.
  const providedDigest = digest(provided);
  const expectedDigest = digest(expected);
  if (!crypto.timingSafeEqual(providedDigest, expectedDigest)) {
    return res.status(401).json({
      success: false,
      message: "Invalid or missing CI API key",
    });
  }

  if (env.NODE_ENV === "production" && !req.secure) {
    return res.status(403).json({
      success: false,
      message: "HTTPS is required",
    });
  }

  req.ciAuthenticated = true;
  return next();
};
