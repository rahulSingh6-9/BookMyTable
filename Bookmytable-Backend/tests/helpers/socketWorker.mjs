import http from "node:http";
import {
  initSocket,
  emitRestaurantRatingUpdated,
  emitTableAvailabilityChanged,
  emitBookingCreated,
  emitBookingConfirmed,
  emitBookingCancelled,
  isCrossInstanceReady,
  shutdownSocket,
} from "../../src/config/socket.js";

const server = http.createServer((req, res) => {
  res.writeHead(200, { "Content-Type": "application/json" });
  res.end(JSON.stringify({ ok: true }));
});

initSocket(server);
await new Promise((resolve, reject) => {
  server.once("error", reject);
  server.listen(0, "127.0.0.1", resolve);
});

const emitByType = (message) => {
  switch (message.eventType) {
    case "rating":
      emitRestaurantRatingUpdated(message.restaurantId, message.payload);
      break;
    case "table_availability":
      emitTableAvailabilityChanged(message.payload);
      break;
    case "booking_created":
      emitBookingCreated(message.payload);
      break;
    case "booking_confirmed":
      emitBookingConfirmed(message.payload);
      break;
    case "booking_cancelled":
      emitBookingCancelled(message.payload);
      break;
    default:
      throw new Error(`Unknown emit type: ${message.eventType}`);
  }
};

process.on("message", async (message) => {
  if (!message || typeof message !== "object") return;

  if (message.type === "emit") {
    try {
      emitByType(message);
      process.send?.({ type: "emitted", id: message.id });
    } catch (error) {
      process.send?.({ type: "emit_error", id: message.id, message: error.message });
    }
    return;
  }

  if (message.type === "shutdown") {
    try {
      await shutdownSocket();
      process.exit(0);
    } catch (error) {
      process.send?.({ type: "shutdown_error", message: error.message });
      process.exit(1);
    }
  }
});

const startedAt = Date.now();
while (!isCrossInstanceReady()) {
  if (Date.now() - startedAt > 8000) {
    process.send?.({ type: "startup_error", message: "Timed out waiting for Socket.IO Redis readiness" });
    process.exit(1);
  }
  await new Promise((resolve) => setTimeout(resolve, 25));
}

process.send?.({ type: "ready", port: server.address().port });
