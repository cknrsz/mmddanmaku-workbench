import json
import ctypes
from ctypes import wintypes
from pathlib import Path
from threading import Event, Thread, get_ident
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from danmaku import desktop_window
from danmaku.desktop_window import (
    DesktopWindowApi, DesktopWindowHost, DesktopWindowToken, DisplayBounds, ExternalLinksApi, WindowGeometry,
    WindowGeometryStore, fit_window_geometry,
)


class FakeEvent:
    def __init__(self):
        self.handlers = []

    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self

    def fire(self, *args):
        results = [handler(*args) for handler in list(self.handlers)]
        return any(result is False for result in results)


class FakeEvents:
    def __init__(self):
        for name in ("before_show", "shown", "loaded", "closing", "closed", "moved", "resized",
                     "minimized", "maximized", "restored"):
            setattr(self, name, FakeEvent())


class FakeCookie:
    def __init__(self, name, value, domain, path):
        self.Name = name
        self.Value = value
        self.Domain = domain
        self.Path = path
        self.IsHttpOnly = False
        self.IsSecure = True
        self.SameSite = None


class FakeCookieManager:
    def __init__(self):
        self.cookies = {}
        self.operations = []

    def CreateCookie(self, name, value, domain, path):
        return FakeCookie(name, value, domain, path)

    def AddOrUpdateCookie(self, cookie):
        self.cookies[(cookie.Name, cookie.Domain, cookie.Path)] = cookie
        self.operations.append(("add", cookie.Name))

    def DeleteCookie(self, cookie):
        self.cookies.pop((cookie.Name, cookie.Domain, cookie.Path), None)
        self.operations.append(("delete", cookie.Name))


class FakeNative:
    InvokeRequired = False

    def __init__(self):
        self.cookie_manager = FakeCookieManager()
        self.browser = SimpleNamespace(webview=SimpleNamespace(
            CoreWebView2=SimpleNamespace(CookieManager=self.cookie_manager),
        ))

    def Invoke(self, delegate):
        return delegate()


@pytest.fixture(autouse=True)
def cookie_same_site(monkeypatch):
    monkeypatch.setattr(desktop_window, "_cookie_same_site_strict", lambda: "Strict")


class FakeWindow:
    def __init__(self, title, options, events_to_fire):
        self.title = title
        self.options = options
        self.events = FakeEvents()
        self.width = options["width"]
        self.height = options["height"]
        self.x = options["x"]
        self.y = options["y"]
        self.loaded_urls = []
        self.cookie_present_at_first_load = False
        self.scripts = []
        self.destroyed = Event()
        self.active = Event()
        self.show_calls = 0
        self.restore_calls = 0
        self.minimize_calls = 0
        self.maximize_calls = 0
        self.native = FakeNative()
        self.window_state = "maximized" if options.get("maximized") else "normal"
        self._events_to_fire = events_to_fire
        self.script_event = Event()

    def load_url(self, url):
        if not self.loaded_urls:
            manager = getattr(getattr(self.native, "browser", None), "webview", None)
            core = getattr(manager, "CoreWebView2", None)
            cookies = getattr(getattr(core, "CookieManager", None), "cookies", {})
            self.cookie_present_at_first_load = bool(cookies)
        self.loaded_urls.append(url)
        self.events.loaded.fire()

    def evaluate_js(self, script):
        self.scripts.append(script)
        self.script_event.set()
        return True

    def get_current_url(self):
        return self.loaded_urls[-1] if self.loaded_urls else None

    def destroy(self):
        if self.events.closing.fire():
            return
        self.events.closed.fire()
        self.destroyed.set()

    def show(self):
        self.show_calls += 1
        self.active.set()

    def restore(self):
        self.restore_calls += 1
        previous = self.window_state
        self.window_state = "normal"
        if previous in {"maximized", "minimized"}:
            self.events.restored.fire()
        self.active.set()

    def minimize(self):
        self.minimize_calls += 1
        self.window_state = "minimized"
        self.events.minimized.fire()

    def maximize(self):
        self.maximize_calls += 1
        self.window_state = "maximized"
        self.events.maximized.fire()


class FakeWebView:
    def __init__(self, *, fail_create=False, fail_start=False, renderer="edgechromium",
                 after_start=None):
        self.settings = {
            "ALLOW_DOWNLOADS": False,
            "OPEN_EXTERNAL_LINKS_IN_BROWSER": True,
            "ALLOW_FILE_URLS": True,
            "WEBVIEW2_RUNTIME_PATH": None,
        }
        self.screens = [SimpleNamespace(x=0, y=0, width=1920, height=1080)]
        self.renderer = renderer
        self.fail_create = fail_create
        self.fail_start = fail_start
        self.after_start = after_start
        self.window = None
        self.create_options = None
        self.start_options = None

    def create_window(self, title, **options):
        if self.fail_create:
            raise RuntimeError("WebView2 unavailable")
        self.window = FakeWindow(title, options, self)
        self.create_options = options
        return self.window

    def start(self, func=None, args=(), **options):
        self.start_options = options
        if self.fail_start:
            raise RuntimeError("WebView2 initialization failed")
        self.window.events.before_show.fire()
        self.window.events.shown.fire()
        self.window.events.loaded.fire()
        if func is not None:
            func(*args)
        if self.after_start is not None:
            self.after_start(self.window, self)


def run_host(tmp_path, fake, *, active=False, confirm=lambda _window: True, icon=None, after=None):
    stops = []
    host = DesktopWindowHost(tmp_path, webview_module=fake, confirm_close=confirm, icon=icon)
    if after is not None:
        fake.after_start = lambda window, _webview: after(host, window)
    result = host.run(
        ready_once=lambda: "http://127.0.0.1:8123/",
        is_active_delivery=lambda: active,
        stop_backend=lambda: stops.append("stop"),
    )
    return host, result, stops


def test_idle_window_close_stops_backend_without_confirmation(tmp_path):
    icon = tmp_path / "icon.ico"
    icon.write_bytes(b"synthetic-icon")
    fake = FakeWebView()
    confirmations = []

    def after(host, window):
        window.x, window.y = 140, 90
        window.width, window.height = 1366, 768
        window.events.moved.fire(140, 90)
        window.events.resized.fire(1366, 768)
        installed = window.native.cookie_manager.cookies[
            (desktop_window.WINDOW_COOKIE_NAME, desktop_window.WINDOW_COOKIE_DOMAIN, "/")
        ]
        assert installed.Value == host.window_token.value
        assert installed.IsHttpOnly is True
        assert installed.IsSecure is False
        assert installed.SameSite == "Strict"
        assert window.events.closing.fire() is False

    _, result, stops = run_host(
        tmp_path, fake, confirm=lambda window: confirmations.append(window) or False,
        icon=icon, after=after,
    )

    assert result.ready
    assert stops == ["stop"]
    assert confirmations == []
    assert fake.settings["ALLOW_DOWNLOADS"] is True
    assert fake.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] is True
    assert fake.settings["ALLOW_FILE_URLS"] is False
    assert fake.window.title == "弹幕迁移工作台"
    assert fake.create_options["html"].find("正在启动本地服务") >= 0
    assert fake.create_options["frameless"] is True
    assert fake.create_options["easy_drag"] is False
    assert fake.create_options["resizable"] is True
    assert fake.create_options["maximized"] is False
    assert fake.create_options["background_color"] == "#F8FAFC"
    assert "background:#F8FAFC" in fake.create_options["html"]
    assert fake.window.loaded_urls == ["http://127.0.0.1:8123/"]
    assert fake.window.cookie_present_at_first_load is True
    cookie = fake.window.native.cookie_manager
    assert cookie.operations == [("add", desktop_window.WINDOW_COOKIE_NAME),
                                 ("delete", desktop_window.WINDOW_COOKIE_NAME)]
    assert any("open_external" in script for script in fake.window.scripts)
    assert fake.start_options["gui"] == "edgechromium"
    assert fake.start_options["private_mode"] is False
    assert Path(fake.start_options["storage_path"]) == tmp_path / "webview2"
    assert fake.start_options["icon"] == str(icon)
    saved = json.loads((tmp_path / desktop_window.STATE_FILE).read_text(encoding="utf-8"))
    assert (saved["x"], saved["y"], saved["width"], saved["height"]) == (140, 90, 1366, 768)
    assert saved["dark"] is False
    assert not (tmp_path / desktop_window.WAKE_FILE).exists()


def test_cookie_injection_and_removal_use_the_winforms_ui_thread(monkeypatch):
    class InvokingNative(FakeNative):
        InvokeRequired = True

        def __init__(self):
            super().__init__()
            self.invoked = []

        def Invoke(self, delegate):
            result = []

            def run():
                self.invoked.append(get_ident())
                result.append(delegate())

            thread = Thread(target=run)
            thread.start()
            thread.join(2)
            assert not thread.is_alive()
            return result[0] if result else None

    native = InvokingNative()
    window = SimpleNamespace(native=native)
    token = DesktopWindowToken("ab" * 32)
    monkeypatch.setattr(desktop_window, "_winforms_delegate", lambda callback: callback)
    caller = get_ident()

    desktop_window._set_window_cookie(window, token)
    assert native.cookie_manager.cookies
    desktop_window._clear_window_cookie(window, token)
    assert not native.cookie_manager.cookies
    assert native.invoked and all(identifier != caller for identifier in native.invoked)


def test_cookie_injection_failure_keeps_its_exception_for_diagnostics(tmp_path, monkeypatch):
    detail = RuntimeError("synthetic cookie failure")

    def fail(_window, _token):
        raise detail

    monkeypatch.setattr(desktop_window, "_set_window_cookie", fail)
    _, result, stops = run_host(tmp_path, FakeWebView())

    assert result.ready is False
    assert result.reason == "无法给桌面窗口设置访问凭据"
    assert result.error is detail
    assert stops == ["stop"]


def test_saved_maximized_state_is_applied_after_frameless_setup(tmp_path, monkeypatch):
    WindowGeometryStore(tmp_path).save_now(WindowGeometry(120, 90, 1000, 700, True))
    calls = []
    monkeypatch.setattr(
        desktop_window, "_maximize_native_window",
        lambda window: calls.append(window) or True,
    )
    fake = FakeWebView()

    host, result, _ = run_host(tmp_path, fake)

    assert result.ready
    assert fake.create_options["maximized"] is False
    assert calls == [fake.window]
    assert host._maximized is True


def test_before_show_prepares_native_frame_before_initial_maximize(tmp_path, monkeypatch):
    host = DesktopWindowHost(tmp_path)
    host._window = SimpleNamespace()
    host._maximized = True
    events = []
    monkeypatch.setattr(host, "_prepare_native_chrome_once", lambda: events.append("frame"))
    monkeypatch.setattr(
        desktop_window, "_maximize_native_window",
        lambda window: events.append("maximize") or True,
    )

    host._on_before_show()

    assert events == ["frame", "maximize"]


def test_window_bridge_controls_minimize_maximize_and_close(tmp_path):
    fake = FakeWebView()
    observed = []

    def after(_host, window):
        api = fake.create_options["js_api"]
        assert isinstance(api, DesktopWindowApi)
        assert isinstance(api, ExternalLinksApi)
        api.minimize_window()
        observed.append((window.minimize_calls, api.get_window_state()))
        window.restore()
        observed.append((window.restore_calls, api.get_window_state()))
        observed.append((api.toggle_maximize(), api.get_window_state(), window.maximize_calls))
        observed.append((api.toggle_maximize(), api.get_window_state(), window.restore_calls))
        api.begin_window_drag()
        api.close_window()
        assert window.destroyed.wait(2)

    _, result, stops = run_host(tmp_path, fake, after=after)

    assert result.ready
    assert observed[0] == (1, {"maximized": False})
    assert observed[1][1] == {"maximized": False}
    assert observed[2] == (True, {"maximized": True}, 1)
    assert observed[3][0] is False
    assert observed[3][1] == {"maximized": False}
    assert stops == ["stop"]


def test_theme_is_persisted_and_selects_next_startup_background(tmp_path, monkeypatch):
    dwm_calls = []
    monkeypatch.setattr(
        desktop_window, "_dwm_set_window_attribute",
        lambda hwnd, attribute, value: dwm_calls.append((hwnd, attribute, value)),
    )
    first = FakeWebView()

    def after(_host, window):
        window.native = SimpleNamespace(Handle=SimpleNamespace(ToInt64=lambda: 0x1234))
        api = first.create_options["js_api"]
        api.set_theme(True)
        api.set_theme(False)
        api.set_theme(True)

    _, result, _ = run_host(tmp_path, first, after=after)
    assert result.ready
    assert (0x1234, desktop_window.DWMWA_WINDOW_CORNER_PREFERENCE, desktop_window.DWMWCP_ROUND) in dwm_calls
    assert (0x1234, desktop_window.DWMWA_BORDER_COLOR, desktop_window.DWMWA_COLOR_NONE) in dwm_calls
    assert [value for hwnd, attribute, value in dwm_calls
            if hwnd == 0x1234 and attribute == desktop_window.DWMWA_USE_IMMERSIVE_DARK_MODE] == [1, 0, 1]
    saved = json.loads((tmp_path / desktop_window.STATE_FILE).read_text(encoding="utf-8"))
    assert saved["dark"] is True

    second = FakeWebView()
    _, result, _ = run_host(tmp_path, second)
    assert result.ready
    assert second.create_options["background_color"] == "#101826"
    assert "background:#101826" in second.create_options["html"]


def test_maximize_events_dispatch_window_state_to_frontend(tmp_path):
    fake = FakeWebView()
    scripts = []

    def after(_host, window):
        window.scripts.clear()
        window.script_event.clear()
        window.events.maximized.fire()
        assert window.script_event.wait(2)
        scripts.append(window.scripts[-1])
        window.scripts.clear()
        window.script_event.clear()
        window.events.restored.fire()
        assert window.script_event.wait(2)
        scripts.append(window.scripts[-1])

    _, result, _ = run_host(tmp_path, fake, after=after)
    assert result.ready
    assert "danmaku:window-state" in scripts[0]
    assert "maximized: true" in scripts[0]
    assert "maximized: false" in scripts[1]


def test_active_delivery_requires_confirmation_before_closing(tmp_path):
    fake = FakeWebView()
    confirmations = []
    responses = iter([False, True])
    closing_results = []

    def confirm(window):
        confirmations.append(window)
        return next(responses)

    def after(_host, window):
        closing_results.append(window.events.closing.fire())
        closing_results.append(window.events.closing.fire())

    _, result, stops = run_host(
        tmp_path, fake, active=True, confirm=confirm, after=after,
    )

    assert result.ready
    assert closing_results == [True, False]  # first attempt cancelled, second accepted
    assert len(confirmations) == 2 and confirmations[0] is fake.window
    assert stops == ["stop"]


def test_active_delivery_cancel_keeps_window_and_backend_running(tmp_path):
    fake = FakeWebView()
    closing_results = []

    def after(_host, window):
        closing_results.append(window.events.closing.fire())

    _, result, stops = run_host(
        tmp_path, fake, active=True, confirm=lambda _window: False, after=after,
    )

    assert result.ready
    assert closing_results == [True]
    assert stops == []


def test_system_shutdown_closes_window_without_confirmation(tmp_path):
    fake = FakeWebView()
    stops = []
    confirmations = []
    host = DesktopWindowHost(tmp_path, webview_module=fake, confirm_close=lambda window: confirmations.append(window) or False)

    def start(func=None, args=(), **options):
        fake.start_options = options
        fake.window.events.shown.fire()
        fake.window.events.loaded.fire()
        func(*args)
        host.request_system_exit()
        assert fake.window.destroyed.wait(2)

    fake.start = start
    result = host.run(
        ready_once=lambda: "http://127.0.0.1:8123/",
        is_active_delivery=lambda: True,
        stop_backend=lambda: stops.append("stop"),
    )

    assert result.ready
    assert stops == ["stop"]
    assert confirmations == []


@pytest.mark.parametrize("fake", [FakeWebView(fail_create=True), FakeWebView(fail_start=True)])
def test_desktop_start_failure_does_not_fall_back_to_browser(tmp_path, fake):
    _, result, stops = run_host(tmp_path, fake)
    assert result.ready is False
    assert result.reason
    assert stops == (["stop"] if fake.fail_start else [])


def test_geometry_is_clamped_to_visible_displays_and_restored(tmp_path):
    screens = [DisplayBounds(0, 0, 1920, 1080), DisplayBounds(-1280, 0, 1280, 1024)]
    default = fit_window_geometry(None, screens)
    assert default == WindowGeometry(320, 130, 1280, 820, False)

    offscreen = fit_window_geometry(WindowGeometry(5000, -400, 1200, 900, True), screens)
    assert offscreen == WindowGeometry(720, 0, 1200, 900, True)

    secondary = fit_window_geometry(WindowGeometry(-1500, 120, 1100, 700, False), screens)
    assert secondary == WindowGeometry(-1280, 120, 1100, 700, False)

    small = fit_window_geometry(WindowGeometry(100, 100, 1280, 900, False),
                                [DisplayBounds(0, 0, 1366, 768)])
    assert (small.x, small.y, small.width, small.height) == (86, 0, 1280, 768)

    store = WindowGeometryStore(tmp_path)
    store.save_now(WindowGeometry(10, 20, 1000, 700, True))
    assert store.load(screens) == WindowGeometry(10, 20, 1000, 700, True)


def test_frameless_maximize_is_fitted_to_taskbar_work_area():
    mmi = desktop_window._MINMAXINFO()
    mmi.ptMaxPosition.x = -8
    mmi.ptMaxPosition.y = -8
    mmi.ptMaxSize.x = 1936
    mmi.ptMaxSize.y = 1088
    work = wintypes.RECT(0, 0, 1920, 1040)
    bounds = wintypes.RECT(0, 0, 1920, 1080)

    desktop_window._fit_minmax_to_work_area(mmi, work, bounds)

    assert (mmi.ptMaxPosition.x, mmi.ptMaxPosition.y) == (-8, -8)
    assert (mmi.ptMaxSize.x, mmi.ptMaxSize.y) == (1936, 1056)


def test_restored_drag_position_keeps_cursor_at_same_titlebar_spot():
    left, top = desktop_window._restored_drag_position(
        1500, 20,
        maximized_client_x=0,
        maximized_client_y=0,
        maximized_client_width=2000,
        restored_left=200,
        restored_top=150,
        restored_client_origin_x=207,
        restored_client_origin_y=150,
        restored_client_width=1000,
    )

    assert (left, top) == (743, 0)


def test_maximized_drag_restores_before_following_the_cursor(monkeypatch):
    monkeypatch.setattr(desktop_window, "sleep", lambda _seconds: None)

    class FakeUser32:
        def __init__(self):
            self.restored = False
            self.events = []
            self.keys = iter([0x8000, 0x8000, 0])
            self.cursors = iter([(1500, 20), (1510, 25)])

        def IsWindow(self, _hwnd):
            return True

        def GetAsyncKeyState(self, _key):
            return next(self.keys, 0)

        def IsZoomed(self, _hwnd):
            return not self.restored

        def GetCursorPos(self, pointer):
            point = ctypes.cast(pointer, ctypes.POINTER(wintypes.POINT)).contents
            point.x, point.y = next(self.cursors, (1510, 25))
            return 1

        def GetWindowRect(self, _hwnd, pointer):
            rect = ctypes.cast(pointer, ctypes.POINTER(wintypes.RECT)).contents
            if self.restored:
                rect.left, rect.top, rect.right, rect.bottom = 200, 150, 1200, 850
            else:
                rect.left, rect.top, rect.right, rect.bottom = 0, 0, 2000, 1000
            return 1

        def GetClientRect(self, _hwnd, pointer):
            rect = ctypes.cast(pointer, ctypes.POINTER(wintypes.RECT)).contents
            width, height = (1000, 700) if self.restored else (2000, 1000)
            rect.left, rect.top, rect.right, rect.bottom = 0, 0, width, height
            return 1

        def ClientToScreen(self, _hwnd, pointer):
            point = ctypes.cast(pointer, ctypes.POINTER(wintypes.POINT)).contents
            point.x, point.y = (207, 150) if self.restored else (0, 0)
            return 1

        def ShowWindow(self, _hwnd, _command):
            return 1

        def SetWindowPos(self, _hwnd, _after, x, y, _width, _height, _flags):
            self.events.append((x, y))
            return 1

    user32 = FakeUser32()
    support = object.__new__(desktop_window._FramelessWindowSupport)
    support._user32 = user32

    def restore():
        user32.restored = True
        user32.events.append("restore")

    support.drag_window(0x1234, restore)

    assert user32.events == ["restore", (743, 0), (753, 5)]


def test_external_link_bridge_uses_system_browser_and_rejects_local_or_unsafe(monkeypatch):
    opened = []
    monkeypatch.setattr(desktop_window, "open_system_url", lambda url: opened.append(url))
    api = ExternalLinksApi(lambda: "http://127.0.0.1:8123")
    assert api.open_external("https://chatgpt.com/usage") is True
    assert api.open_external("http://127.0.0.1:8123/projects") is False
    assert api.open_external("javascript:alert(1)") is False
    assert api.open_external("file:///C:/secret.txt") is False
    assert opened == ["https://chatgpt.com/usage"]
    assert urlsplit(opened[0]).scheme == "https"


def test_webview2_runtime_version_floor():
    assert desktop_window.webview2_runtime_installed([]) is False
    assert desktop_window.webview2_runtime_installed(["85.0.622.0"]) is False
    assert desktop_window.webview2_runtime_installed(["86.0.622.0"]) is True
    assert desktop_window.webview2_runtime_installed(["143.0.3650.123"]) is True


def test_wake_server_activation_restores_existing_window(tmp_path):
    activated = Event()
    fake = FakeWebView()
    host = DesktopWindowHost(tmp_path, webview_module=fake)
    fake.after_start = lambda window, _webview: None
    host.start_wake()
    try:
        # The window is not shown yet; the request is remembered and accepted.
        assert desktop_window.wake_existing_window(tmp_path, timeout=1) is True
        result = host.run(
            ready_once=lambda: "http://127.0.0.1:8123/",
            is_active_delivery=lambda: False,
            stop_backend=lambda: None,
        )
        assert result.ready
        assert fake.window.active.wait(2)
        assert fake.window.show_calls + fake.window.restore_calls > 0
    finally:
        host.stop_wake()


def test_wake_server_rejects_bad_token_and_removes_record(tmp_path):
    server = desktop_window.WindowWakeServer(tmp_path, lambda: True)
    server.start()
    try:
        assert desktop_window.wake_existing_window(tmp_path) is True
        record = json.loads((tmp_path / desktop_window.WAKE_FILE).read_text(encoding="utf-8"))
        record["token"] = "00" * 32
        (tmp_path / desktop_window.WAKE_FILE).write_text(json.dumps(record), encoding="utf-8")
        assert desktop_window.wake_existing_window(tmp_path) is False
    finally:
        server.stop()
    assert not (tmp_path / desktop_window.WAKE_FILE).exists()
