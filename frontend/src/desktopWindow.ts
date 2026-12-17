export type DesktopWindowState = {
  maximized: boolean;
};

type DesktopWindowBridgeApi = {
  open_external?: (url: string) => Promise<boolean>;
  minimize_window?: () => Promise<void>;
  toggle_maximize?: () => Promise<boolean>;
  begin_window_drag?: () => Promise<void>;
  close_window?: () => Promise<void>;
  get_window_state?: () => Promise<DesktopWindowState>;
  set_theme?: (dark: boolean) => Promise<void>;
};

declare global {
  interface Window {
    pywebview?: {
      api?: DesktopWindowBridgeApi;
      platform?: string;
    };
  }
}

const WINDOW_STATE_EVENT = "danmaku:window-state";
const DRAG_THRESHOLD_PX = 5;

function currentWindow(): Window | undefined {
  return typeof window === "undefined" ? undefined : window;
}

function desktopApi(): DesktopWindowBridgeApi | undefined {
  return currentWindow()?.pywebview?.api;
}

export async function minimizeDesktopWindow(): Promise<boolean> {
  const call = desktopApi()?.minimize_window;
  if (!call) return false;
  try {
    await call();
    return true;
  } catch {
    return false;
  }
}

export async function toggleDesktopMaximize(): Promise<boolean | undefined> {
  const call = desktopApi()?.toggle_maximize;
  if (!call) return undefined;
  try {
    const maximized = await call();
    return typeof maximized === "boolean" ? maximized : undefined;
  } catch {
    return undefined;
  }
}

export async function beginDesktopWindowDrag(): Promise<boolean> {
  const call = desktopApi()?.begin_window_drag;
  if (!call) return false;
  try {
    await call();
    return true;
  } catch {
    return false;
  }
}

export function startDesktopDragGesture(
  start: { button: number; screenX: number; screenY: number; stopPropagation: () => void },
  onBeginDrag: () => void,
): () => void {
  start.stopPropagation();
  if (start.button !== 0) return () => undefined;
  const browser = currentWindow();
  if (!browser) return () => undefined;
  const target = browser;
  let finished = false;

  function finish() {
    if (finished) return;
    finished = true;
    target.removeEventListener("mousemove", onMouseMove);
    target.removeEventListener("mouseup", finish);
    target.removeEventListener("blur", finish);
  }

  function onMouseMove(event: MouseEvent) {
    if (!(event.buttons & 1)) {
      finish();
      return;
    }
    if (Math.hypot(event.screenX - start.screenX, event.screenY - start.screenY) < DRAG_THRESHOLD_PX) return;
    finish();
    onBeginDrag();
  }

  target.addEventListener("mousemove", onMouseMove);
  target.addEventListener("mouseup", finish);
  target.addEventListener("blur", finish);
  return finish;
}

export async function closeDesktopWindow(): Promise<boolean> {
  const call = desktopApi()?.close_window;
  if (!call) return false;
  try {
    await call();
    return true;
  } catch {
    return false;
  }
}

export async function getDesktopWindowState(): Promise<DesktopWindowState | undefined> {
  const call = desktopApi()?.get_window_state;
  if (!call) return undefined;
  try {
    const state = await call();
    return typeof state?.maximized === "boolean" ? { maximized: state.maximized } : undefined;
  } catch {
    return undefined;
  }
}

export async function setDesktopWindowTheme(dark: boolean): Promise<boolean> {
  const call = desktopApi()?.set_theme;
  if (!call) return false;
  try {
    await call(dark);
    return true;
  } catch {
    return false;
  }
}

export function onDesktopWindowStateChange(
  listener: (state: DesktopWindowState) => void,
): () => void {
  const browser = currentWindow();
  if (!browser) return () => undefined;
  const handle = (event: Event) => {
    const detail = (event as CustomEvent<{ maximized?: unknown }>).detail;
    if (typeof detail?.maximized === "boolean") {
      listener({ maximized: detail.maximized });
    }
  };
  browser.addEventListener(WINDOW_STATE_EVENT, handle);
  return () => browser.removeEventListener(WINDOW_STATE_EVENT, handle);
}

export function onDesktopBridgeReady(listener: () => void): () => void {
  const browser = currentWindow();
  if (!browser) return () => undefined;
  const hasApi = () => {
    const api = browser.pywebview?.api;
    return !!api && Object.keys(api).length > 0;
  };
  if (hasApi()) {
    listener();
    return () => undefined;
  }
  browser.addEventListener("pywebviewready", listener);
  return () => browser.removeEventListener("pywebviewready", listener);
}
