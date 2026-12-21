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
console.log("🔌 [Socket Client] Initializing connection to:", socketUrl);

const readAuthToken = () => (typeof window !== "undefined" ? localStorage.getItem("token") : null);

export const socket = io(socketUrl, {
  autoConnect: false,
  reconnection: true,
  reconnectionAttempts: 20,
  reconnectionDelay: 1000,
  reconnectionDelayMax: 5000,
  transports: ["websocket", "polling"],
  timeout: 15000,
  // Read the latest JWT for every handshake/reconnect without logging it.
  auth: (cb) => {
    const token = readAuthToken();
    cb(token ? { token } : {});
  },
});

// Set of restaurant rooms the client is currently listening to
const activeRooms = new Set();
// Signed-in user room to restore after automatic reconnects
let activeUserId = null;

// Resubscribe to the authenticated user room and all active restaurant rooms
// on initial connect and on every reconnect after a server/function timeout.
socket.on("connect", () => {
  console.log(`🔌 [Socket Client] Connected successfully (ID: ${socket.id}, Transport: ${socket.io?.engine?.transport?.name})`);
  if (activeUserId) {
    socket.emit("join_user", activeUserId);
    console.log(`🔌 [Socket Client] Auto-resubscribed to user room: user_${activeUserId}`);
  }
  activeRooms.forEach((roomId) => {
    socket.emit("join_restaurant", roomId);
    console.log(`🔌 [Socket Client] Auto-resubscribed to room: restaurant_${roomId}`);
  });
});

socket.on("disconnect", (reason) => {
  console.log("❌ [Socket Client] Disconnected:", reason);
});

socket.on("connect_error", (err) => {
  console.warn("⚠️ [Socket Client] Connection error:", err.message);
});

export const connectSocket = () => {
  if (!socket.connected) {
    socket.connect();
  }
  return socket;
};

export const joinUserRoom = (userId) => {
  if (!userId) return;
  const cleanId = String(userId).trim();
  if (!cleanId) return;
  activeUserId = cleanId;
  connectSocket();
  if (socket.connected) {
    socket.emit("join_user", cleanId);
  }
};

export const leaveUserRoom = () => {
  activeUserId = null;
};

export const joinRestaurantRoom = (restaurantId) => {
  if (!restaurantId) return;
  const cleanId = String(restaurantId).trim();
  if (!cleanId) return;
  activeRooms.add(cleanId);
  connectSocket();
  if (socket.connected) {
    socket.emit("join_restaurant", cleanId);
    console.log(`🔌 [Socket Client] Emitted join_restaurant: ${cleanId}`);
  }
};

export const leaveRestaurantRoom = (restaurantId) => {
  if (!restaurantId) return;
  const cleanId = String(restaurantId).trim();
  activeRooms.delete(cleanId);
  if (socket.connected) {
    socket.emit("leave_restaurant", cleanId);
    console.log(`🔌 [Socket Client] Emitted leave_restaurant: ${cleanId}`);
  }
};
