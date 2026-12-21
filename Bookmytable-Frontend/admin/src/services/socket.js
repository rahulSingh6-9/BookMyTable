import { io } from "socket.io-client";

/**
 * Dynamically resolve the backend Socket.IO URL
 * Supports VITE_SOCKET_URL, VITE_API_URL stripping, or Vercel production fallback
 */
const getSocketUrl = () => {
  if (import.meta.env.VITE_SOCKET_URL) {
    return import.meta.env.VITE_SOCKET_URL;
  }
  if (import.meta.env.VITE_API_URL) {
    return import.meta.env.VITE_API_URL.replace(/\/api\/?$/, "");
  }
  if (typeof window !== "undefined" && window.location.hostname.includes("vercel.app")) {
    return "https://book-my-table-server-two.vercel.app";
  }
  return "http://localhost:5000";
};

const socketUrl = getSocketUrl();
console.log("🔌 [Admin Socket] Initializing connection to:", socketUrl);

export const socket = io(socketUrl, {
  autoConnect: false, // Don't connect until login
  reconnection: true,
  reconnectionAttempts: 10,
  reconnectionDelay: 1000,
  reconnectionDelayMax: 5000,
  transports: ["websocket"], // Use WebSocket directly to prevent 404 polling errors on Vercel
  timeout: 15000,
  // Read the latest admin JWT for every handshake/reconnect without logging it.
  auth: (cb) => {
    const token = typeof window !== "undefined" ? localStorage.getItem("admin_token") : null;
    cb(token ? { token } : {});
  },
});

// Admin room to restore after automatic reconnects
let activeAdminId = null;

socket.on("connect", () => {
  console.log(`🔌 [Admin Socket] Connected successfully (ID: ${socket.id}, Transport: ${socket.io?.engine?.transport?.name})`);
  if (activeAdminId) {
    socket.emit("join_admin", activeAdminId);
    console.log(`🔌 [Admin Socket] Auto-resubscribed to admin room: admin_${activeAdminId}`);
  }
});

socket.on("disconnect", (reason) => {
  console.log("❌ [Admin Socket] Disconnected:", reason);
});

socket.on("connect_error", (err) => {
  console.warn("⚠️ [Admin Socket] Connection error:", err.message);
});

export const connectSocket = () => {
  if (!socket.connected) {
    socket.connect();
  }
  return socket;
};

export const joinAdminRoom = (adminId) => {
  if (!adminId) return;
  const cleanId = String(adminId).trim();
  if (!cleanId) return;
  activeAdminId = cleanId;
  connectSocket();
  if (socket.connected) {
    socket.emit("join_admin", cleanId);
  }
};

export const leaveAdminRoom = () => {
  activeAdminId = null;
};
