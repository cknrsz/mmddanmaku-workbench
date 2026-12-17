import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, expect, it, vi } from "vitest";
import {
  beginDesktopWindowDrag, closeDesktopWindow, getDesktopWindowState, minimizeDesktopWindow,
  onDesktopBridgeReady, onDesktopWindowStateChange, setDesktopWindowTheme, startDesktopDragGesture,
  toggleDesktopMaximize,
} from "../src/desktopWindow";
import { WorkbenchTopBar, type WorkbenchTopBarProps } from "../src/features/WorkbenchTopBar";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const topBarProps: WorkbenchTopBarProps = {
  session: true,
  interruptedSends: 0,
  resumingSends: false,
  onResumeSends: () => undefined,
  onOpenPresets: () => undefined,
  onOpenSettings: () => undefined,
  onLogin: () => undefined,
  onLogout: () => undefined,
  darkTheme: true,
  activeYukkuri: null,
  yukkuriAvatarWidth: 58.8,
  onToggleTheme: () => undefined,
  windowMaximized: false,
  onMinimize: () => undefined,
  onToggleMaximize: () => undefined,
  onBeginDrag: () => undefined,
  onClose: () => undefined,
};

function fakeBrowserWindow() {
  return new EventTarget() as EventTarget & {
    pywebview?: { api?: Record<string, unknown> };
  };
}

it("calls the safe desktop bridge without a browser-mode query flag", async () => {
  const api = {
    minimize_window: vi.fn(async () => undefined),
    toggle_maximize: vi.fn(async () => true),
    begin_window_drag: vi.fn(async () => undefined),
    close_window: vi.fn(async () => undefined),
    get_window_state: vi.fn(async () => ({ maximized: true })),
    set_theme: vi.fn(async (_dark: boolean) => undefined),
  };
  const browser = fakeBrowserWindow();
  browser.pywebview = { api };
  vi.stubGlobal("window", browser);

  expect(await minimizeDesktopWindow()).toBe(true);
  expect(await toggleDesktopMaximize()).toBe(true);
  expect(await beginDesktopWindowDrag()).toBe(true);
  expect(await setDesktopWindowTheme(true)).toBe(true);
  expect(await getDesktopWindowState()).toEqual({ maximized: true });
  expect(await closeDesktopWindow()).toBe(true);
  expect(api.minimize_window).toHaveBeenCalledOnce();
  expect(api.toggle_maximize).toHaveBeenCalledOnce();
  expect(api.begin_window_drag).toHaveBeenCalledOnce();
  expect(api.set_theme).toHaveBeenCalledWith(true);
  expect(api.close_window).toHaveBeenCalledOnce();

});

it("waits for pywebviewready before syncing desktop-only state", () => {
  const browser = fakeBrowserWindow();
  browser.pywebview = { api: {} };
  vi.stubGlobal("window", browser);
  const ready = vi.fn();
  const stop = onDesktopBridgeReady(ready);
  expect(ready).not.toHaveBeenCalled();

  browser.pywebview.api = { get_window_state: vi.fn(async () => ({ maximized: false })) };
  browser.dispatchEvent(new Event("pywebviewready"));
  expect(ready).toHaveBeenCalledOnce();
  stop();

  browser.dispatchEvent(new Event("pywebviewready"));
  expect(ready).toHaveBeenCalledOnce();
});

it("forwards maximize and restore events from the native window", () => {
  const browser = fakeBrowserWindow();
  vi.stubGlobal("window", browser);
  const listener = vi.fn();
  const stop = onDesktopWindowStateChange(listener);
  const event = new Event("danmaku:window-state");
  Object.defineProperty(event, "detail", { value: { maximized: true } });
  browser.dispatchEvent(event);
  expect(listener).toHaveBeenCalledWith({ maximized: true });
  stop();

  browser.dispatchEvent(event);
  expect(listener).toHaveBeenCalledOnce();
});

it("starts a native window drag only after left-button movement passes the threshold", () => {
  const browser = fakeBrowserWindow();
  vi.stubGlobal("window", browser);
  const stopPropagation = vi.fn();
  const onBeginDrag = vi.fn();
  const stop = startDesktopDragGesture(
    { button: 0, screenX: 100, screenY: 100, stopPropagation },
    onBeginDrag,
  );
  expect(stopPropagation).toHaveBeenCalledOnce();

  const move = (x: number, y: number, buttons = 1) => {
    const event = new Event("mousemove");
    Object.defineProperties(event, {
      screenX: { value: x },
      screenY: { value: y },
      buttons: { value: buttons },
    });
    browser.dispatchEvent(event);
  };
  move(102, 102);
  expect(onBeginDrag).not.toHaveBeenCalled();
  move(106, 100);
  expect(onBeginDrag).toHaveBeenCalledOnce();
  stop();

  const rightClickStop = vi.fn();
  startDesktopDragGesture(
    { button: 2, screenX: 100, screenY: 100, stopPropagation: rightClickStop },
    onBeginDrag,
  );
  expect(rightClickStop).toHaveBeenCalledOnce();
  move(140, 140);
  expect(onBeginDrag).toHaveBeenCalledOnce();
});

it("does not start a drag when the click is released before moving far enough", () => {
  const browser = fakeBrowserWindow();
  vi.stubGlobal("window", browser);
  const onBeginDrag = vi.fn();
  startDesktopDragGesture(
    { button: 0, screenX: 100, screenY: 100, stopPropagation: vi.fn() },
    onBeginDrag,
  );
  const move = (x: number, y: number, buttons = 1) => {
    const event = new Event("mousemove");
    Object.defineProperties(event, {
      screenX: { value: x },
      screenY: { value: y },
      buttons: { value: buttons },
    });
    browser.dispatchEvent(event);
  };
  move(102, 102);
  browser.dispatchEvent(new Event("mouseup"));
  move(140, 140);
  expect(onBeginDrag).not.toHaveBeenCalled();
});

it("renders the integrated desktop title bar with draggable space and window controls", () => {
  const html = renderToStaticMarkup(<WorkbenchTopBar {...topBarProps}
    sendStatus={{ network: "网络未连接", speed: "发送速度 1.0 条/小时" }} />);
  const networkIndex = html.indexOf("网络未连接");
  const speedIndex = html.indexOf("发送速度 1.0 条/小时");
  const actionsIndex = html.indexOf("data-window-actions=\"true\"");
  const controlsIndex = html.indexOf("data-window-controls=\"true\"");

  expect(html).toContain("h-[44px]");
  expect(html).toContain("pywebview-drag-region");
  expect(html).toMatch(/data-window-drag-region="true"[^>]*><\/div>/);
  expect(html).toContain("data-window-actions=\"true\"");
  expect(html).toContain("aria-label=\"最小化\"");
  expect(html).toContain("aria-label=\"最大化\"");
  expect(html).toContain("aria-label=\"关闭\"");
  expect(html).toContain("w-[46px]");
  expect(html).toContain("flex h-full shrink-0 select-none items-stretch");
  expect(html).toContain('data-window-controls-slot="true"');
  expect(html).toContain("hover:bg-white/10");
  expect(html).toContain("hover:bg-[#C42B1C] hover:text-white");
  expect(html).toContain("top:calc(100% + 1px)");
  expect(html).toContain("calc(92px - 1.5rem)");
  expect(html).toContain("height:115px");
  expect(html).toContain("clip-path:inset(0 -100vmax -100vmax -100vmax)");
  expect(html).not.toContain("clip-path:inset(0 -200px -500px -200px)");
  expect(html).not.toContain("后端已连接");
  expect(html).toContain("select-none");
  expect(html).toContain("LLM分析预设");
  expect(html).not.toContain("pointer-events-none absolute top-full mt-2");
  expect(networkIndex).toBeGreaterThan(-1);
  expect(speedIndex).toBeGreaterThan(networkIndex);
  expect(actionsIndex).toBeGreaterThan(speedIndex);
  expect(controlsIndex).toBeGreaterThan(speedIndex);
});

it("switches the maximize icon and light-theme hover color", () => {
  const html = renderToStaticMarkup(<WorkbenchTopBar {...topBarProps}
    darkTheme={false} windowMaximized />);
  expect(html).toContain("aria-label=\"还原\"");
  expect(html).not.toContain("aria-label=\"最大化\"");
  expect(html).toContain("hover:bg-black/5");
  expect(html).not.toContain("hover:bg-white/10");
});
