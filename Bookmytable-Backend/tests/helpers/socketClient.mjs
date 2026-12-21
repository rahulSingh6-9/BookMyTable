import WebSocket from "ws";

/**
 * Minimal Socket.IO v4 client over Engine.IO WebSocket transport (EIO=4).
 * Used so backend tests do not require adding socket.io-client as a dependency.
 */
export const connectRawSocket = (port, { auth, timeoutMs = 5000 } = {}) => {
  const url = `ws://127.0.0.1:${port}/socket.io/?EIO=4&transport=websocket`;

  return new Promise((resolve, reject) => {
    const ws = new WebSocket(url);
    const events = [];
    const waiters = new Set();
    let sid = null;
    let upgradeStatus = null;
    let settled = false;

    const finishResolve = () => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      const client = {
        ws,
        events,
        get sid() {
          return sid;
        },
        get upgradeStatus() {
          return upgradeStatus;
        },
        emit(event, payload) {
          const packet = payload === undefined ? [event] : [event, payload];
          if (ws.readyState === WebSocket.OPEN) {
            ws.send(`42${JSON.stringify(packet)}`);
          }
        },
        waitForEvent(event, predicate = () => true, timeout = 3000) {
          const existing = events.find((entry) => entry.event === event && predicate(entry.payload));
          if (existing) return Promise.resolve(existing.payload);
          return new Promise((resolveEvent, rejectEvent) => {
            const waiter = { event, predicate, resolve: resolveEvent, reject: rejectEvent };
            waiters.add(waiter);
            waiter.timer = setTimeout(() => {
              waiters.delete(waiter);
              rejectEvent(new Error(`Timed out waiting for socket event '${event}'`));
            }, timeout);
          });
        },
        hasEvent(event) {
          return events.some((entry) => entry.event === event);
        },
        close() {
          if (ws.readyState === WebSocket.CLOSED) return Promise.resolve();
          return new Promise((resolveClose) => {
            ws.once("close", () => resolveClose());
            ws.close();
          });
        },
      };
      resolve(client);
    };

    const finishReject = (error) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      try {
        ws.terminate();
      } catch {}
      reject(error);
    };

    const timer = setTimeout(() => {
      finishReject(new Error("Timed out waiting for Socket.IO handshake"));
    }, timeoutMs);

    ws.on("upgrade", (response) => {
      upgradeStatus = response.statusCode;
    });

    ws.on("message", (data) => {
      const text = data.toString();

      if (text.startsWith("0")) {
        const authPayload = auth && Object.keys(auth).length > 0 ? JSON.stringify(auth) : "";
        ws.send(`40${authPayload}`);
        return;
      }

      if (text === "2") {
        ws.send("3");
        return;
      }

      if (text.startsWith("40")) {
        try {
          const parsed = JSON.parse(text.slice(2) || "{}");
          sid = parsed.sid;
        } catch {
          sid = null;
        }
        finishResolve();
        return;
      }

      if (text.startsWith("44")) {
        let errorPayload = {};
        try {
          errorPayload = JSON.parse(text.slice(2) || "{}");
        } catch {}
        const error = new Error(errorPayload.message || "Socket.IO connection rejected");
        error.data = errorPayload.data;
        finishReject(error);
        return;
      }

      if (text.startsWith("42")) {
        try {
          const [event, payload] = JSON.parse(text.slice(2));
          events.push({ event, payload });
          for (const waiter of [...waiters]) {
            if (waiter.event === event && waiter.predicate(payload)) {
              clearTimeout(waiter.timer);
              waiters.delete(waiter);
              waiter.resolve(payload);
            }
          }
        } catch {}
      }
    });

    ws.on("error", (error) => {
      finishReject(error);
    });

    ws.on("close", () => {
      for (const waiter of waiters) {
        clearTimeout(waiter.timer);
        waiter.reject(new Error(`Socket closed while waiting for '${waiter.event}'`));
      }
      waiters.clear();
      if (!settled) finishReject(new Error("Socket closed before Socket.IO connected"));
    });
  });
};

export const waitFor = async (predicate, timeoutMs = 3000, intervalMs = 20) => {
  const startedAt = Date.now();
  while (Date.now() - startedAt < timeoutMs) {
    if (predicate()) return true;
    await new Promise((resolve) => setTimeout(resolve, intervalMs));
  }
  return predicate();
};
