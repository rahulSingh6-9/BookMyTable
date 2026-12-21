import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => {
  const handlers = {};
  const fakeSocket = {
    connected: false,
    id: "admin-socket-test",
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
  storage.set("admin_token", "admin-jwt-first");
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

describe("admin socket service", () => {
  it("reads the latest admin JWT for every handshake auth callback", () => {
    const options = mocks.io.mock.calls[0][1];
    const authCallback = vi.fn();

    options.auth(authCallback);
    expect(authCallback).toHaveBeenLastCalledWith({ token: "admin-jwt-first" });

    storage.set("admin_token", "admin-jwt-refreshed");
    options.auth(authCallback);
    expect(authCallback).toHaveBeenLastCalledWith({ token: "admin-jwt-refreshed" });

    storage.delete("admin_token");
    options.auth(authCallback);
    expect(authCallback).toHaveBeenLastCalledWith({});
  });

  it("joins the admin room once connected", () => {
    socketModule.joinAdminRoom("admin-1");
    expect(mocks.fakeSocket.connect).toHaveBeenCalled();
    expect(mocks.fakeSocket.emit).not.toHaveBeenCalled();

    mocks.fakeSocket.connected = true;
    mocks.handlers.connect();
    expect(mocks.fakeSocket.emit).toHaveBeenCalledWith("join_admin", "admin-1");
  });

  it("rejoins the admin room and uses the refreshed token after reconnect", () => {
    socketModule.joinAdminRoom("admin-1");
    mocks.fakeSocket.connected = true;
    mocks.handlers.connect();
    mocks.fakeSocket.emit.mockClear();

    storage.set("admin_token", "admin-jwt-reconnected");
    mocks.fakeSocket.connected = false;
    mocks.handlers.disconnect("transport close");

    const options = mocks.io.mock.calls[0][1];
    const authCallback = vi.fn();
    options.auth(authCallback);
    expect(authCallback).toHaveBeenLastCalledWith({ token: "admin-jwt-reconnected" });

    mocks.handlers.connect();
    expect(mocks.fakeSocket.emit).toHaveBeenCalledTimes(1);
    expect(mocks.fakeSocket.emit).toHaveBeenCalledWith("join_admin", "admin-1");
  });

  it("stops restoring the admin room after leaving it", () => {
    socketModule.joinAdminRoom("admin-1");
    mocks.fakeSocket.connected = true;
    mocks.handlers.connect();
    mocks.fakeSocket.emit.mockClear();

    socketModule.leaveAdminRoom();
    mocks.handlers.connect();

    expect(mocks.fakeSocket.emit).not.toHaveBeenCalledWith("join_admin", "admin-1");
  });
});
