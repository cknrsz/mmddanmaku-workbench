import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { setCsrfSession } from "../src/api/localCsrf";
import { createTask, getBilibiliLogin, setProjectCompletion } from "../src/api/workbench";

const rejection = (code = "csrf_rejected", status = 403) =>
  Response.json({ error: { code, message: "Synthetic rejection" } }, { status });
const csrf = (init?: RequestInit) => new Headers(init?.headers).get("X-CSRF-Token");
const adopt = vi.fn<(token: string) => void>();

beforeEach(() => {
  adopt.mockClear();
  setCsrfSession("old", adopt);
});

afterEach(() => {
  setCsrfSession();
  vi.unstubAllGlobals();
});

it("shares a read of the current session and replays each rejected write once", async () => {
  const issue = vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith("/session")) return Response.json({ csrf_token: "new" });
    return csrf(init) === "old" ? rejection() : Response.json({});
  });
  vi.stubGlobal("fetch", issue);
  await Promise.all([
    setProjectCompletion("synthetic-a", true, "old"),
    setProjectCompletion("synthetic-b", false, "old"),
  ]);

  const reads = issue.mock.calls.filter(([url]) => url.endsWith("/session"));
  expect(reads).toHaveLength(1);
  expect(reads[0][1]?.method ?? "GET").toBe("GET");
  expect(adopt).toHaveBeenCalledExactlyOnceWith("new");
  for (const [id, completed] of [["synthetic-a", true], ["synthetic-b", false]]) {
    const writes = issue.mock.calls.filter(([url]) => url.includes(String(id)));
    expect(writes.map(([, init]) => [csrf(init), init?.method, init?.body])).toEqual([
      ["old", "PATCH", JSON.stringify({ completed })],
      ["new", "PATCH", JSON.stringify({ completed })],
    ]);
  }
});

it.each([["origin_rejected", 403], ["session_required", 401]])(
  "leaves %s on the original error path",
  async (code, status) => {
    const issue = vi.fn().mockResolvedValue(rejection(code, status));
    vi.stubGlobal("fetch", issue);
    await expect(setProjectCompletion("synthetic", true, "old")).rejects.toMatchObject({ code, status });
    expect(issue).toHaveBeenCalledTimes(1);
    expect(adopt).not.toHaveBeenCalled();
  },
);

it("preserves the initial rejection if the session read fails", async () => {
  const issue = vi.fn().mockResolvedValueOnce(rejection())
    .mockResolvedValueOnce(rejection("session_required", 401));
  vi.stubGlobal("fetch", issue);
  await expect(setProjectCompletion("synthetic", true, "old")).rejects.toMatchObject({ code: "csrf_rejected" });
  expect(issue).toHaveBeenCalledTimes(2);
  expect(adopt).not.toHaveBeenCalled();
});

it("preserves the idempotency key and request body on replay", async () => {
  const issue = vi.fn().mockResolvedValueOnce(rejection())
    .mockResolvedValueOnce(Response.json({ csrf_token: "new" }))
    .mockResolvedValueOnce(Response.json({}));
  vi.stubGlobal("fetch", issue);
  await createTask("synthetic", "original-key", "old");
  const [, before] = issue.mock.calls[0];
  const [, after] = issue.mock.calls[2];
  expect(issue.mock.calls[2][0]).toBe(issue.mock.calls[0][0]);
  expect(after.method).toBe(before.method);
  expect(after.body).toBe(before.body);
  expect(after.headers.get("Idempotency-Key")).toBe("original-key");
  expect(csrf(after)).toBe("new");
});

it("stops after one replay even when the replay also fails CSRF validation", async () => {
  const issue = vi.fn().mockResolvedValueOnce(rejection())
    .mockResolvedValueOnce(Response.json({ csrf_token: "new" }))
    .mockResolvedValueOnce(rejection());
  vi.stubGlobal("fetch", issue);
  await expect(setProjectCompletion("synthetic", true, "old")).rejects.toMatchObject({ code: "csrf_rejected" });
  expect(issue).toHaveBeenCalledTimes(3);
});

it("preserves cancellation while allowing the shared session read to finish", async () => {
  const controller = new AbortController();
  const issue = vi.fn().mockResolvedValueOnce(rejection()).mockImplementationOnce(async () => {
    controller.abort();
    return Response.json({ csrf_token: "new" });
  });
  vi.stubGlobal("fetch", issue);
  await expect(getBilibiliLogin("old", controller.signal)).rejects.toMatchObject({ name: "AbortError" });
  expect(issue).toHaveBeenCalledTimes(2);
  expect(adopt).toHaveBeenCalledWith("new");
});

it("does not replay a request with an unknown network result", async () => {
  const issue = vi.fn().mockRejectedValue(new TypeError("Synthetic network error"));
  vi.stubGlobal("fetch", issue);
  await expect(setProjectCompletion("synthetic", true, "old")).rejects.toThrow("Synthetic network error");
  expect(issue).toHaveBeenCalledTimes(1);
});
