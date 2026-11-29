import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { poll } from "../src/poll";

beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal("window", globalThis);
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it("starts immediately and waits for the request before scheduling the next one", async () => {
  let finish!: () => void;
  const first = new Promise<void>((resolve) => { finish = resolve; });
  const refresh = vi.fn<(signal: AbortSignal) => Promise<void>>().mockResolvedValue()
    .mockReturnValueOnce(first);
  const stop = poll(refresh, 3000);
  expect(refresh).toHaveBeenCalledTimes(1);
  await vi.advanceTimersByTimeAsync(6000);
  expect(refresh).toHaveBeenCalledTimes(1);

  finish();
  await vi.advanceTimersByTimeAsync(2999);
  expect(refresh).toHaveBeenCalledTimes(1);
  await vi.advanceTimersByTimeAsync(1);
  expect(refresh).toHaveBeenCalledTimes(2);

  stop();
  expect(refresh.mock.calls[0][0].aborted).toBe(true);
  await vi.advanceTimersByTimeAsync(3000);
  expect(refresh).toHaveBeenCalledTimes(2);
});

it("aborts an in-flight request and never schedules another after it resolves", async () => {
  let finish!: () => void;
  const refresh = vi.fn((_signal: AbortSignal) => new Promise<void>((resolve) => { finish = resolve; }));
  const stop = poll(refresh, 1000);
  const [[signal]] = refresh.mock.calls;
  stop();
  expect(signal.aborted).toBe(true);
  finish();
  await vi.advanceTimersByTimeAsync(1000);
  expect(refresh).toHaveBeenCalledTimes(1);
});
