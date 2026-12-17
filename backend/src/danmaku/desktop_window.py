"""Native Windows desktop window host for the local workbench.

The FastAPI application keeps serving the built React UI on loopback.  This
module only supplies the foreground Windows window, its persistent WebView2
profile, and the small amount of native integration that must run in the GUI
thread.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field, replace
from contextvars import copy_context
from hmac import compare_digest
import importlib
import json
import logging
import os
from pathlib import Path
import secrets
import socket
import sys
from threading import Event, Lock, Thread, Timer
from time import monotonic, sleep
from typing import Any, Callable, Sequence
from urllib.parse import urlsplit
import webbrowser

from danmaku.diagnostics import event


WINDOW_TITLE = "弹幕迁移工作台"
STATE_FILE = ".desktop-window-state.json"
WAKE_FILE = ".desktop-window-wake.json"
DEFAULT_SIZE = (1280, 820)
MIN_SIZE = (900, 600)
LIGHT_BACKGROUND = "#F8FAFC"
DARK_BACKGROUND = "#101826"
READINESS_TIMEOUT = 60.0
WAKE_MAGIC = "DANMAKU_WAKE"
WINDOW_STATE_EVENT = "danmaku:window-state"
WINDOW_COOKIE_NAME = "danmaku_window"
WINDOW_COOKIE_DOMAIN = "127.0.0.1"

DWMWA_USE_IMMERSIVE_DARK_MODE = 20
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWA_BORDER_COLOR = 34
DWMWCP_ROUND = 2
DWMWA_COLOR_NONE = 0xFFFFFFFE

GWL_STYLE = -16
WS_CAPTION = 0x00C00000
WS_SYSMENU = 0x00080000
WS_THICKFRAME = 0x00040000
WS_MINIMIZEBOX = 0x00020000
WS_MAXIMIZEBOX = 0x00010000
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_SHOWWINDOW = 0x0040
SW_RESTORE = 9
VK_LBUTTON = 0x01

WM_SIZE = 0x0005
WM_GETMINMAXINFO = 0x0024
WM_SETCURSOR = 0x0020
WM_NCCALCSIZE = 0x0083
WM_NCHITTEST = 0x0084
WM_NCLBUTTONDOWN = 0x00A1
WM_NCDESTROY = 0x0082
WM_SYSCOMMAND = 0x0112
SC_SIZE = 0xF000
HTLEFT = 10
HTRIGHT = 11
HTTOP = 12
HTTOPLEFT = 13
HTTOPRIGHT = 14
HTBOTTOM = 15
HTBOTTOMLEFT = 16
HTBOTTOMRIGHT = 17
MONITOR_DEFAULTTONEAREST = 2
SW_HIDE = 0
WS_CHILD = 0x40000000
WS_EX_LAYERED = 0x00080000
WS_EX_NOREDIRECTIONBITMAP = 0x00200000
LWA_ALPHA = 0x2
FRAMELESS_SUBCLASS_ID = 0x444D
TOP_BORDER_CLASS = "DanmakuFramelessResizeBorder"
RESIZE_CURSORS = {
    HTLEFT: 32644,  # IDC_SIZEWE
    HTRIGHT: 32644,
    HTTOP: 32645,  # IDC_SIZENS
    HTTOPLEFT: 32642,  # IDC_SIZENWSE
    HTTOPRIGHT: 32643,  # IDC_SIZENESW
    HTBOTTOM: 32645,
    HTBOTTOMLEFT: 32643,
    HTBOTTOMRIGHT: 32642,
}

@dataclass(frozen=True)
class DisplayBounds:
    x: int
    y: int
    width: int
    height: int


@dataclass(frozen=True)
class WindowGeometry:
    x: int
    y: int
    width: int
    height: int
    maximized: bool = False


@dataclass(frozen=True)
class WebView2Check:
    available: bool
    reason: str = ""


@dataclass(frozen=True)
class DesktopWindowResult:
    ready: bool
    reason: str = ""
    error: BaseException | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class DesktopWindowToken:
    """Per-process credential shared only with the native WebView2 profile."""

    value: str = field(default_factory=lambda: secrets.token_hex(32), repr=False)

    def __post_init__(self) -> None:
        if (not isinstance(self.value, str) or len(self.value) != 64
                or any(char not in "0123456789abcdef" for char in self.value)):
            raise ValueError("desktop window token must be 64 lowercase hexadecimal characters")

    def matches(self, candidate: str | None) -> bool:
        return isinstance(candidate, str) and compare_digest(self.value, candidate)

    def cookie_header(self) -> str:
        return f"{WINDOW_COOKIE_NAME}={self.value}"


def _atomic_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _winforms_delegate(callback: Callable[[], Any]) -> Any:
    from System import Action

    return Action(callback)


def _on_ui_thread(form: Any, callback: Callable[[], Any]) -> Any:
    """Run a WebView2 operation on the WinForms STA thread."""

    if not getattr(form, "InvokeRequired", False):
        return callback()
    return form.Invoke(_winforms_delegate(callback))


def _with_context(callback: Callable[..., Any]) -> Callable[..., Any]:
    """Preserve diagnostics context in threads created by pywebview."""

    captured = copy_context()

    def invoke(*args: Any, **kwargs: Any) -> Any:
        return captured.copy().run(callback, *args, **kwargs)

    return invoke


def _window_cookie_manager(window: Any) -> Any:
    native = getattr(window, "native", None)
    browser = getattr(native, "browser", None)
    webview = getattr(browser, "webview", None)
    core = getattr(webview, "CoreWebView2", None)
    if core is None:
        raise RuntimeError("WebView2 is not initialized")
    return core.CookieManager


def _cookie_same_site_strict() -> Any:
    from Microsoft.Web.WebView2.Core import CoreWebView2CookieSameSiteKind

    return CoreWebView2CookieSameSiteKind.Strict


def _set_window_cookie(window: Any, token: DesktopWindowToken) -> None:
    native = getattr(window, "native", None)
    if native is None:
        raise RuntimeError("native window is unavailable")

    def write() -> None:
        manager = _window_cookie_manager(window)
        cookie = manager.CreateCookie(WINDOW_COOKIE_NAME, token.value, WINDOW_COOKIE_DOMAIN, "/")
        cookie.IsHttpOnly = True
        cookie.IsSecure = False
        cookie.SameSite = _cookie_same_site_strict()
        manager.AddOrUpdateCookie(cookie)

    _on_ui_thread(native, write)


def _clear_window_cookie(window: Any, token: DesktopWindowToken) -> None:
    native = getattr(window, "native", None)
    if native is None:
        return

    def remove() -> None:
        manager = _window_cookie_manager(window)
        manager.DeleteCookie(manager.CreateCookie(
            WINDOW_COOKIE_NAME, token.value, WINDOW_COOKIE_DOMAIN, "/",
        ))

    _on_ui_thread(native, remove)


def _valid_int(value: object) -> bool:
    return type(value) is int


def _load_saved_state(path: Path) -> tuple[WindowGeometry | None, bool]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None, False
        dark = data.get("dark", False)
        if not isinstance(dark, bool):
            dark = False
        x, y, width, height = (data.get(key) for key in ("x", "y", "width", "height"))
        maximized = data.get("maximized", False)
        if (not all(_valid_int(value) for value in (x, y, width, height))
                or not isinstance(maximized, bool) or width <= 0 or height <= 0):
            return None, dark
        return WindowGeometry(x, y, width, height, maximized), dark
    except (OSError, ValueError, TypeError):
        return None, False


def _intersection(first: WindowGeometry, second: DisplayBounds) -> int:
    width = min(first.x + first.width, second.x + second.width) - max(first.x, second.x)
    height = min(first.y + first.height, second.y + second.height) - max(first.y, second.y)
    return max(0, width) * max(0, height)


def fit_window_geometry(
    saved: WindowGeometry | None,
    screens: Sequence[DisplayBounds],
    *,
    default_size: tuple[int, int] = DEFAULT_SIZE,
    min_size: tuple[int, int] = MIN_SIZE,
) -> WindowGeometry:
    """Keep a restored window reachable on the current display layout."""

    displays = [display for display in screens if display.width > 0 and display.height > 0]
    if not displays:
        displays = [DisplayBounds(0, 0, 1920, 1080)]
    primary = displays[0]
    min_width = min(min_size[0], primary.width)
    min_height = min(min_size[1], primary.height)

    if saved is None or saved.width <= 0 or saved.height <= 0:
        width = max(1, min(default_size[0], primary.width))
        height = max(1, min(default_size[1], primary.height))
        return WindowGeometry(
            primary.x + (primary.width - width) // 2,
            primary.y + (primary.height - height) // 2,
            width,
            height,
            False,
        )

    intersected = [(display, _intersection(saved, display)) for display in displays]
    display = max(intersected, key=lambda pair: pair[1])[0] if any(area for _, area in intersected) else primary
    width = max(1, min(max(saved.width, min(min_size[0], display.width)), display.width))
    height = max(1, min(max(saved.height, min(min_size[1], display.height)), display.height))
    x = min(max(saved.x, display.x), display.x + display.width - width)
    y = min(max(saved.y, display.y), display.y + display.height - height)
    return WindowGeometry(x, y, width, height, saved.maximized)


class WindowGeometryStore:
    """Debounced persistence for window bounds, maximized state and theme."""

    def __init__(self, data_dir: Path):
        self.path = data_dir / STATE_FILE
        self._lock = Lock()
        self._timer: Timer | None = None
        self._geometry: WindowGeometry | None = None
        self._dark = False

    def load(self, screens: Sequence[DisplayBounds]) -> WindowGeometry:
        saved, dark = _load_saved_state(self.path)
        geometry = fit_window_geometry(saved, screens)
        with self._lock:
            self._geometry = geometry
            self._dark = dark
        return geometry

    @property
    def dark(self) -> bool:
        with self._lock:
            return self._dark

    def set_dark(self, dark: bool) -> None:
        with self._lock:
            self._dark = bool(dark)
            if self._geometry is not None:
                self._write_locked()

    def remember(self, geometry: WindowGeometry) -> None:
        with self._lock:
            self._geometry = geometry
            if self._timer is not None:
                self._timer.cancel()
            timer = Timer(0.75, self._persist)
            timer.daemon = True
            timer.name = "desktop-window-state"
            self._timer = timer
            timer.start()

    def save_now(self, geometry: WindowGeometry) -> None:
        with self._lock:
            self._geometry = geometry
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self._write_locked()

    def flush(self) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            if self._geometry is not None:
                self._write_locked()

    def _persist(self) -> None:
        with self._lock:
            self._timer = None
            if self._geometry is not None:
                self._write_locked()

    def _write_locked(self) -> None:
        geometry = self._geometry
        if geometry is None:
            return
        try:
            _atomic_json(self.path, {
                "version": 1,
                "x": geometry.x,
                "y": geometry.y,
                "width": geometry.width,
                "height": geometry.height,
                "maximized": geometry.maximized,
                "dark": self._dark,
            })
        except OSError as exc:
            event("launcher", "window_state_save_failed", logging.WARNING, error=exc)


_WEBVIEW2_CLIENTS = {
    "runtime": "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}",
    "beta": "{2CD8A007-E189-409D-A2C8-9AF4EF3C72AA}",
    "dev": "{0D50BFEC-CD6A-4F9A-964C-C7416E3ACB10}",
    "canary": "{65C35B14-6C1D-4122-AC46-7148CC9D6497}",
}
MIN_WEBVIEW2_VERSION = (86, 0, 622, 0)


def _version_tuple(value: str) -> tuple[int, ...]:
    try:
        return tuple(int(part) for part in value.split(".") if part)
    except ValueError:
        return ()


def _runtime_versions_from_registry() -> tuple[str, ...]:
    if sys.platform != "win32":
        return ()
    try:
        import winreg
    except ImportError:
        return ()
    versions: set[str] = set()
    views = (0, getattr(winreg, "KEY_WOW64_64KEY", 0), getattr(winreg, "KEY_WOW64_32KEY", 0))
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for client in _WEBVIEW2_CLIENTS.values():
            paths = (
                rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{client}",
                rf"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{client}",
            )
            for path in paths:
                for view in views:
                    try:
                        with winreg.OpenKey(root, path, 0, winreg.KEY_READ | view) as key:
                            version, _ = winreg.QueryValueEx(key, "pv")
                        if isinstance(version, str) and version:
                            versions.add(version)
                    except OSError:
                        continue
    return tuple(sorted(versions))


def webview2_runtime_installed(versions: Sequence[str] | None = None) -> bool:
    values = _runtime_versions_from_registry() if versions is None else versions
    return any(_version_tuple(version) >= MIN_WEBVIEW2_VERSION for version in values)


def check_desktop_components() -> WebView2Check:
    """Verify the Python and native WebView2 assemblies shipped with the app."""

    if sys.platform != "win32":
        return WebView2Check(False, "桌面窗口仅支持 Windows")
    try:
        import clr  # noqa: F401
        import webview  # noqa: F401
        import webview.platforms.edgechromium  # noqa: F401
    except Exception as exc:
        event("launcher", "desktop_components_unavailable", logging.WARNING, error=exc)
        return WebView2Check(False, "缺少 pywebview、pythonnet 或 WebView2 组件")
    return WebView2Check(True)


def check_webview2(*, versions: Sequence[str] | None = None) -> WebView2Check:
    """Check that the Edge Chromium backend can be created on this machine."""

    components = check_desktop_components()
    if not components.available:
        return components
    try:
        import webview

        custom_runtime = webview.settings.get("WEBVIEW2_RUNTIME_PATH")
    except Exception:
        custom_runtime = None
    if isinstance(custom_runtime, str) and custom_runtime and Path(custom_runtime).is_dir():
        return WebView2Check(True)
    if webview2_runtime_installed(versions):
        return WebView2Check(True)
    return WebView2Check(False, "未检测到 Microsoft Edge WebView2 Runtime")


def open_system_url(url: str) -> None:
    """Open a validated external HTTP(S) URL with the user's default browser."""

    parts = urlsplit(url)
    if (parts.scheme not in {"http", "https"} or not parts.netloc or len(url) > 8192
            or any(ord(char) < 32 for char in url)):
        raise ValueError("unsupported external URL")
    try:
        if sys.platform == "win32":
            os.startfile(url)
            return
    except OSError:
        pass
    if not webbrowser.open(url):
        raise OSError("no default browser is available")


def application_icon_path() -> Path | None:
    try:
        from importlib.resources import files

        candidate = Path(str(files("danmaku").joinpath("assets", "workbench.ico")))
        if candidate.is_file():
            return candidate
    except (ImportError, OSError, TypeError, ValueError):
        pass
    candidate = Path(__file__).resolve().with_name("workbench.ico")
    return candidate if candidate.is_file() else None


def _read_wake_record(data_dir: Path) -> tuple[int, str, int] | None:
    try:
        data = json.loads((data_dir / WAKE_FILE).read_text(encoding="utf-8"))
        port, token, pid = data.get("port"), data.get("token"), data.get("pid")
        if (type(port) is not int or not 1 <= port <= 65535 or not isinstance(token, str)
                or len(token) != 64 or any(char not in "0123456789abcdef" for char in token)
                or type(pid) is not int or pid <= 0):
            return None
        return port, token, pid
    except (OSError, ValueError, TypeError, AttributeError):
        return None


class WindowWakeServer:
    """Loopback-only activation endpoint for this instance's desktop window."""

    def __init__(self, data_dir: Path, activate: Callable[[], bool]):
        self.data_dir = data_dir
        self.activate = activate
        self._stop = Event()
        self._sock: socket.socket | None = None
        self._thread: Thread | None = None
        self._port: int | None = None
        self._token = secrets.token_hex(32)

    def start(self) -> None:
        if self._sock is not None:
            return
        self.data_dir.mkdir(parents=True, exist_ok=True)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind(("127.0.0.1", 0))
            sock.listen(4)
            sock.settimeout(0.2)
        except OSError:
            sock.close()
            raise
        self._sock = sock
        self._port = sock.getsockname()[1]
        _atomic_json(self.data_dir / WAKE_FILE, {
            "version": 1,
            "port": self._port,
            "token": self._token,
            "pid": os.getpid(),
        })
        self._thread = Thread(target=self._serve, name="desktop-window-wake", daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                connection, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with connection:
                try:
                    connection.settimeout(1.0)
                    received = bytearray()
                    while len(received) < 512 and not received.endswith(b"\n"):
                        chunk = connection.recv(256)
                        if not chunk:
                            break
                        received.extend(chunk)
                    fields = received.decode("ascii", "ignore").strip().split()
                    valid = (len(fields) == 2 and fields[0] == WAKE_MAGIC
                             and compare_digest(fields[1], self._token))
                    if valid:
                        response = b"OK\n" if self.activate() else b"BUSY\n"
                    else:
                        response = b"NO\n"
                    connection.sendall(response)
                except OSError:
                    continue

    def stop(self) -> None:
        self._stop.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._thread is not None:
            self._thread.join(2)
            self._thread = None
        record = _read_wake_record(self.data_dir)
        if record is not None and record[0] == self._port:
            try:
                (self.data_dir / WAKE_FILE).unlink(missing_ok=True)
            except OSError:
                pass


def wake_existing_window(data_dir: Path, timeout: float = 1.5) -> bool:
    """Ask an existing native window to restore and come to the foreground."""

    record = _read_wake_record(data_dir)
    if record is None:
        return False
    port, token, pid = record
    if sys.platform == "win32":
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
            user32.AllowSetForegroundWindow.restype = wintypes.BOOL
            user32.AllowSetForegroundWindow(pid)
        except Exception:
            pass
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as connection:
            connection.settimeout(timeout)
            connection.sendall(f"{WAKE_MAGIC} {token}\n".encode("ascii"))
            reply = bytearray()
            while len(reply) < 16:
                chunk = connection.recv(16 - len(reply))
                if not chunk:
                    break
                reply.extend(chunk)
                if reply.endswith(b"\n"):
                    break
        return bytes(reply).strip() == b"OK"
    except OSError:
        return False


def _screens_from_webview(webview: Any) -> list[DisplayBounds]:
    raw = webview.screens
    result = []
    for screen in raw or ():
        try:
            bounds = DisplayBounds(int(screen.x), int(screen.y), int(screen.width), int(screen.height))
        except (AttributeError, TypeError, ValueError):
            continue
        if bounds.width > 0 and bounds.height > 0:
            result.append(bounds)
    return result


class ExternalLinksApi:
    """Tiny pywebview JS bridge used for same-window external links."""

    def __init__(self, local_origin: Callable[[], str | None]):
        self._local_origin = local_origin

    def open_external(self, url: str) -> bool:
        if not isinstance(url, str):
            return False
        parts = urlsplit(url)
        if (parts.scheme not in {"http", "https"} or not parts.netloc or len(url) > 8192
                or any(ord(char) < 32 for char in url)):
            return False
        local = self._local_origin()
        if local and f"{parts.scheme}://{parts.netloc}".casefold() == local.casefold():
            return False
        try:
            open_system_url(url)
            event("launcher", "external_link_opened", logging.INFO, host=parts.hostname)
            return True
        except (OSError, ValueError) as exc:
            event("launcher", "external_link_failed", logging.WARNING, error=exc, host=parts.hostname)
            return False


class DesktopWindowApi(ExternalLinksApi):
    """JS bridge for external links and the custom frameless title bar."""

    def __init__(self, local_origin: Callable[[], str | None], host: "DesktopWindowHost"):
        super().__init__(local_origin)
        self._host = host

    def minimize_window(self) -> None:
        self._host.minimize_window()

    def toggle_maximize(self) -> bool:
        return self._host.toggle_maximize()

    def begin_window_drag(self) -> None:
        self._host.begin_window_drag()

    def close_window(self) -> None:
        self._host.close_window()

    def get_window_state(self) -> dict[str, bool]:
        return self._host.get_window_state()

    def set_theme(self, dark: bool) -> None:
        if isinstance(dark, bool):
            self._host.set_theme(dark)


_EXTERNAL_LINK_GUARD = r"""
(() => {
  if (window.__danmakuExternalLinkGuard) return;
  window.__danmakuExternalLinkGuard = true;
  const handle = (event) => {
    const target = event.target;
    if (!(target instanceof Element)) return;
    const anchor = target.closest('a[href]');
    if (!anchor) return;
    let url;
    try { url = new URL(anchor.href, location.href); } catch (_) { return; }
    if (!/^https?:$/.test(url.protocol) || url.origin === location.origin) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    if (window.pywebview?.api?.open_external) window.pywebview.api.open_external(url.href);
  };
  document.addEventListener('click', handle, true);
  document.addEventListener('auxclick', handle, true);
})();
"""

_LOADING_HTML_TEMPLATE = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
html,body{height:100%;margin:0}body{display:grid;place-items:center;background:__BACKGROUND__;color:__TEXT__;
font-family:"Microsoft YaHei UI","Segoe UI",sans-serif}.card{text-align:center}h1{font-size:24px;margin:0 0 12px}
p{color:__MUTED__;margin:0}.bar{width:220px;height:4px;border-radius:99px;background:__TRACK__;margin:28px auto 0;overflow:hidden}
.bar::after{content:"";display:block;width:42%;height:100%;border-radius:inherit;background:__ACCENT__;animation:slide 1.2s ease-in-out infinite}
@keyframes slide{0%{transform:translateX(-110%)}100%{transform:translateX(340%)}}
</style></head><body><main class="card"><h1>弹幕迁移工作台</h1><p>正在启动本地服务并加载界面…</p>
<div class="bar" aria-hidden="true"></div></main></body></html>"""


def _loading_html(dark: bool) -> str:
    return (_LOADING_HTML_TEMPLATE
            .replace("__BACKGROUND__", DARK_BACKGROUND if dark else LIGHT_BACKGROUND)
            .replace("__TEXT__", "#eef3fb" if dark else "#1f2937")
            .replace("__MUTED__", "#b4c4da" if dark else "#667085")
            .replace("__TRACK__", "#28364b" if dark else "#dbe4f0")
            .replace("__ACCENT__", "#9daeff" if dark else "#3975e8"))


def _native_hwnd(window: Any) -> int:
    native = getattr(window, "native", None)
    handle = getattr(native, "Handle", None)
    if handle is None:
        return 0
    try:
        return int(handle.ToInt64())
    except (AttributeError, TypeError, ValueError):
        try:
            return int(handle)
        except (TypeError, ValueError):
            return 0


class _NCCALCSIZE_PARAMS(ctypes.Structure):
    _fields_ = [("rgrc", wintypes.RECT * 3), ("lppos", ctypes.c_void_p)]


class _MINMAXINFO(ctypes.Structure):
    _fields_ = [
        ("ptReserved", wintypes.POINT),
        ("ptMaxSize", wintypes.POINT),
        ("ptMaxPosition", wintypes.POINT),
        ("ptMinTrackSize", wintypes.POINT),
        ("ptMaxTrackSize", wintypes.POINT),
    ]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


def _fit_minmax_to_work_area(mmi: _MINMAXINFO, work: wintypes.RECT, bounds: wintypes.RECT) -> None:
    """Keep a frameless maximized window on the monitor work area, excluding the taskbar."""

    border_x, border_y = -mmi.ptMaxPosition.x, -mmi.ptMaxPosition.y
    mmi.ptMaxPosition.x = work.left - bounds.left - border_x
    mmi.ptMaxPosition.y = work.top - bounds.top - border_y
    mmi.ptMaxSize.x = work.right - work.left + 2 * border_x
    mmi.ptMaxSize.y = work.bottom - work.top + 2 * border_y


def _restored_drag_position(
    cursor_x: int,
    cursor_y: int,
    *,
    maximized_client_x: int,
    maximized_client_y: int,
    maximized_client_width: int,
    restored_left: int,
    restored_top: int,
    restored_client_origin_x: int,
    restored_client_origin_y: int,
    restored_client_width: int,
) -> tuple[int, int]:
    """Map a cursor on a maximized title bar to the restored window origin."""

    if maximized_client_width <= 0 or restored_client_width <= 0:
        return restored_left, restored_top
    horizontal_ratio = min(max(
        (cursor_x - maximized_client_x) / maximized_client_width, 0.0,
    ), 1.0)
    cursor_offset_y = cursor_y - maximized_client_y
    target_client_x = cursor_x - horizontal_ratio * restored_client_width
    target_client_y = cursor_y - cursor_offset_y
    left = round(target_client_x - (restored_client_origin_x - restored_left))
    top = round(target_client_y - (restored_client_origin_y - restored_top))
    return left, top


class _FramelessWindowSupport:
    """Restore resizing, snapping and taskbar-safe maximizing for pywebview frameless forms.

    pywebview 6.2.1 implements ``frameless=True`` by switching the WinForms form to
    ``FormBorderStyle.None``. That drops ``WS_THICKFRAME`` and lets a maximized window cover
    the taskbar. The window keeps its native resize frame here while the caption is removed;
    a small layered child window handles the top resize strip that the WebView2 surface would
    otherwise receive as page input.
    """

    def __init__(self):
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        comctl32 = ctypes.WinDLL("comctl32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._user32 = user32
        self._comctl32 = comctl32
        self._kernel32 = kernel32

        SubclassProc = ctypes.WINFUNCTYPE(
            ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM,
            wintypes.LPARAM, ctypes.c_size_t, ctypes.c_size_t,
        )
        WndProc = ctypes.WINFUNCTYPE(
            ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
        )

        class WNDCLASSW(ctypes.Structure):
            _fields_ = [
                ("style", wintypes.UINT),
                ("lpfnWndProc", WndProc),
                ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE),
                ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE),
                ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR),
            ]

        self._WNDCLASSW = WNDCLASSW
        self._subclass_proc = SubclassProc(self._window_proc)
        self._top_proc = WndProc(self._top_window_proc)
        self._top_class_registered = False

        user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.GetWindowLongW.restype = ctypes.c_long
        user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
        user32.SetWindowLongW.restype = ctypes.c_long
        user32.SetWindowPos.argtypes = [
            wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, wintypes.UINT,
        ]
        user32.SetWindowPos.restype = wintypes.BOOL
        user32.IsZoomed.argtypes = [wintypes.HWND]
        user32.IsZoomed.restype = wintypes.BOOL
        user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user32.GetClientRect.restype = wintypes.BOOL
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user32.GetWindowRect.restype = wintypes.BOOL
        user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
        user32.ClientToScreen.restype = wintypes.BOOL
        user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
        user32.GetCursorPos.restype = wintypes.BOOL
        user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        user32.GetAsyncKeyState.restype = wintypes.SHORT
        user32.IsWindow.argtypes = [wintypes.HWND]
        user32.IsWindow.restype = wintypes.BOOL
        user32.GetDpiForWindow.argtypes = [wintypes.HWND]
        user32.GetDpiForWindow.restype = wintypes.UINT
        self._adjust_for_dpi = getattr(user32, "AdjustWindowRectExForDpi", None)
        if self._adjust_for_dpi is not None:
            self._adjust_for_dpi.argtypes = [
                ctypes.POINTER(wintypes.RECT), wintypes.DWORD, wintypes.BOOL,
                wintypes.DWORD, wintypes.UINT,
            ]
            self._adjust_for_dpi.restype = wintypes.BOOL
        user32.AdjustWindowRectEx.argtypes = [
            ctypes.POINTER(wintypes.RECT), wintypes.DWORD, wintypes.BOOL, wintypes.DWORD,
        ]
        user32.AdjustWindowRectEx.restype = wintypes.BOOL
        user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        user32.MonitorFromWindow.restype = wintypes.HANDLE
        user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        user32.GetMonitorInfoW.restype = wintypes.BOOL
        user32.LoadCursorW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
        user32.LoadCursorW.restype = wintypes.HANDLE
        user32.SetCursor.argtypes = [wintypes.HANDLE]
        user32.SetCursor.restype = wintypes.HANDLE
        user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
        user32.RegisterClassW.restype = wintypes.ATOM
        user32.CreateWindowExW.argtypes = [
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND,
            wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
        ]
        user32.CreateWindowExW.restype = wintypes.HWND
        user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.DefWindowProcW.restype = ctypes.c_ssize_t
        user32.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR]
        user32.FindWindowExW.restype = wintypes.HWND
        user32.GetParent.argtypes = [wintypes.HWND]
        user32.GetParent.restype = wintypes.HWND
        user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.SendMessageW.restype = ctypes.c_ssize_t
        user32.SetLayeredWindowAttributes.argtypes = [
            wintypes.HWND, wintypes.COLORREF, wintypes.BYTE, wintypes.DWORD,
        ]
        user32.SetLayeredWindowAttributes.restype = wintypes.BOOL
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.ShowWindow.restype = wintypes.BOOL

        comctl32.SetWindowSubclass.argtypes = [
            wintypes.HWND, SubclassProc, ctypes.c_size_t, ctypes.c_size_t,
        ]
        comctl32.SetWindowSubclass.restype = wintypes.BOOL
        comctl32.RemoveWindowSubclass.argtypes = [wintypes.HWND, SubclassProc, ctypes.c_size_t]
        comctl32.RemoveWindowSubclass.restype = wintypes.BOOL
        comctl32.DefSubclassProc.argtypes = [
            wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
        ]
        comctl32.DefSubclassProc.restype = ctypes.c_ssize_t

        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE

    def _resize_border_width(self, hwnd: int) -> int:
        rect = wintypes.RECT()
        try:
            if self._adjust_for_dpi is not None:
                dpi = self._user32.GetDpiForWindow(hwnd) or 96
                ok = self._adjust_for_dpi(ctypes.byref(rect), WS_THICKFRAME, False, 0, dpi)
            else:
                ok = self._user32.AdjustWindowRectEx(ctypes.byref(rect), WS_THICKFRAME, False, 0)
            if ok and rect.left < 0:
                return -rect.left
        except Exception:
            pass
        return 8

    def _resize_border_hit_test(self, hwnd: int, lparam: int) -> int | None:
        x = ctypes.c_short(lparam & 0xFFFF).value
        y = ctypes.c_short((lparam >> 16) & 0xFFFF).value
        rect = wintypes.RECT()
        if not self._user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
        border = self._resize_border_width(hwnd)
        left = x < rect.left + border
        right = x >= rect.right - border
        if y < rect.top + border:
            return HTTOPLEFT if left else HTTOPRIGHT if right else HTTOP
        if y >= rect.bottom - border:
            return HTBOTTOMLEFT if left else HTBOTTOMRIGHT if right else HTBOTTOM
        if left:
            return HTLEFT
        if right:
            return HTRIGHT
        return None

    def _update_top_border(self, hwnd: int) -> None:
        child = self._user32.FindWindowExW(hwnd, None, TOP_BORDER_CLASS, None)
        if not child:
            return
        style = self._user32.GetWindowLongW(hwnd, GWL_STYLE)
        if not style & WS_THICKFRAME or self._user32.IsZoomed(hwnd):
            self._user32.ShowWindow(child, SW_HIDE)
            return
        client = wintypes.RECT()
        if not self._user32.GetClientRect(hwnd, ctypes.byref(client)):
            return
        self._user32.SetWindowPos(
            child, None, 0, 0, client.right, self._resize_border_width(hwnd),
            SWP_NOACTIVATE | SWP_SHOWWINDOW,
        )

    def _create_top_border(self, hwnd: int) -> None:
        if self._user32.FindWindowExW(hwnd, None, TOP_BORDER_CLASS, None):
            return
        instance = self._kernel32.GetModuleHandleW(None)
        if not self._top_class_registered:
            window_class = self._WNDCLASSW()
            window_class.lpfnWndProc = self._top_proc
            window_class.hInstance = instance
            window_class.lpszClassName = TOP_BORDER_CLASS
            self._top_class_registered = bool(
                self._user32.RegisterClassW(ctypes.byref(window_class))
            )
        child = self._user32.CreateWindowExW(
            WS_EX_LAYERED | WS_EX_NOREDIRECTIONBITMAP,
            TOP_BORDER_CLASS,
            None,
            WS_CHILD,
            0, 0, 0, 0,
            hwnd,
            None,
            instance,
            None,
        )
        if child:
            self._user32.SetLayeredWindowAttributes(child, 0, 255, LWA_ALPHA)

    def _fit_maximized_bounds(self, hwnd: int, lparam: int) -> None:
        info = _MONITORINFO()
        info.cbSize = ctypes.sizeof(_MONITORINFO)
        monitor = self._user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
        if monitor and self._user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
            mmi = _MINMAXINFO.from_address(lparam)
            _fit_minmax_to_work_area(mmi, info.rcWork, info.rcMonitor)

    def _cursor_position(self) -> tuple[int, int] | None:
        point = wintypes.POINT()
        if not self._user32.GetCursorPos(ctypes.byref(point)):
            return None
        return int(point.x), int(point.y)

    def _window_metrics(self, hwnd: int) -> tuple[wintypes.RECT, wintypes.RECT, wintypes.POINT] | None:
        rect = wintypes.RECT()
        client = wintypes.RECT()
        origin = wintypes.POINT()
        if (not self._user32.GetWindowRect(hwnd, ctypes.byref(rect))
                or not self._user32.GetClientRect(hwnd, ctypes.byref(client))
                or not self._user32.ClientToScreen(hwnd, ctypes.byref(origin))):
            return None
        return rect, client, origin

    def drag_window(
        self,
        hwnd: int,
        restore_window: Callable[[], None] | None = None,
        *,
        should_continue: Callable[[], bool] | None = None,
    ) -> None:
        """Move the window with the cursor, restoring a maximized window at the drag threshold."""

        if not self._user32.IsWindow(hwnd):
            return
        pressed = lambda: bool(self._user32.GetAsyncKeyState(VK_LBUTTON) & 0x8000)
        if not pressed():
            return
        start = self._cursor_position()
        if start is None:
            return

        maximized = bool(self._user32.IsZoomed(hwnd))
        maximized_metrics = self._window_metrics(hwnd) if maximized else None
        if maximized:
            if restore_window is not None:
                try:
                    restore_window()
                except Exception:
                    pass
            if self._user32.IsZoomed(hwnd):
                self._user32.ShowWindow(hwnd, SW_RESTORE)
            restored_metrics = self._window_metrics(hwnd)
            if maximized_metrics is not None and restored_metrics is not None:
                _, max_client, max_origin = maximized_metrics
                restored_rect, restored_client, restored_origin = restored_metrics
                target_left, target_top = _restored_drag_position(
                    start[0], start[1],
                    maximized_client_x=max_origin.x,
                    maximized_client_y=max_origin.y,
                    maximized_client_width=max_client.right,
                    restored_left=restored_rect.left,
                    restored_top=restored_rect.top,
                    restored_client_origin_x=restored_origin.x,
                    restored_client_origin_y=restored_origin.y,
                    restored_client_width=restored_client.right,
                )
            else:
                restored_rect = wintypes.RECT()
                if not self._user32.GetWindowRect(hwnd, ctypes.byref(restored_rect)):
                    return
                target_left, target_top = restored_rect.left, restored_rect.top
            anchor_left, anchor_top = target_left, target_top
        else:
            rect = wintypes.RECT()
            if not self._user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                return
            anchor_left, anchor_top = rect.left, rect.top

        self._user32.SetWindowPos(
            hwnd, None, anchor_left, anchor_top, 0, 0,
            SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE,
        )
        last_position = (anchor_left, anchor_top)
        while pressed():
            if should_continue is not None and not should_continue():
                break
            if not self._user32.IsWindow(hwnd):
                break
            cursor = self._cursor_position()
            if cursor is None:
                break
            position = (
                anchor_left + cursor[0] - start[0],
                anchor_top + cursor[1] - start[1],
            )
            if position != last_position:
                self._user32.SetWindowPos(
                    hwnd, None, position[0], position[1], 0, 0,
                    SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE,
                )
                last_position = position
            sleep(0.008)

    def _window_proc(self, hwnd, msg, wparam, lparam, subclass_id, _ref_data):
        try:
            if msg == WM_NCCALCSIZE and wparam:
                params = _NCCALCSIZE_PARAMS.from_address(lparam)
                top = params.rgrc[0].top
                result = self._comctl32.DefSubclassProc(hwnd, msg, wparam, lparam)
                if not self._user32.IsZoomed(hwnd):
                    params.rgrc[0].top = top
                return result
            if msg == WM_SIZE:
                result = self._comctl32.DefSubclassProc(hwnd, msg, wparam, lparam)
                self._update_top_border(hwnd)
                return result
            if msg == WM_GETMINMAXINFO:
                result = self._comctl32.DefSubclassProc(hwnd, msg, wparam, lparam)
                self._fit_maximized_bounds(hwnd, lparam)
                return result
            if msg == WM_NCDESTROY:
                self._comctl32.RemoveWindowSubclass(hwnd, self._subclass_proc, subclass_id)
            return self._comctl32.DefSubclassProc(hwnd, msg, wparam, lparam)
        except Exception:
            try:
                return self._comctl32.DefSubclassProc(hwnd, msg, wparam, lparam)
            except Exception:
                return 0

    def _top_window_proc(self, hwnd, msg, wparam, lparam):
        try:
            if msg == WM_NCHITTEST:
                parent = self._user32.GetParent(hwnd)
                return self._resize_border_hit_test(parent, lparam) or HTTOP
            if msg == WM_SETCURSOR:
                cursor = RESIZE_CURSORS.get(lparam & 0xFFFF)
                if cursor is not None:
                    self._user32.SetCursor(self._user32.LoadCursorW(None, cursor))
                    return 1
            if msg == WM_NCLBUTTONDOWN and wparam in RESIZE_CURSORS:
                parent = self._user32.GetParent(hwnd)
                self._user32.SendMessageW(
                    parent, WM_SYSCOMMAND, SC_SIZE | (wparam - 9), lparam,
                )
                return 0
            return self._user32.DefWindowProcW(hwnd, msg, wparam, lparam)
        except Exception:
            try:
                return self._user32.DefWindowProcW(hwnd, msg, wparam, lparam)
            except Exception:
                return 0

    def apply(self, hwnd: int) -> None:
        style = int(self._user32.GetWindowLongW(hwnd, GWL_STYLE))
        keep = WS_SYSMENU | WS_MINIMIZEBOX | WS_MAXIMIZEBOX | WS_THICKFRAME
        new_style = (style & ~WS_CAPTION) | keep
        subclassed = bool(self._comctl32.SetWindowSubclass(
            hwnd, self._subclass_proc, FRAMELESS_SUBCLASS_ID, 0,
        ))
        if new_style != style or subclassed:
            self._user32.SetWindowLongW(hwnd, GWL_STYLE, new_style)
            self._user32.SetWindowPos(
                hwnd, None, 0, 0, 0, 0,
                SWP_FRAMECHANGED | SWP_NOACTIVATE | SWP_NOZORDER | SWP_NOMOVE | SWP_NOSIZE,
            )
        if subclassed:
            self._create_top_border(hwnd)
            self._update_top_border(hwnd)


_FRAMELESS_SUPPORT: _FramelessWindowSupport | None = None


def _apply_frameless_window_frame(hwnd: int) -> None:
    global _FRAMELESS_SUPPORT
    if not hwnd or sys.platform != "win32":
        return
    try:
        if _FRAMELESS_SUPPORT is None:
            _FRAMELESS_SUPPORT = _FramelessWindowSupport()
        _FRAMELESS_SUPPORT.apply(hwnd)
    except Exception as exc:
        event("launcher", "window_frame_setup_failed", logging.WARNING, error=exc)


def _dwm_set_window_attribute(hwnd: int, attribute: int, value: int) -> int | None:
    if not hwnd or sys.platform != "win32":
        return None
    try:
        dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        function = dwmapi.DwmSetWindowAttribute
        function.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        function.restype = ctypes.c_long
        data = ctypes.c_int(value)
        return int(function(hwnd, attribute, ctypes.byref(data), ctypes.sizeof(data)))
    except Exception:
        return None


def _set_native_dark_mode(hwnd: int, dark: bool) -> None:
    if hwnd:
        _dwm_set_window_attribute(
            hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE, 1 if dark else 0,
        )


def _apply_dwm_appearance(hwnd: int, dark: bool) -> None:
    if not hwnd:
        return
    _dwm_set_window_attribute(hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, DWMWCP_ROUND)
    _dwm_set_window_attribute(hwnd, DWMWA_BORDER_COLOR, DWMWA_COLOR_NONE)
    _set_native_dark_mode(hwnd, dark)


def _prepare_native_window(window: Any, dark: bool) -> None:
    hwnd = _native_hwnd(window)
    if not hwnd:
        return
    _apply_frameless_window_frame(hwnd)
    _apply_dwm_appearance(hwnd, dark)


def _maximize_native_window(window: Any) -> bool:
    native = getattr(window, "native", None)
    if native is None:
        return False
    try:
        from System.Windows.Forms import FormWindowState

        native.WindowState = FormWindowState.Maximized
        return True
    except Exception as exc:
        event("launcher", "window_maximize_failed", logging.WARNING, error=exc)
        return False


def _activate_native_window(window: Any) -> bool:
    hwnd = _native_hwnd(window)
    if hwnd and sys.platform == "win32":
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.IsWindow.argtypes = [wintypes.HWND]
            user32.IsWindow.restype = wintypes.BOOL
            user32.IsIconic.argtypes = [wintypes.HWND]
            user32.IsIconic.restype = wintypes.BOOL
            user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
            user32.ShowWindow.restype = wintypes.BOOL
            user32.BringWindowToTop.argtypes = [wintypes.HWND]
            user32.BringWindowToTop.restype = wintypes.BOOL
            user32.SetForegroundWindow.argtypes = [wintypes.HWND]
            user32.SetForegroundWindow.restype = wintypes.BOOL
            if not user32.IsWindow(hwnd):
                return False
            user32.ShowWindow(hwnd, 9 if user32.IsIconic(hwnd) else 5)  # SW_RESTORE / SW_SHOW
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
            return True
        except Exception:
            pass
    try:
        window.show()
        window.restore()
        return True
    except Exception:
        return False


class _TaskDialogButton(ctypes.Structure):
    _fields_ = [("button_id", ctypes.c_int), ("text", wintypes.LPCWSTR)]


class _TaskDialogConfig(ctypes.Structure):
    _fields_ = [
        ("cb_size", wintypes.UINT),
        ("parent", wintypes.HWND),
        ("instance", wintypes.HINSTANCE),
        ("flags", wintypes.UINT),
        ("window_title", wintypes.LPCWSTR),
        ("main_instruction", wintypes.LPCWSTR),
        ("content", wintypes.LPCWSTR),
        ("buttons_count", wintypes.UINT),
        ("buttons", ctypes.POINTER(_TaskDialogButton)),
        ("default_button", ctypes.c_int),
        ("radio_count", wintypes.UINT),
        ("radios", ctypes.c_void_p),
        ("verification", wintypes.LPCWSTR),
        ("expanded_information", wintypes.LPCWSTR),
        ("expanded_control", wintypes.LPCWSTR),
        ("collapsed_control", wintypes.LPCWSTR),
        ("footer_icon", wintypes.HICON),
        ("footer", wintypes.LPCWSTR),
        ("callback", ctypes.c_void_p),
        ("callback_data", ctypes.c_ssize_t),
        ("width", wintypes.UINT),
    ]


def confirm_pause_and_exit(window: Any = None) -> bool:
    """Show the native close confirmation; True means pause sending and exit."""

    title = "弹幕仍在投递"
    instruction = "关闭窗口前要暂停投递吗？"
    content = "关闭窗口会暂停发送队列，并等待已经发出的请求收到回执后退出。选择“继续投递”可保持窗口打开。"
    if sys.platform == "win32":
        try:
            buttons = (_TaskDialogButton * 2)(
                _TaskDialogButton(100, "继续投递"),
                _TaskDialogButton(101, "暂停投递并退出"),
            )
            config = _TaskDialogConfig()
            config.cb_size = ctypes.sizeof(_TaskDialogConfig)
            config.parent = _native_hwnd(window) or None
            config.flags = 0x0008 | 0x1000  # TDF_ALLOW_DIALOG_CANCELLATION | TDF_POSITION_RELATIVE_TO_WINDOW
            config.window_title = title
            config.main_instruction = instruction
            config.content = content
            config.buttons_count = 2
            config.buttons = buttons
            config.default_button = 100
            selected = ctypes.c_int(0)
            comctl32 = ctypes.WinDLL("comctl32", use_last_error=True)
            function = comctl32.TaskDialogIndirect
            function.argtypes = [ctypes.POINTER(_TaskDialogConfig), ctypes.POINTER(ctypes.c_int),
                                 ctypes.c_void_p, ctypes.c_void_p]
            function.restype = ctypes.c_long
            if function(ctypes.byref(config), ctypes.byref(selected), None, None) == 0:
                return selected.value == 101
        except Exception:
            pass
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.MessageBoxW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
            user32.MessageBoxW.restype = ctypes.c_int
            answer = user32.MessageBoxW(
                _native_hwnd(window) or None,
                "当前仍有弹幕正在投递。\n\n选择“是”：暂停投递，等待在途回执后退出。\n选择“否”：继续投递，保持窗口打开。",
                title, 0x0004 | 0x0030 | 0x000100,  # MB_YESNO | MB_ICONWARNING | MB_DEFBUTTON2
            )
            return answer == 6  # IDYES
        except Exception:
            pass
    return False


class DesktopWindowHost:
    """Run the pywebview GUI loop on the main thread for one workbench server."""

    def __init__(self, data_dir: Path, *, window_token: DesktopWindowToken | None = None,
                 icon: Path | None = None, debug: bool = False,
                 webview_module: Any = None, confirm_close: Callable[[Any], bool] | None = None,
                 screens: Callable[[Any], Sequence[DisplayBounds]] | None = None,
                 readiness_timeout: float = READINESS_TIMEOUT):
        self.data_dir = data_dir
        self.window_token = window_token if window_token is not None else DesktopWindowToken()
        self.icon = icon if icon is not None else application_icon_path()
        self.debug = debug
        self._webview = webview_module
        self._confirm_close = confirm_close or confirm_pause_and_exit
        self._screens = screens or _screens_from_webview
        self._readiness_timeout = readiness_timeout
        self._window: Any = None
        self._state: WindowGeometryStore | None = None
        self._geometry: WindowGeometry | None = None
        self._origin: str | None = None
        self._maximized = False
        self._minimized = False
        self._dark = False
        self._allow_close = False
        self._startup_failed = ""
        self._startup_error: BaseException | None = None
        self._token_ready = Event()
        self._token_error = ""
        self._token_installed = False
        self._system_exit = Event()
        self._shown = Event()
        self._loaded = Event()
        self._page_requested = Event()
        self._page_loaded = Event()
        self._prepared_hwnd = 0
        self._startup_stop = Event()
        self._wake: WindowWakeServer | None = None
        self._stop_backend: Callable[[], None] | None = None
        self._backend_stop_requested = False
        self._confirming = False
        self._closing = Event()
        self._activate_requested = Event()
        self._drag_lock = Lock()

    def _load_webview(self) -> Any:
        if self._webview is None:
            self._webview = importlib.import_module("webview")
        return self._webview

    def _remember(self, geometry: WindowGeometry) -> None:
        self._geometry = geometry
        if self._state is not None:
            self._state.remember(geometry)

    def _capture_normal_geometry(self) -> None:
        if self._window is None or self._maximized or self._minimized:
            return
        try:
            width, height = int(self._window.width), int(self._window.height)
            x, y = int(self._window.x), int(self._window.y)
        except Exception:
            return
        if width > 0 and height > 0:
            self._remember(WindowGeometry(x, y, width, height, False))

    def _save_geometry(self) -> None:
        if self._geometry is None:
            return
        geometry = replace(self._geometry, maximized=self._maximized)
        if self._state is not None:
            self._state.save_now(geometry)

    def _window_is_maximized(self) -> bool:
        hwnd = _native_hwnd(self._window)
        if hwnd and sys.platform == "win32":
            try:
                user32 = ctypes.WinDLL("user32", use_last_error=True)
                user32.IsZoomed.argtypes = [wintypes.HWND]
                user32.IsZoomed.restype = wintypes.BOOL
                return bool(user32.IsZoomed(hwnd))
            except Exception:
                pass
        return self._maximized

    def _dispatch_window_state(self, maximized: bool) -> None:
        window = self._window
        if window is None or not self._page_loaded.is_set() or self._closing.is_set():
            return
        flag = "true" if maximized else "false"
        script = (
            "window.dispatchEvent(new CustomEvent("
            f"'{WINDOW_STATE_EVENT}', {{ detail: {{ maximized: {flag} }} }}));"
        )

        def send() -> None:
            try:
                window.evaluate_js(script)
            except Exception as exc:
                event("launcher", "window_state_sync_failed", logging.WARNING, error=exc)

        Thread(target=send, name="desktop-window-state-sync", daemon=True).start()

    def minimize_window(self) -> None:
        window = self._window
        if window is None:
            return
        window.minimize()
        self._minimized = True

    def toggle_maximize(self) -> bool:
        window = self._window
        if window is None:
            return False
        if self._window_is_maximized():
            window.restore()
        else:
            window.maximize()
        self._maximized = self._window_is_maximized()
        return self._maximized

    def begin_window_drag(self) -> None:
        window = self._window
        hwnd = _native_hwnd(window)
        if (window is None or not hwnd or sys.platform != "win32" or self._closing.is_set()
                or not self._shown.is_set()):
            return
        if not self._drag_lock.acquire(blocking=False):
            return
        try:
            support = _FRAMELESS_SUPPORT
            if support is None:
                _apply_frameless_window_frame(hwnd)
                support = _FRAMELESS_SUPPORT
            if support is not None:
                support.drag_window(
                    hwnd,
                    window.restore,
                    should_continue=lambda: not self._closing.is_set(),
                )
        except Exception as exc:
            event("launcher", "window_drag_failed", logging.WARNING, error=exc)
        finally:
            self._drag_lock.release()

    def close_window(self) -> None:
        window = self._window
        if window is not None:
            window.destroy()

    def get_window_state(self) -> dict[str, bool]:
        return {"maximized": self._window_is_maximized()}

    def set_theme(self, dark: bool) -> None:
        self._dark = bool(dark)
        if self._state is not None:
            self._state.set_dark(self._dark)
        _apply_dwm_appearance(_native_hwnd(self._window), self._dark)

    def _stop_server(self) -> None:
        if self._backend_stop_requested or self._stop_backend is None:
            return
        self._backend_stop_requested = True
        try:
            self._stop_backend()
        except Exception as exc:
            event("launcher", "window_shutdown_request_failed", logging.ERROR, error=exc)

    def _on_shown(self, *_args: Any) -> None:
        self._prepare_native_chrome_once()
        if self._maximized and not self._window_is_maximized():
            _maximize_native_window(self._window)
        self._shown.set()
        if self._activate_requested.is_set() and not self._closing.is_set():
            Thread(target=self._activate_now, name="desktop-window-activate", daemon=True).start()

    def _on_before_show(self, *_args: Any) -> None:
        self._prepare_native_chrome_once()
        if self._maximized:
            _maximize_native_window(self._window)

    def _prepare_native_chrome_once(self) -> None:
        hwnd = _native_hwnd(self._window)
        if not hwnd or hwnd == self._prepared_hwnd:
            return
        _prepare_native_window(self._window, self._dark)
        self._prepared_hwnd = hwnd

    def _on_loaded(self, *_args: Any) -> None:
        if not self._token_installed:
            if self._window is None:
                return
            try:
                _set_window_cookie(self._window, self.window_token)
            except Exception as exc:
                self._startup_error = exc
                self._token_error = "无法给桌面窗口设置访问凭据"
                event("launcher", "window_token_injection_failed", logging.ERROR, error=exc)
            else:
                self._token_installed = True
            finally:
                self._token_ready.set()
            if not self._token_installed:
                return
        if not self._page_requested.is_set() or self._window is None:
            return
        try:
            current_url = self._window.get_current_url() or ""
        except Exception:
            return
        if not self._origin or not current_url.startswith(self._origin + "/"):
            return
        self._loaded.set()
        self._page_loaded.set()
        try:
            self._window.evaluate_js(_EXTERNAL_LINK_GUARD)
        except Exception as exc:
            event("launcher", "external_link_guard_failed", logging.WARNING, error=exc)

    def _on_moved(self, x: int, y: int) -> None:
        if self._geometry is None or self._maximized or self._minimized:
            return
        self._remember(replace(self._geometry, x=int(x), y=int(y)))

    def _on_resized(self, width: int, height: int) -> None:
        if self._geometry is None or self._maximized or self._minimized or width <= 0 or height <= 0:
            return
        self._remember(replace(self._geometry, width=int(width), height=int(height)))

    def _on_minimized(self, *_args: Any) -> None:
        self._minimized = True

    def _on_maximized(self, *_args: Any) -> None:
        self._maximized = True
        self._minimized = False
        if self._geometry is not None:
            self._remember(replace(self._geometry, maximized=True))
        self._dispatch_window_state(True)

    def _on_restored(self, *_args: Any) -> None:
        self._maximized = False
        self._minimized = False
        self._capture_normal_geometry()
        if self._geometry is not None:
            self._remember(replace(self._geometry, maximized=False))
        self._dispatch_window_state(False)

    def _on_closing(self) -> bool:
        self._closing.set()
        self._startup_stop.set()
        if self._allow_close or self._system_exit.is_set():
            self._finish_window_close()
            return True
        active = True
        try:
            active = bool(self._check_active_delivery())
        except Exception as exc:
            event("launcher", "active_delivery_check_failed", logging.ERROR, error=exc)
        if active and not self._confirming:
            self._confirming = True
            try:
                confirmed = bool(self._confirm_close(self._window))
            except Exception as exc:
                event("launcher", "close_confirmation_failed", logging.ERROR, error=exc)
                confirmed = False
            finally:
                self._confirming = False
            if not confirmed:
                self._closing.clear()
                self._startup_stop.clear()
                return False
        self._finish_window_close()
        return True

    def _finish_window_close(self) -> None:
        self._allow_close = True
        if self._token_installed and self._window is not None:
            try:
                _clear_window_cookie(self._window, self.window_token)
            except Exception as exc:
                event("launcher", "window_token_cleanup_failed", logging.WARNING, error=exc)
            else:
                self._token_installed = False
        self._save_geometry()
        self._stop_server()

    def _check_active_delivery(self) -> bool:
        checker = getattr(self, "_is_active_delivery", None)
        return bool(checker()) if checker is not None else False

    def request_system_exit(self) -> None:
        """Close the visible window without asking when Windows is ending the session."""

        self._system_exit.set()
        self._startup_stop.set()
        self._stop_server()
        window = self._window
        if window is not None:
            def close_window() -> None:
                if not self._shown.wait(2):
                    return
                try:
                    window.destroy()
                except Exception as exc:
                    event("launcher", "window_destroy_failed", logging.WARNING, error=exc)

            Thread(target=close_window, name="desktop-window-system-close", daemon=True).start()

    def start_wake(self) -> None:
        if self._wake is not None:
            return
        server = WindowWakeServer(self.data_dir, self.activate)
        try:
            server.start()
        except OSError as exc:
            event("launcher", "window_wake_unavailable", logging.WARNING, error=exc)
            return
        self._wake = server

    def stop_wake(self) -> None:
        if self._wake is not None:
            self._wake.stop()
            self._wake = None

    def _activate_now(self) -> bool:
        window = self._window
        return bool(window is not None and not self._closing.is_set() and _activate_native_window(window))

    def activate(self) -> bool:
        if self._closing.is_set():
            return False
        self._activate_requested.set()
        if self._shown.is_set():
            return self._activate_now()
        return True

    def _startup_worker(self, webview: Any, window: Any, ready_once: Callable[[], str | None]) -> None:
        if self._system_exit.is_set() or self._closing.is_set():
            return
        renderer = getattr(webview, "renderer", None)
        if renderer not in {None, "edgechromium"}:
            self._startup_failed = f"WebView2 后端未启用（当前为 {renderer}）"
            self._startup_error = RuntimeError(self._startup_failed)
            event("launcher", "desktop_window_backend_mismatch", logging.ERROR, renderer=renderer)
            self._allow_close = True
            try:
                window.destroy()
            except Exception:
                pass
            return
        deadline = monotonic() + self._readiness_timeout
        last_error: Exception | None = None
        while not self._system_exit.is_set() and not self._closing.is_set() and monotonic() < deadline:
            try:
                url = ready_once()
                last_error = None
            except Exception as exc:
                last_error = exc
                url = None
            if url:
                try:
                    token_deadline = monotonic() + 20
                    while (not self._token_ready.is_set() and not self._system_exit.is_set()
                           and not self._closing.is_set() and monotonic() < token_deadline):
                        self._token_ready.wait(0.2)
                    if not self._token_ready.is_set() and not self._closing.is_set() and not self._system_exit.is_set():
                        self._startup_failed = "等待 WebView2 窗口凭据注入超时"
                        self._startup_error = TimeoutError(self._startup_failed)
                        event("launcher", "window_token_injection_timeout", logging.ERROR)
                        self._allow_close = True
                        window.destroy()
                        return
                    if self._token_error:
                        self._startup_failed = self._token_error
                        self._allow_close = True
                        window.destroy()
                        return
                    self._loaded.clear()
                    self._page_requested.set()
                    window.load_url(url)
                    load_deadline = monotonic() + 20
                    while (not self._loaded.is_set() and not self._closing.is_set()
                           and not self._system_exit.is_set() and monotonic() < load_deadline):
                        self._loaded.wait(0.2)
                    if not self._loaded.is_set() and not self._closing.is_set() and not self._system_exit.is_set():
                        self._startup_failed = "桌面窗口未能加载工作台页面"
                        self._startup_error = TimeoutError(self._startup_failed)
                        event("launcher", "desktop_window_page_timeout", logging.ERROR)
                        self._allow_close = True
                        try:
                            window.destroy()
                        except Exception:
                            pass
                    return
                except Exception as exc:
                    if not self._closing.is_set():
                        self._startup_failed = "无法加载桌面窗口"
                        self._startup_error = exc
                        event("launcher", "desktop_window_load_failed", logging.ERROR, error=exc)
                        self._allow_close = True
                        try:
                            window.destroy()
                        except Exception:
                            pass
                    return
            self._startup_stop.wait(0.2)
        if not self._closing.is_set() and not self._system_exit.is_set():
            self._startup_failed = f"等待本地服务就绪失败：{last_error}" if last_error else "等待本地服务就绪超时"
            self._startup_error = last_error or TimeoutError(self._startup_failed)
            event("launcher", "desktop_window_ready_timeout", logging.ERROR,
                  error=last_error, timeout=self._readiness_timeout)
            self._allow_close = True
            try:
                window.destroy()
            except Exception:
                pass

    def run(
        self,
        *,
        ready_once: Callable[[], str | None],
        is_active_delivery: Callable[[], bool],
        stop_backend: Callable[[], None],
    ) -> DesktopWindowResult:
        """Create the native window and block the main thread until it closes."""

        self._is_active_delivery = is_active_delivery
        self._stop_backend = stop_backend
        if self._system_exit.is_set():
            return DesktopWindowResult(ready=False, reason="system shutdown")
        try:
            webview = self._load_webview()
            webview.settings["ALLOW_DOWNLOADS"] = True
            webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True
            webview.settings["ALLOW_FILE_URLS"] = False
            displays = list(self._screens(webview))
            self._state = WindowGeometryStore(self.data_dir)
            geometry = self._state.load(displays)
            self._geometry = geometry
            self._maximized = geometry.maximized
            self._dark = self._state.dark
            background = DARK_BACKGROUND if self._dark else LIGHT_BACKGROUND
            effective_min = (min(MIN_SIZE[0], max(320, displays[0].width if displays else MIN_SIZE[0])),
                             min(MIN_SIZE[1], max(240, displays[0].height if displays else MIN_SIZE[1])))
            api = DesktopWindowApi(lambda: self._origin, self)
            self._window = webview.create_window(
                WINDOW_TITLE,
                html=_loading_html(self._dark),
                js_api=api,
                width=geometry.width,
                height=geometry.height,
                x=geometry.x,
                y=geometry.y,
                minimized=False,
                # pywebview 6.2.1 applies maximized before removing the caption; maximize after
                # the frameless resize frame is installed so the client fills the work area.
                maximized=False,
                resizable=True,
                frameless=True,
                easy_drag=False,
                min_size=effective_min,
                background_color=background,
                confirm_close=False,
                text_select=True,
                zoomable=True,
            )
            if self._window is None:
                self.stop_wake()
                event("launcher", "desktop_window_create_failed", logging.ERROR, reason="无法创建桌面窗口")
                return DesktopWindowResult(False, reason="无法创建桌面窗口")
            window = self._window
            window.events.before_show += _with_context(self._on_before_show)
            window.events.shown += _with_context(self._on_shown)
            window.events.loaded += _with_context(self._on_loaded)
            window.events.closing += _with_context(self._on_closing)
            window.events.moved += _with_context(self._on_moved)
            window.events.resized += _with_context(self._on_resized)
            window.events.minimized += _with_context(self._on_minimized)
            window.events.maximized += _with_context(self._on_maximized)
            window.events.restored += _with_context(self._on_restored)
            self.start_wake()
            try:
                webview.start(
                    _with_context(self._startup_worker),
                    args=(webview, window, self._wrap_ready(ready_once)),
                    gui="edgechromium",
                    debug=self.debug,
                    private_mode=False,
                    storage_path=str(self.data_dir / "webview2"),
                    icon=str(self.icon) if self.icon is not None and self.icon.is_file() else None,
                )
            except Exception as exc:
                if not self._closing.is_set() and not self._system_exit.is_set():
                    self._startup_failed = "桌面窗口启动失败"
                    self._startup_error = exc
                    event("launcher", "desktop_window_start_failed", logging.ERROR, error=exc)
            finally:
                self._startup_stop.set()
                self.stop_wake()
                if self._token_installed and self._window is not None:
                    try:
                        _clear_window_cookie(self._window, self.window_token)
                    except Exception:
                        pass
                    else:
                        self._token_installed = False
                self._save_geometry()
                if self._state is not None:
                    self._state.flush()
            if self._startup_failed:
                self._stop_server()
                return DesktopWindowResult(False, reason=self._startup_failed, error=self._startup_error)
            if not self._allow_close and self._system_exit.is_set():
                self._stop_server()
            return DesktopWindowResult(self._page_loaded.is_set() and not self._startup_failed)
        except Exception as exc:
            event("launcher", "desktop_window_failed", logging.WARNING, error=exc)
            self.stop_wake()
            if self._system_exit.is_set() or self._closing.is_set():
                self._stop_server()
                return DesktopWindowResult(False, reason=str(exc), error=exc)
            return DesktopWindowResult(False, reason="桌面窗口启动失败", error=exc)

    def _wrap_ready(self, ready_once: Callable[[], str | None]) -> Callable[[], str | None]:
        def ready() -> str | None:
            url = ready_once()
            if url:
                self._origin = f"{urlsplit(url).scheme}://{urlsplit(url).netloc}"
            return url
        return ready
