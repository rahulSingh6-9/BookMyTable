import express from "express";

import { generateDescription } from "../controllers/ai.controller.js";
import {
  chatWithAssistant,
  streamChatWithAssistant,
  getConversation,
  removeConversation,
  listConversations,
  renameConversation,
  editMessage,
  regenerateMessage,
  submitMessageFeedback,
  getHealth,
  getInternalAvailability,
  internalAvailabilityMiddleware,
} from "../controllers/chat.controller.js";
import {
  chatBodySchema,
  conversationIdParamSchema,
  conversationListQuerySchema,
  messageActionParamSchema,
  renameConversationBodySchema,
  editMessageBodySchema,
  regenerateMessageBodySchema,
  feedbackBodySchema,
  internalAvailabilityQuerySchema,
  validateAiBody,
  validateAiQuery,
  validateParams,
} from "../ai.joi.js";
import { protect } from "../../../middleware/auth.middleware.js";
import { rateLimiter } from "../../../middleware/rateLimit.middleware.js";

const router = express.Router();

/* Existing endpoint — unchanged contract -------------------------------- */
router.post("/generate-description", generateDescription);

/* AI Restaurant Discovery assistant (proxied to FastAPI) ---------------- */
router.post(
  "/chat",
  protect,
  rateLimiter(20, 60),
  validateAiBody(chatBodySchema),
  chatWithAssistant
);

router.post(
  "/chat/stream",
  protect,
  rateLimiter(20, 60),
  validateAiBody(chatBodySchema),
  streamChatWithAssistant
);

router.get(
  "/conversations",
  protect,
  rateLimiter(60, 60),
  validateAiQuery(conversationListQuerySchema),
  listConversations
);

router.get(
  "/conversations/:id",
  protect,
  rateLimiter(60, 60),
  validateParams(conversationIdParamSchema),
  getConversation
);

router.patch(
  "/conversations/:id",
  protect,
  rateLimiter(30, 60),
  validateParams(conversationIdParamSchema),
  validateAiBody(renameConversationBodySchema),
  renameConversation
);

router.delete(
  "/conversations/:id",
  protect,
  rateLimiter(20, 60),
  validateParams(conversationIdParamSchema),
  removeConversation
);

const MESSAGE_ACTION_PARAM_ERROR = "Invalid conversation or message id";

router.post(
  "/conversations/:id/messages/:messageId/edit",
  protect,
  rateLimiter(20, 60),
  validateParams(messageActionParamSchema, MESSAGE_ACTION_PARAM_ERROR),
  validateAiBody(editMessageBodySchema),
  editMessage
);

router.post(
  "/conversations/:id/messages/:messageId/regenerate",
  protect,
  rateLimiter(20, 60),
  validateParams(messageActionParamSchema, MESSAGE_ACTION_PARAM_ERROR),
  validateAiBody(regenerateMessageBodySchema),
  regenerateMessage
);

router.put(
  "/conversations/:id/messages/:messageId/feedback",
  protect,
  rateLimiter(60, 60),
  validateParams(messageActionParamSchema, MESSAGE_ACTION_PARAM_ERROR),
  validateAiBody(feedbackBodySchema),
  submitMessageFeedback
);

router.get("/health", protect, rateLimiter(30, 60), getHealth);

/* Server-to-server availability bridge (internal secret, no user JWT) --- */
router.get(
  "/internal/availability",
  ...internalAvailabilityMiddleware,
  rateLimiter(120, 60),
  validateAiQuery(internalAvailabilityQuerySchema),
  getInternalAvailability
);

export default router;
