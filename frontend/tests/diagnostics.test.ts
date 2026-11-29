import { afterEach, beforeEach, expect, it, vi } from "vitest";

const key = "danmaku-diagnostics-v1";
let storage: Map<string, string>;

beforeEach(() => {
  vi.resetModules();
  storage = new Map();
  vi.stubGlobal("localStorage", {
    getItem: (name: string) => storage.get(name) ?? null,
    setItem: (name: string, value: string) => storage.set(name, value),
    removeItem: (name: string) => storage.delete(name),
  });
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

it("redacts offline records before storage and sends them after a reload", async () => {
  const original = await import("../src/api/diagnostics");
  const fault = new Error("offline; API_KEY%3Dsynthetic-private-browser-value");
  fault.stack = `${fault.message}\n    at poll (http://localhost/assets/app.js?token=stack-secret:5:10)`;
  original.report("network", "health", fault);
  original.report("network", "health", fault);
  original.report("decode", "api", new SyntaxError("raw payload must not persist"));
  original.report("network", "health", new DOMException("cancelled", "AbortError"));
  const pending = storage.get(key)!;
  expect(pending).not.toMatch(/synthetic-private-browser-value|stack-secret|raw payload must not persist/);
  expect(JSON.parse(pending)).toHaveLength(2);
  expect(JSON.parse(pending)[0]).toMatchObject({ stack: "poll app.js:5:10", capture: "network" });

  vi.resetModules();
  const resumed = await import("../src/api/diagnostics");
  const send = vi.fn().mockResolvedValue(new Response(null, { status: 204 }));
  vi.stubGlobal("fetch", send);
  resumed.setDiagnosticSession("fake-csrf");
  await resumed.flushDiagnostics();
  expect(send.mock.calls[0][0]).toBe("/api/v1/diagnostics/browser");
  expect(send.mock.calls[0][1].headers["X-CSRF-Token"]).toBe("fake-csrf");
  expect(send.mock.calls[0][1].body).not.toContain("fake-csrf");
  expect(storage.has(key)).toBe(false);
});

it("preserves original errors, backs off failed reports, and waits for acknowledgement", async () => {
  vi.useFakeTimers();
  const diagnostics = await import("../src/api/diagnostics");
  const fault = new TypeError("synthetic network failure");
  const send = vi.fn().mockRejectedValueOnce(fault).mockRejectedValueOnce(new Error("report disconnected"))
    .mockResolvedValue(new Response(null, { status: 204 }));
  vi.stubGlobal("fetch", send);
  await expect(diagnostics.diagnosticFetch("api", "/api/v1/test")).rejects.toBe(fault);
  diagnostics.setDiagnosticSession("fake-csrf");
  await diagnostics.flushDiagnostics();
  await diagnostics.flushDiagnostics();
  expect(send).toHaveBeenCalledTimes(2);
  expect(JSON.parse(storage.get(key)!)).toHaveLength(1);
  vi.advanceTimersByTime(1000);
  await diagnostics.flushDiagnostics();
  expect(send).toHaveBeenCalledTimes(3);
  expect(storage.has(key)).toBe(false);
});

it("queues in memory when storage is unavailable", async () => {
  vi.stubGlobal("localStorage", {
    getItem() { throw new Error("storage unavailable"); },
    setItem() { throw new Error("storage unavailable"); },
    removeItem() { throw new Error("storage unavailable"); },
  });
  const diagnostics = await import("../src/api/diagnostics");
  const send = vi.fn().mockResolvedValue(new Response(null, { status: 204 }));
  vi.stubGlobal("fetch", send);
  diagnostics.report("sse", "task_events");
  diagnostics.setDiagnosticSession("fake-csrf");
  await diagnostics.flushDiagnostics();
  expect(JSON.parse(send.mock.calls[0][1].body).events[0]).toMatchObject({ capture: "sse" });
});

it("bounds the offline queue and discards expired events", async () => {
  vi.useFakeTimers();
  const diagnostics = await import("../src/api/diagnostics");
  for (let index = 0; index < 60; index++) {
    diagnostics.report("network", "api", new Error(`fault ${index}`));
    vi.advanceTimersByTime(1);
  }
  const queue = JSON.parse(storage.get(key)!);
  expect(queue).toHaveLength(50);
  expect(queue[0].message).toBe("fault 10");
  const send = vi.fn();
  vi.stubGlobal("fetch", send);
  diagnostics.setDiagnosticSession("fake-csrf");
  vi.advanceTimersByTime(24 * 60 * 60 * 1000);
  await diagnostics.flushDiagnostics();
  expect(send).not.toHaveBeenCalled();
  expect(storage.has(key)).toBe(false);
});

it("replays a CSRF-rejected diagnostics batch with the synchronized token", async () => {
  const diagnostics = await import("../src/api/diagnostics");
  const { setCsrfSession } = await import("../src/api/localCsrf");
  const send = vi.fn()
    .mockResolvedValueOnce(Response.json({ error: { code: "csrf_rejected" } }, { status: 403 }))
    .mockResolvedValueOnce(Response.json({ csrf_token: "current-csrf" }))
    .mockResolvedValueOnce(new Response(null, { status: 204 }));
  vi.stubGlobal("fetch", send);
  diagnostics.setDiagnosticSession("stale-csrf");
  setCsrfSession("stale-csrf", diagnostics.setDiagnosticSession);
  diagnostics.report("sse", "task_events");
  await diagnostics.flushDiagnostics();
  expect(send.mock.calls.map(([url]) => url)).toEqual([
    "/api/v1/diagnostics/browser", "/api/v1/session", "/api/v1/diagnostics/browser",
  ]);
  expect(send.mock.calls[2][1].headers.get("X-CSRF-Token")).toBe("current-csrf");
  expect(send.mock.calls[2][1].body).toBe(send.mock.calls[0][1].body);
  expect(storage.has(key)).toBe(false);
});
