import net from "node:net";

const CRLF = "\r\n";

const encodeBulk = (value) => {
  const text = String(value);
  return `$${Buffer.byteLength(text)}${CRLF}${text}${CRLF}`;
};

const encodeArray = (items) => {
  return `*${items.length}${CRLF}${items.map((item) => encodeBulk(item)).join("")}`;
};

const parseCommand = (buffer) => {
  if (buffer.length === 0) return null;

  // Inline command fallback
  if (buffer[0] !== 42) {
    const lineEnd = buffer.indexOf(CRLF);
    if (lineEnd === -1) return null;
    const args = buffer.toString("utf8", 0, lineEnd).trim().split(/\s+/).filter(Boolean);
    return { args, rest: buffer.subarray(lineEnd + 2) };
  }

  let offset = 0;
  const headerEnd = buffer.indexOf(CRLF, offset);
  if (headerEnd === -1) return null;
  const count = Number(buffer.toString("utf8", offset + 1, headerEnd));
  offset = headerEnd + 2;
  if (!Number.isInteger(count) || count < 0) return null;

  const args = [];
  for (let i = 0; i < count; i += 1) {
    const lengthEnd = buffer.indexOf(CRLF, offset);
    if (lengthEnd === -1) return null;
    if (buffer[offset] !== 36) return null;
    const length = Number(buffer.toString("utf8", offset + 1, lengthEnd));
    offset = lengthEnd + 2;
    if (!Number.isInteger(length) || length < 0) return null;
    if (buffer.length < offset + length + 2) return null;
    args.push(buffer.toString("utf8", offset, offset + length));
    offset += length + 2;
  }

  return { args, rest: buffer.subarray(offset) };
};

/**
 * Tiny Redis-compatible TCP server for tests. Supports the subset ioredis uses
 * for Pub/Sub (INFO, SELECT, CLIENT, PING, SUBSCRIBE, UNSUBSCRIBE, PUBLISH, QUIT).
 */
export const createFakeRedisServer = async () => {
  const channels = new Map(); // channel -> Set<socket>
  const sockets = new Set();
  const published = [];
  const publishedWaiters = [];

  const notifyPublished = () => {
    for (let i = publishedWaiters.length - 1; i >= 0; i -= 1) {
      const waiter = publishedWaiters[i];
      const match = published.find((entry) => waiter.predicate(entry));
      if (match) {
        clearTimeout(waiter.timer);
        publishedWaiters.splice(i, 1);
        waiter.resolve(match);
      }
    }
  };

  const addSubscriber = (socket, channel) => {
    if (!channels.has(channel)) channels.set(channel, new Set());
    channels.get(channel).add(socket);
  };

  const removeSubscriber = (socket, channel) => {
    const set = channels.get(channel);
    if (!set) return;
    set.delete(socket);
    if (set.size === 0) channels.delete(channel);
  };

  const removeSocket = (socket) => {
    sockets.delete(socket);
    for (const channel of [...channels.keys()]) {
      removeSubscriber(socket, channel);
    }
  };

  const handleCommand = (socket, args) => {
    const command = String(args[0] || "").toUpperCase();

    switch (command) {
      case "INFO":
        socket.write(encodeBulk("# Server\r\nredis_version:7.0.0\r\n"));
        break;
      case "PING":
        socket.write("+PONG\r\n");
        break;
      case "SELECT":
      case "CLIENT":
      case "HELLO":
      case "AUTH":
        socket.write("+OK\r\n");
        break;
      case "SUBSCRIBE": {
        const requested = args.slice(1);
        requested.forEach((channel, index) => {
          addSubscriber(socket, channel);
          socket.write(encodeArray(["subscribe", channel, String(index + 1)]));
        });
        break;
      }
      case "UNSUBSCRIBE": {
        const requested = args.length > 1 ? args.slice(1) : [...channels.keys()].filter((channel) => channels.get(channel)?.has(socket));
        if (requested.length === 0) {
          socket.write(encodeArray(["unsubscribe", null, "0"]));
        } else {
          requested.forEach((channel, index) => {
            removeSubscriber(socket, channel);
            socket.write(encodeArray(["unsubscribe", channel, String(index)]));
          });
        }
        break;
      }
      case "PUBLISH": {
        const [, channel, message] = args;
        const subscribers = channels.get(channel) ? [...channels.get(channel)] : [];
        for (const subscriber of subscribers) {
          try {
            subscriber.write(encodeArray(["message", channel, message]));
          } catch {}
        }
        published.push({ channel, message, subscribers: subscribers.length });
        notifyPublished();
        socket.write(`:${subscribers.length}\r\n`);
        break;
      }
      case "QUIT":
        socket.write("+OK\r\n");
        socket.end();
        break;
      default:
        socket.write("+OK\r\n");
        break;
    }
  };

  const server = net.createServer((socket) => {
    sockets.add(socket);
    let buffer = Buffer.alloc(0);

    socket.on("data", (chunk) => {
      buffer = Buffer.concat([buffer, chunk]);
      let parsed = parseCommand(buffer);
      while (parsed) {
        buffer = Buffer.from(parsed.rest);
        handleCommand(socket, parsed.args);
        parsed = parseCommand(buffer);
      }
    });
    socket.on("close", () => removeSocket(socket));
    socket.on("error", () => removeSocket(socket));
  });

  await new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", resolve);
  });

  const { port } = server.address();

  return {
    port,
    url: `redis://127.0.0.1:${port}/0`,
    published,
    waitForPublished(predicate, timeoutMs = 4000) {
      const existing = published.find(predicate);
      if (existing) return Promise.resolve(existing);
      return new Promise((resolve, reject) => {
        const waiter = {
          predicate,
          resolve,
          timer: setTimeout(() => {
            const index = publishedWaiters.indexOf(waiter);
            if (index !== -1) publishedWaiters.splice(index, 1);
            reject(new Error("Timed out waiting for Redis PUBLISH"));
          }, timeoutMs),
        };
        publishedWaiters.push(waiter);
      });
    },
    async close() {
      for (const waiter of publishedWaiters.splice(0)) clearTimeout(waiter.timer);
      for (const socket of sockets) socket.destroy();
      await new Promise((resolve) => server.close(() => resolve()));
    },
  };
};
