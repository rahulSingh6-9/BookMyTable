import dns from "dns";
import http from "http";
import https from "https";
import { fileURLToPath } from "url";
import path from "path";

// In local dev environments, prioritize IPv4 for local MongoDB/Redis resolution
if (!process.env.VERCEL) {
  dns.setDefaultResultOrder("ipv4first");
  http.globalAgent.options.family = 4;
  http.globalAgent.options.autoSelectFamily = false;
  https.globalAgent.options.family = 4;
  https.globalAgent.options.autoSelectFamily = false;
}

import app from "./src/app.js";
import { env, getRazorpayConfigStatus } from "./src/config/env.js";
import { connectDB, disconnectDB } from "./src/config/db.js";
import { initSocket, shutdownSocket } from "./src/config/socket.js";
import redis from "./src/config/redis.js";

const PORT = env.PORT || 5000;

// Create the shared HTTP server and attach Socket.IO to it.
// On Vercel this actual http.Server is the default export of api/server.js.
const server = http.createServer(app);
initSocket(server);

let hasStarted = false;

export async function startServer() {
  if (hasStarted) return server;
  hasStarted = true;

  try {
    // 1. Connect to Database (also connected lazily on Vercel)
    await connectDB();

    // 2. Start HTTP server (for local dev, Docker, and standalone hosting)
    await new Promise((resolve, reject) => {
      const onError = (error) => {
        server.off("listening", onListening);
        reject(error);
      };
      const onListening = () => {
        server.off("error", onError);
        resolve();
      };
      server.once("error", onError);
      server.once("listening", onListening);
      server.listen(PORT);
    });

    console.log(`===============================================`);
    console.log(`🚀 BookMyTable Modular Monolith is Running!`);
    console.log(`📡 Port:        ${PORT}`);
    console.log(`🌐 Environment: ${env.NODE_ENV}`);
    console.log(`🔗 API Base:    http://localhost:${PORT}/api`);
    console.log(`🩺 Health:      http://localhost:${PORT}/health`);
    console.log(`⚡ Event Bus:   In-Process Modular Architecture (Zero Kafka)`);
    const rzpStatus = getRazorpayConfigStatus();
    console.log(
      `💳 Razorpay:    configured=${rzpStatus.configured} (keyId=${rzpStatus.hasKeyId}, keySecret=${rzpStatus.hasKeySecret}, webhookSecret=${rzpStatus.hasDedicatedWebhookSecret}, mode=${rzpStatus.mode})`
    );
    if (!rzpStatus.configured) {
      console.warn(
        `⚠️  Razorpay credentials missing in environment. Set RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET in Bookmytable-Backend/.env and recreate the container.`
      );
    }
    console.log(`===============================================`);

    // 3. Graceful Shutdown
    const shutdown = async (signal) => {
      console.log(`\n🛑 Received ${signal}. Gracefully shutting down...`);
      server.close(async () => {
        console.log("🔌 HTTP Server closed.");
        await disconnectDB();
        try {
          await shutdownSocket();
        } catch (e) {}
        try {
          if (redis && typeof redis.quit === "function") {
            await redis.quit();
            console.log("🔌 Redis connection closed.");
          }
        } catch (e) {}
        console.log("👋 Process terminated cleanly.");
        process.exit(0);
      });
    };

    process.on("SIGINT", () => shutdown("SIGINT"));
    process.on("SIGTERM", () => shutdown("SIGTERM"));

    return server;
  } catch (error) {
    hasStarted = false;
    console.error("❌ Error during server startup:", error.message || error);
    // In local dev/Docker, exit process. In serverless (Vercel), allow express to handle requests and return diagnostic 503
    if (!process.env.VERCEL) {
      process.exit(1);
    }
    return server;
  }
}

const isDirectRun =
  Boolean(process.argv[1]) &&
  path.resolve(process.argv[1]) === path.resolve(fileURLToPath(import.meta.url));

// Start server only for local development, Docker, and standalone environments.
// Never call listen() when this module is imported by the Vercel function.
if (isDirectRun && !process.env.VERCEL) {
  startServer();
}

// Export the actual http.Server so Vercel can handle both HTTP requests and
// WebSocket upgrades (Express REST + Socket.IO on one Function instance).
export default server;
