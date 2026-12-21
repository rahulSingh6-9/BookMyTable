import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => {
  const handlers = {};
  const fakeSocket = {
    connected: false,
    id: "socket-test",
    connect: vi.fn(),
    disconnect: vi.fn(() => {
      fakeSocket.connected = false;
    }),
    emit: vi.fn(),
    on: vi.fn((event, handler) => {
      handlers[event] = handler;
      return fakeSocket;
    }),
  };
  return {
    handlers,
    fakeSocket,
    io: vi.fn(() => fakeSocket),
  };
});

vi.mock("socket.io-client", () => ({ io: mocks.io }));

const storage = new Map();
const localStorageMock = {
  getItem: vi.fn((key) => storage.get(key) ?? null),
  setItem: vi.fn((key, value) => storage.set(key, String(value))),
  removeItem: vi.fn((key) => storage.delete(key)),
  clear: vi.fn(() => storage.clear()),
};

let socketModule;

beforeEach(async () => {
  vi.resetModules();
  storage.clear();
  storage.set("token", "jwt-first");
  mocks.fakeSocket.connected = false;
  mocks.fakeSocket.connect.mockClear();
  mocks.fakeSocket.disconnect.mockClear();
  mocks.fakeSocket.emit.mockClear();
  mocks.io.mockClear();
  for (const event of Object.keys(mocks.handlers)) delete mocks.handlers[event];

  vi.stubGlobal("window", {
    location: { hostname: "localhost" },
    localStorage: localStorageMock,
  });
  vi.stubGlobal("localStorage", localStorageMock);
  vi.spyOn(console, "log").mockImplementation(() => {});
  vi.spyOn(console, "warn").mockImplementation(() => {});

  socketModule = await import("./socket.js");
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("web socket service", () => {
  it("reads the latest JWT for every handshake auth callback", () => {
    const options = mocks.io.mock.calls[0][1];
    const authCallback = vi.fn();

    options.auth(authCallback);
    expect(authCallback).toHaveBeenLastCalledWith({ token: "jwt-first" });

    storage.set("token", "jwt-refreshed");
    options.auth(authCallback);
    expect(authCallback).toHaveBeenLastCalledWith({ token: "jwt-refreshed" });

    storage.delete("token");
    options.auth(authCallback);
    expect(authCallback).toHaveBeenLastCalledWith({});
  });

  it("joins the user and restaurant rooms once connected and leaves restaurant rooms cleanly", () => {
    socketModule.joinUserRoom("user-1");
    socketModule.joinRestaurantRoom("rest-1");
    expect(mocks.fakeSocket.connect).toHaveBeenCalled();

    mocks.fakeSocket.connected = true;
    mocks.handlers.connect();

    expect(mocks.fakeSocket.emit).toHaveBeenCalledWith("join_user", "user-1");
    expect(mocks.fakeSocket.emit).toHaveBeenCalledWith("join_restaurant", "rest-1");

    mocks.fakeSocket.emit.mockClear();
    socketModule.leaveRestaurantRoom("rest-1");
    expect(mocks.fakeSocket.emit).toHaveBeenCalledWith("leave_restaurant", "rest-1");
  });

  it("rejoins required rooms and uses the refreshed token after reconnect", () => {
    socketModule.joinUserRoom("user-1");
    socketModule.joinRestaurantRoom("rest-1");

    mocks.fakeSocket.connected = true;
    mocks.handlers.connect();
    mocks.fakeSocket.emit.mockClear();

    storage.set("token", "jwt-reconnected");
    mocks.fakeSocket.connected = false;
    mocks.handlers.disconnect("transport close");

    const options = mocks.io.mock.calls[0][1];
    const authCallback = vi.fn();
    options.auth(authCallback);
    expect(authCallback).toHaveBeenLastCalledWith({ token: "jwt-reconnected" });

    mocks.handlers.connect();
    expect(mocks.fakeSocket.emit).toHaveBeenCalledTimes(2);
    expect(mocks.fakeSocket.emit).toHaveBeenCalledWith("join_user", "user-1");
    expect(mocks.fakeSocket.emit).toHaveBeenCalledWith("join_restaurant", "rest-1");
  });

  it("stops restoring the user room after leaving it", () => {
    socketModule.joinUserRoom("user-1");
    mocks.fakeSocket.connected = true;
    mocks.handlers.connect();
    mocks.fakeSocket.emit.mockClear();

    socketModule.leaveUserRoom();
    mocks.handlers.connect();

    expect(mocks.fakeSocket.emit).not.toHaveBeenCalledWith("join_user", "user-1");
  });
});
