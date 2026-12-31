import {
  buildClientInteractionPayload,
  recordInteractionSafe,
} from "./interaction.service.js";

/**
 * POST /api/interactions
 * Records a single browser-reported interaction event.
 *
 * - Identity is derived from the verified JWT (optionalProtect) when present.
 * - Anonymous visitors must provide a validated `anonymous_id`.
 * - Always resolves with a 2xx envelope (201 recorded / 200 duplicate /
 *   202 accepted-but-not-persisted) so tracking can never disturb UX.
 */
export const createInteraction = async (req, res) => {
  try {
    const payload = buildClientInteractionPayload({
      body: req.body || {},
      user: req.user || null,
      headers: req.headers || {},
    });

    const result = await recordInteractionSafe(payload, "client");

    if (result.failed) {
      return res.status(202).json({
        success: true,
        data: { recorded: false, duplicate: false },
      });
    }

    if (result.duplicate) {
      return res.status(200).json({
        success: true,
        data: { recorded: false, duplicate: true },
      });
    }

    return res.status(201).json({
      success: true,
      data: { recorded: true, duplicate: false, id: result.id },
    });
  } catch (err) {
    const status = err.status || err.statusCode || 400;
    return res.status(status).json({
      success: false,
      code: err.code || "INTERACTION_TRACKING_FAILED",
      message: err.message || "Unable to record interaction",
    });
  }
};
