import { afterEach, expect, it, vi } from "vitest";
import { watchPortablePage } from "../src/api/portablePage";

afterEach(() => vi.unstubAllGlobals());

it("warns only during active delivery and reconnects on returning to the page", () => {
  const browser = new EventTarget();
  const connections: FakeConnection[] = [];
  class FakeConnection {
    onmessage?: (message: { data: string }) => void;
    close = vi.fn();
    constructor(url: string) {
      expect(url).toBe("/api/v1/portable/page");
      connections.push(this);
    }
  }
  vi.stubGlobal("window", browser);
  vi.stubGlobal("EventSource", FakeConnection);

  const depart = () => browser.dispatchEvent(new Event("beforeunload", { cancelable: true }));
  const dispose = watchPortablePage();
  expect(depart()).toBe(true);
  connections[0].onmessage?.({ data: "true" });
  expect(depart()).toBe(false);
  expect(connections[0].close).not.toHaveBeenCalled();
  connections[0].onmessage?.({ data: "false" });
  expect(depart()).toBe(true);

  browser.dispatchEvent(new Event("pagehide"));
  expect(connections[0].close).toHaveBeenCalledOnce();
  browser.dispatchEvent(new Event("pageshow"));
  browser.dispatchEvent(new Event("pageshow"));
  expect(connections).toHaveLength(2);
  connections[1].onmessage?.({ data: "true" });
  dispose();
  expect(connections[1].close).toHaveBeenCalledOnce();
  expect(depart()).toBe(true);
});
