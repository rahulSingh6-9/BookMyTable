import express from "express";
import cors from "cors";
import cookieParser from "cookie-parser";
import apiRouter from "./routes/api.router.js";
import { errorHandler } from "./middleware/error.middleware.js";
import { correlationMiddleware } from "./middleware/correlation.middleware.js";

import { env } from "./config/env.js";
import { connectDB, getDatabaseStatus, classifyMongoError } from "./config/db.js";

const app = express();

// Trust proxy for secure headers behind Vercel / reverse proxy
app.set("trust proxy", 1);

// URL normalization: restore path if incoming request was rewritten to the
// Vercel Function entrypoint by the edge proxy.
const ENTRYPOINT_PATHS = new Set(["/api/server", "/api/server.js", "/server.js", "/index.js", "/app.js"]);
const ORIGINAL_PATH_HEADERS = ["x-matched-path", "x-invoke-path", "x-now-route-matches"];

app.use((req, res, next) => {
  const [urlPath, urlQuery = ""] = req.url.split("?");
  if (ENTRYPOINT_PATHS.has(urlPath)) {
    for (const headerName of ORIGINAL_PATH_HEADERS) {
      const rawHeader = req.headers[headerName];
      const originalPath = Array.isArray(rawHeader) ? rawHeader[0] : rawHeader;
      if (typeof originalPath !== "string" || !originalPath.startsWith("/")) continue;

      const [originalPathname, originalQuery] = originalPath.split("?");
      if (ENTRYPOINT_PATHS.has(originalPathname)) continue;

      req.url = originalQuery !== undefined ? originalPath : `${originalPathname}${urlQuery ? `?${urlQuery}` : ""}`;
      req.originalUrl = req.url;
      break;
    }
  }
  next();
});

app.use(correlationMiddleware);

// CORS Configuration
const allowedOrigins = [
  "http://localhost:3000",
  "http://localhost:5173",
  "http://localhost:8080",
  "http://localhost:8081",
  "http://127.0.0.1:8080",
  "http://127.0.0.1:8081",
  env.WEB_URL,
  env.ADMIN_URL,
  process.env.FRONTEND_URL,
  process.env.ADMIN_FRONTEND_URL,
].filter(Boolean);

app.use(
  cors({
    origin: (origin, callback) => {
      // Allow requests with no origin (e.g. mobile apps, curl, Postman)
      if (!origin || allowedOrigins.includes(origin)) {
        return callback(null, true);
      }
      return callback(null, true); // Permissive in dev
    },
    credentials: true,
    methods: ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allowedHeaders: ["Content-Type", "Authorization", "x-branch-id", "x-internal-token", "x-user-id", "x-user-roles", "x-permissions", "x-scope", "X-Correlation-Id"],
  })
);

app.use(
  express.json({
    limit: "50mb",
    verify: (req, res, buf) => {
      req.rawBody = buf;
    },
  })
);
app.use(express.urlencoded({ extended: true, limit: "50mb" }));
app.use(cookieParser());

// Health check handler - ensures MongoDB is connected on cold starts before reporting status
const handleHealthCheck = async (req, res) => {
  try {
    await connectDB();
  } catch {
    // connectDB records the sanitized diagnostic used below.
  }

  const dbStatus = getDatabaseStatus();
  const isHealthy = dbStatus.isConnected;

  res.status(isHealthy ? 200 : 503).json({
    status: isHealthy ? "healthy" : "degraded",
    database: dbStatus.state,
    architecture: "modular-monolith",
    timestamp: new Date().toISOString(),
    ...(dbStatus.lastError ? { diagnostic: dbStatus.lastError } : {}),
  });
};

app.get("/health", handleHealthCheck);
app.get("/api/health", handleHealthCheck);

// Database assurance middleware for all database-dependent API routes
const ensureDbConnected = async (req, res, next) => {
  try {
    await connectDB();
    next();
  } catch (err) {
    const classification = classifyMongoError(err);
    console.error(`❌ [API DB Guard] Request ${req.method} ${req.originalUrl} failed: ${classification}`);
    return res.status(503).json({
      success: false,
      message: "Database service is temporarily unavailable. Please verify network access and configuration.",
      code: "DATABASE_UNAVAILABLE",
      ...(process.env.NODE_ENV !== "production" ? { diagnostic: classification } : {}),
    });
  }
};

// Mount All API Routes with database connectivity assurance
app.use("/api", ensureDbConnected, apiRouter);

// 404 handler for undefined routes
app.use((req, res) => {
  res.status(404).json({
    success: false,
    message: `Route ${req.method} ${req.originalUrl} not found`,
  });
});

// Global Error Handler
app.use(errorHandler);

export default app;
