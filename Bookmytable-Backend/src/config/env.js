import dotenv from "dotenv";
dotenv.config();

export const env = {
  PORT: process.env.PORT || 5000,
  NODE_ENV: process.env.NODE_ENV || "development",
  MONGO_URI: process.env.MONGO_URI || process.env.MONGODB_URI,
  REDIS_URL: process.env.REDIS_URL || process.env.KV_URL,
  JWT_SECRET: process.env.JWT_SECRET || "secretkey1221",
  GATEWAY_SECRET: process.env.GATEWAY_SECRET || "mysecretgateway123",
  BMT_CI_API_KEY: process.env.BMT_CI_API_KEY?.trim() || "",
  WEB_URL: process.env.WEB_URL || process.env.FRONTEND_URL || "http://localhost:8080",
  ADMIN_URL: process.env.ADMIN_URL || process.env.ADMIN_FRONTEND_URL || "http://localhost:8081",
  EMAIL_USER: process.env.EMAIL_USER,
  EMAIL_PASS: process.env.EMAIL_PASS,
  CLOUD_NAME: process.env.CLOUD_NAME || process.env.CLOUDINARY_NAME,
  API_KEY: process.env.API_KEY || process.env.CLOUDINARY_KEY,
  API_SECRET: process.env.API_SECRET || process.env.CLOUDINARY_SECRET,
  GOOGLE_CLIENT_ID: process.env.GOOGLE_CLIENT_ID,
  GEMINI_API_KEY: process.env.GEMINI_API_KEY,
  // AI Restaurant Discovery service (FastAPI, server-to-server only)
  AI_SERVICE_URL: process.env.AI_SERVICE_URL || process.env.AI_CHATBOT_URL || "http://127.0.0.1:8000",
  AI_INTERNAL_SECRET: process.env.AI_INTERNAL_SECRET || process.env.AI_SERVICE_SECRET || "",
  // Budgets must exceed the FastAPI worst case: 2 Gemini calls x 2 attempts x
  // 30 s timeout + backoff + overhead (<= 140 s), and health probe <= 25 s
  // (20 s ping + 3 s reachability probe + overhead).
  AI_CHAT_TIMEOUT_MS: Number(process.env.AI_CHAT_TIMEOUT_MS) || 140000,
  AI_STREAM_TIMEOUT_MS: Number(process.env.AI_STREAM_TIMEOUT_MS) || 145000,
  AI_HEALTH_TIMEOUT_MS: Number(process.env.AI_HEALTH_TIMEOUT_MS) || 30000,
  RAZORPAY_KEY_ID: process.env.RAZORPAY_KEY_ID?.trim() || undefined,
  RAZORPAY_KEY_SECRET: process.env.RAZORPAY_KEY_SECRET?.trim() || undefined,
  RAZORPAY_WEBHOOK_SECRET:
    process.env.RAZORPAY_WEBHOOK_SECRET?.trim() ||
    process.env.RAZORPAY_KEY_SECRET?.trim() ||
    undefined,
  BOOKING_HOLD_DURATION_MINUTES: Number(process.env.BOOKING_HOLD_DURATION_MINUTES) || 10,
};

/**
 * Safe boolean-only diagnostic helper for Razorpay configuration.
 * Never returns or logs actual credential values.
 */
export const getRazorpayConfigStatus = () => {
  const hasKeyId = Boolean(env.RAZORPAY_KEY_ID);
  const hasKeySecret = Boolean(env.RAZORPAY_KEY_SECRET);
  const hasWebhookSecret = Boolean(process.env.RAZORPAY_WEBHOOK_SECRET?.trim());
  const mode = !hasKeyId
    ? "unconfigured"
    : env.RAZORPAY_KEY_ID.startsWith("rzp_live_")
    ? "live"
    : env.RAZORPAY_KEY_ID.startsWith("rzp_test_")
    ? "test"
    : "unknown";
  return {
    configured: hasKeyId && hasKeySecret,
    hasKeyId,
    hasKeySecret,
    hasDedicatedWebhookSecret: hasWebhookSecret,
    mode,
  };
};
