import { Server } from "socket.io";
import crypto from "crypto";
import Redis from "ioredis";
import jwt from "jsonwebtoken";
import { env } from "./env.js";
import { connectDB } from "./db.js";
import { ADMIN_ROLES } from "../middleware/auth.middleware.js";

let io = null;
const INSTANCE_ID = crypto.randomUUID();
const PUBSUB_CHANNEL = process.env.SOCKET_PUBSUB_CHANNEL || "bmt:socket_events";
const MAX_PENDING_CROSS_INSTANCE_MESSAGES = 100;
const MAX_ROOM_ID_LENGTH = 128;
const MAX_RESTAURANT_ROOMS_PER_SOCKET = 100;

let pubClient = null;
let subClient = null;
let isPubSubActive = false;
const pendingCrossInstanceMessages = [];

const createRedisOptions = () => ({
  lazyConnect: true,
  maxRetriesPerRequest: 1,
  connectTimeout: 5000,
  enableReadyCheck: true,
  retryStrategy(times) {
    if (times > 3) return null;
    return Math.min(times * 1000, 3000);
  },
});

const publishCrossInstanceMessage = (message) => {
  if (!pubClient || pubClient.status !== "ready") return false;

  try {
    pubClient.publish(PUBSUB_CHANNEL, message).catch((err) => {
      console.warn("⚠️ [Socket PubSub Publish Error]:", err.message);
    });
    return true;
  } catch (err) {
    console.warn("⚠️ [Socket PubSub Publish Error]:", err.message);
    return false;
  }
};

const flushPendingCrossInstanceMessages = () => {
  while (pendingCrossInstanceMessages.length > 0 && pubClient?.status === "ready") {
    const message = pendingCrossInstanceMessages.shift();
    publishCrossInstanceMessage(message);
  }
};

/**
 * Initialize Redis Pub/Sub for cross-instance event broadcasting across Vercel Functions
 */
const initRedisPubSub = () => {
  if (!env.REDIS_URL) {
    console.log("ℹ️ [Socket.IO PubSub] REDIS_URL not configured. Operating in single-instance in-memory mode.");
    return;
  }

  if (pubClient || subClient) return;

  try {
    pubClient = new Redis(env.REDIS_URL, createRedisOptions());
    subClient = new Redis(env.REDIS_URL, createRedisOptions());

    pubClient.on("error", (err) => {
      console.warn("⚠️ [Redis PubClient]:", err.message);
    });

    pubClient.on("ready", () => {
      flushPendingCrossInstanceMessages();
    });

    pubClient.on("end", () => {
      pendingCrossInstanceMessages.length = 0;
    });

    subClient.on("error", (err) => {
      console.warn("⚠️ [Redis SubClient]:", err.message);
    });

    subClient.on("end", () => {
      isPubSubActive = false;
    });

    subClient.on("message", (channel, message) => {
      if (channel !== PUBSUB_CHANNEL) return;
      try {
        const { room, event, payload, senderInstanceId } = JSON.parse(message);
        // Only deliver if originating from another Vercel Function instance
        if (senderInstanceId !== INSTANCE_ID && event && io) {
          if (room) {
            io.to(room).emit(event, payload);
          } else {
            io.emit(event, payload);
          }
          console.log(`📡 [Cross-Instance Inbound] Event '${event}' delivered to room '${room || "*"}' from instance ${String(senderInstanceId).slice(0, 8)}`);
        }
      } catch (err) {
        console.warn("⚠️ [Socket PubSub Parse Error]:", err.message);
      }
    });

    Promise.resolve(pubClient.connect()).catch((err) => {
      console.warn("⚠️ [Socket.IO PubSub] Could not connect publisher to Redis. Falling back to local in-memory rooms:", err.message);
    });

    Promise.resolve(subClient.connect())
      .then(() => subClient.subscribe(PUBSUB_CHANNEL))
      .then(() => {
        isPubSubActive = true;
        console.log(`✅ [Socket.IO PubSub] Cross-instance event synchronization ACTIVE on channel '${PUBSUB_CHANNEL}' (Instance: ${INSTANCE_ID.slice(0, 8)})`);
      })
      .catch((err) => {
        isPubSubActive = false;
        console.warn("⚠️ [Socket.IO PubSub] Could not connect subscriber to Redis. Falling back to local in-memory rooms:", err.message);
      });
  } catch (err) {
    console.warn("⚠️ [Socket.IO PubSub] Init error:", err.message);
  }
};

/**
 * Publish event across all Vercel instances via Redis Pub/Sub.
 * Events emitted while the publisher is still connecting are queued briefly and
 * flushed as soon as the Redis client becomes ready.
 */
export const broadcastCrossInstance = (room, event, payload) => {
  if (!env.REDIS_URL) return;

  try {
    const msg = JSON.stringify({
      room,
      event,
      payload,
      senderInstanceId: INSTANCE_ID,
      timestamp: Date.now(),
    });

    if (publishCrossInstanceMessage(msg)) return;

    if (pubClient && !["end", "close"].includes(pubClient.status)) {
      if (pendingCrossInstanceMessages.length >= MAX_PENDING_CROSS_INSTANCE_MESSAGES) {
        pendingCrossInstanceMessages.shift();
      }
      pendingCrossInstanceMessages.push(msg);
    }
  } catch (err) {
    console.warn("⚠️ [Socket PubSub Broadcast Error]:", err.message);
  }
};

export const isCrossInstanceReady = () => Boolean(isPubSubActive && pubClient && pubClient.status === "ready");

const normalizeRoomIdentifier = (value) => {
  let candidate = value;
  if (typeof candidate === "number" && Number.isFinite(candidate)) {
    candidate = String(candidate);
  }
  if (typeof candidate !== "string") return null;

  const trimmed = candidate.trim();
  if (!trimmed || trimmed.length > MAX_ROOM_ID_LENGTH) return null;
  if (/[\s\x00-\x1f\x7f]/.test(trimmed)) return null;
  return trimmed;
};

const extractHandshakeToken = (socket) => {
  const authToken = socket.handshake?.auth?.token;
  if (authToken !== undefined && authToken !== null) {
    if (typeof authToken !== "string") return { present: true, token: null };
    const trimmed = authToken.trim();
    if (trimmed) return { present: true, token: trimmed };
  }

  const authHeader = socket.handshake?.headers?.authorization;
  if (typeof authHeader === "string" && authHeader.startsWith("Bearer ")) {
    const trimmed = authHeader.slice(7).trim();
    if (trimmed) return { present: true, token: trimmed };
  }

  return { present: false, token: null };
};

const authenticateSocket = (socket, next) => {
  const { present, token } = extractHandshakeToken(socket);

  // Anonymous connections are allowed so public restaurant rooms keep working.
  if (!present) {
    socket.data.user = null;
    return next();
  }

  if (!token) {
    const error = new Error("Invalid or expired token");
    error.data = { code: "SOCKET_AUTH_INVALID" };
    return next(error);
  }

  try {
    const decoded = jwt.verify(token, env.JWT_SECRET);
    const rawUserId = decoded?._id ?? decoded?.id;
    if (typeof rawUserId !== "string" && typeof rawUserId !== "number") {
      throw new Error("Token subject is missing");
    }

    const userId = String(rawUserId).trim();
    if (!userId) throw new Error("Token subject is missing");

    socket.data.user = {
      id: userId,
      roles: Array.isArray(decoded.roles) ? decoded.roles.filter((role) => typeof role === "string") : [],
      permissions: Array.isArray(decoded.permissions)
        ? decoded.permissions.filter((permission) => typeof permission === "string")
        : [],
      scope: typeof decoded.scope === "string" ? decoded.scope : "web",
    };
    return next();
  } catch (err) {
    const error = new Error("Invalid or expired token");
    error.data = { code: "SOCKET_AUTH_INVALID" };
    return next(error);
  }
};

const hasAdminRole = (user) => user?.roles?.some((role) => ADMIN_ROLES.includes(role));

/**
 * Initialize Socket.IO Server with CORS, WebSocket transport, JWT auth, and room security
 */
export const initSocket = (server) => {
  if (io) return io;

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

  io = new Server(server, {
    cors: {
      origin: (origin, callback) => {
        if (!origin || allowedOrigins.includes(origin)) {
          return callback(null, true);
        }
        return callback(null, true); // Permissive in dev/cross-origin
      },
      methods: ["GET", "POST", "PUT", "PATCH", "DELETE"],
      credentials: true,
    },
    transports: ["websocket", "polling"],
    pingTimeout: 30000,
    pingInterval: 25000,
  });

  // Verify optional JWT in the handshake without breaking public guest rooms.
  io.use(authenticateSocket);

  // Start cross-instance Redis synchronization
  initRedisPubSub();

  io.on("connection", (socket) => {
    console.log(`🔌 [Socket.IO] Client connected: ${socket.id} (Transport: ${socket.conn.transport.name}, Auth: ${socket.data.user ? "user" : "anonymous"})`);

    // Track every room joined on behalf of a requested restaurant ID so
    // leave_restaurant can clean up canonical alias rooms without dropping
    // rooms still referenced by another active restaurant subscription.
    const joinedRestaurants = new Map(); // requestKey -> Set<roomName>
    const restaurantRoomOwners = new Map(); // roomName -> Set<requestKey>
    const pendingAliasLookups = new Set();

    const joinTrackedRestaurantRoom = (requestKey, roomName) => {
      let rooms = joinedRestaurants.get(requestKey);
      if (!rooms) {
        rooms = new Set();
        joinedRestaurants.set(requestKey, rooms);
      }

      if (rooms.has(roomName)) return false;
      rooms.add(roomName);

      let owners = restaurantRoomOwners.get(roomName);
      if (!owners) {
        owners = new Set();
        restaurantRoomOwners.set(roomName, owners);
      }
      owners.add(requestKey);

      socket.join(roomName);
      return true;
    };

    // Handle room subscription with canonical alias resolution (Branch ID <-> Discovery ID <-> Slug)
    socket.on("join_restaurant", async (restaurantId) => {
      const cleanId = normalizeRoomIdentifier(restaurantId);
      if (!cleanId) return;

      if (!joinedRestaurants.has(cleanId) && joinedRestaurants.size >= MAX_RESTAURANT_ROOMS_PER_SOCKET) {
        console.warn(`⚠️ [Socket ${socket.id}] Restaurant room subscription limit reached`);
        return;
      }

      // 1. Join requested room immediately
      if (joinTrackedRestaurantRoom(cleanId, `restaurant_${cleanId}`)) {
        console.log(`🔌 [Socket ${socket.id}] Joined room: restaurant_${cleanId}`);
      }

      // 2. Resolve aliases so client receives events whether emitted by BranchId, DiscoveryId, or Slug
      const isObjectId = /^[0-9a-fA-F]{24}$/.test(cleanId);
      if (!isObjectId || pendingAliasLookups.has(cleanId)) return;

      pendingAliasLookups.add(cleanId);
      try {
        // Cold Vercel instances may not have opened MongoDB yet.
        await connectDB();
        if (!joinedRestaurants.has(cleanId)) return;

        const { default: DiscoveryRestaurant } = await import("../models/discovery.model.js");
        if (!joinedRestaurants.has(cleanId)) return;

        const disc = await DiscoveryRestaurant.findOne({
          $or: [{ _id: cleanId }, { restaurantId: cleanId }],
        }).select("_id restaurantId slug").lean();

        // Client may have left while the database lookup was in flight.
        if (!disc || !joinedRestaurants.has(cleanId)) return;

        const aliasRooms = [];
        if (disc.restaurantId) aliasRooms.push(`restaurant_${disc.restaurantId}`);
        if (disc._id) aliasRooms.push(`restaurant_${disc._id}`);
        if (disc.slug) aliasRooms.push(`restaurant_${disc.slug}`);

        const joinedAliases = [];
        for (const room of aliasRooms) {
          if (!joinedRestaurants.has(cleanId)) break;
          if (joinTrackedRestaurantRoom(cleanId, room)) joinedAliases.push(room);
        }

        if (joinedAliases.length > 0) {
          console.log(`🔌 [Socket ${socket.id}] Joined canonical rooms: ${joinedAliases.join(", ")}`);
        }
      } catch (err) {
        // Non-blocking alias lookup; the requested room remains joined.
        console.warn(`⚠️ [Socket ${socket.id}] Restaurant alias lookup skipped: ${err.message}`);
      } finally {
        pendingAliasLookups.delete(cleanId);
      }
    });

    socket.on("leave_restaurant", (restaurantId) => {
      const cleanId = normalizeRoomIdentifier(restaurantId);
      if (!cleanId) return;

      const rooms = joinedRestaurants.get(cleanId);
      if (!rooms) return;

      joinedRestaurants.delete(cleanId);
      const leftRooms = [];

      for (const roomName of rooms) {
        const owners = restaurantRoomOwners.get(roomName);
        if (!owners) continue;
        owners.delete(cleanId);
        if (owners.size === 0) {
          restaurantRoomOwners.delete(roomName);
          socket.leave(roomName);
          leftRooms.push(roomName);
        }
      }

      if (leftRooms.length > 0) {
        console.log(`🔌 [Socket ${socket.id}] Left rooms: ${leftRooms.join(", ")}`);
      }
    });

    socket.on("join_user", (userId) => {
      const cleanId = normalizeRoomIdentifier(userId);
      const user = socket.data.user;
      if (!user || !cleanId || cleanId !== user.id) {
        if (cleanId) {
          console.warn(`⚠️ [Socket ${socket.id}] Rejected unauthorized join_user`);
        }
        return;
      }

      socket.join(`user_${user.id}`);
      console.log(`🔌 [Socket ${socket.id}] Joined user room: user_${user.id}`);
    });

    socket.on("join_admin", (adminId) => {
      const user = socket.data.user;
      if (!user || !hasAdminRole(user)) {
        console.warn(`⚠️ [Socket ${socket.id}] Rejected unauthorized join_admin`);
        return;
      }

      const cleanId = adminId === undefined || adminId === null ? user.id : normalizeRoomIdentifier(adminId);
      if (!cleanId || cleanId !== user.id) {
        console.warn(`⚠️ [Socket ${socket.id}] Rejected mismatched join_admin`);
        return;
      }

      socket.join(`admin_${user.id}`);
      socket.join("admin_global");
      console.log(`🔌 [Socket ${socket.id}] Joined admin room: admin_${user.id}`);
    });

    socket.on("disconnect", (reason) => {
      console.log(`❌ [Socket.IO] Client disconnected: ${socket.id} (${reason})`);
    });
  });

  return io;
};

export const getIO = () => {
  return io;
};

/**
 * Close Socket.IO and Redis Pub/Sub clients cleanly (used during shutdown/tests).
 */
export const shutdownSocket = async () => {
  pendingCrossInstanceMessages.length = 0;
  isPubSubActive = false;

  const clients = [pubClient, subClient];
  pubClient = null;
  subClient = null;
  for (const client of clients) {
    try {
      client?.disconnect();
    } catch (err) {}
  }

  const activeIo = io;
  io = null;
  if (activeIo) {
    await new Promise((resolve) => {
      activeIo.close(() => resolve());
    });
  }
};

const emitToRoom = (room, event, payload) => {
  if (io) io.to(room).emit(event, payload);
  broadcastCrossInstance(room, event, payload);
};

const emitToAll = (event, payload) => {
  if (io) io.emit(event, payload);
  broadcastCrossInstance(null, event, payload);
};

/**
 * Emit table availability change to connected clients viewing the restaurant
 * Synchronizes: table lock created, released, expired, and booking confirmed
 * Safe: only broadcasts table IDs, date, time, and new status (held / available / booked)
 */
export const emitTableAvailabilityChanged = ({ restaurantId, date, time, tableIds, status }) => {
  if (!restaurantId) return;

  const payload = {
    restaurantId: String(restaurantId),
    date,
    time,
    tableIds: Array.isArray(tableIds) ? tableIds.map(String) : [String(tableIds)],
    status, // "held" | "available" | "booked"
    timestamp: new Date().toISOString(),
  };

  const room = `restaurant_${restaurantId}`;
  if (io) {
    console.log(`📡 [Socket Local] table:availability_changed emitted to ${room}:`, payload);
  }
  emitToRoom(room, "table:availability_changed", payload);
};

/**
 * Emit booking confirmation to restaurant and customer rooms
 */
export const emitBookingConfirmed = ({ restaurantId, userId, booking }) => {
  const safeBooking = {
    _id: booking._id,
    date: booking.date,
    time: booking.time,
    guests: booking.guests,
    status: booking.status,
    tablePrice: booking.tablePrice,
    grandTotal: booking.grandTotal,
    tables: booking.tables,
    createdAt: booking.createdAt,
  };

  if (restaurantId) {
    emitToRoom(`restaurant_${restaurantId}`, "booking:confirmed", safeBooking);
  }

  if (userId) {
    emitToRoom(`user_${userId}`, "booking:confirmed", safeBooking);
  }
};

/**
 * Emit booking cancellation to restaurant and customer rooms
 */
export const emitBookingCancelled = ({ restaurantId, userId, bookingId, tableIds, date, time }) => {
  const payload = { bookingId, tableIds, date, time, status: "cancelled" };

  if (restaurantId) {
    emitToRoom(`restaurant_${restaurantId}`, "booking:cancelled", payload);
  }

  if (userId) {
    emitToRoom(`user_${userId}`, "booking:cancelled", payload);
  }
};

/**
 * Emit booking created / payment pending
 */
export const emitBookingCreated = ({ restaurantId, userId, booking }) => {
  const safeBooking = {
    _id: booking._id,
    date: booking.date,
    time: booking.time,
    guests: booking.guests,
    status: booking.status,
    createdAt: booking.createdAt,
  };

  if (restaurantId) {
    emitToRoom(`restaurant_${restaurantId}`, "booking:created", safeBooking);
  }

  if (userId) {
    emitToRoom(`user_${userId}`, "booking:created", safeBooking);
  }
};

/**
 * Emit rating updates locally and across all instances (restaurant room + discovery feed)
 */
export const emitRestaurantRatingUpdated = (restaurantId, payload) => {
  if (!restaurantId) return;

  const room = `restaurant_${restaurantId}`;
  emitToRoom(room, "restaurant_rating_updated", payload);
  emitToAll("discovery_rating_updated", payload);
};
