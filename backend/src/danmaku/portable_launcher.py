"""Single desktop entry point for source checkouts and frozen releases."""

import asyncio
from contextlib import ExitStack, nullcontext
from contextvars import copy_context
import ctypes
from dataclasses import dataclass
import http.client
import json
import logging
import os
from pathlib import Path
import socket
import sys
from tempfile import NamedTemporaryFile
from threading import Event, Thread
from time import monotonic, sleep

import uvicorn

from danmaku.adapters.instance_lock import DataDirectoryBusy, data_directory_lock
from danmaku.adapters.windows_session import watch_session_end
from danmaku.application.sessions import LOCAL_OWNER_ID
from danmaku.desktop_window import (
    DesktopWindowHost, DesktopWindowToken, check_desktop_components, check_webview2,
    wake_existing_window,
)
from danmaku.diagnostics import context, current_log, event, open_log, pywebview_logging, uvicorn_logging
from danmaku.main import create_app
from danmaku.portable_lifecycle import PortableLifecycle


HOST = "127.0.0.1"
LAST_PORT = ".portable-port"
INTERNAL_HEADLESS = "headless"
INTERNAL_CHECK_RUNTIME = "check-runtime"


class LaunchError(RuntimeError):
    """A startup failure with a message suitable for the desktop dialog."""


@dataclass(frozen=True)
class RuntimePaths:
    frozen: bool
    root: Path
    ui_dir: Path
    data_dir: Path
    yukkuri_dir: Path


def resolve_runtime_paths(
    *, frozen: bool | None = None,
    executable: Path | None = None,
    bundle_root: Path | None = None,
    source_file: Path | None = None,
    source_root: Path | None = None,
    environ: dict[str, str] | None = None,
) -> RuntimePaths:
    env = os.environ if environ is None else environ
    is_frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    source = Path(__file__).resolve() if source_file is None else Path(source_file).resolve()
    if is_frozen:
        executable_path = Path(sys.executable if executable is None else executable).resolve()
        root = executable_path.parent
        bundle = Path(
            getattr(sys, "_MEIPASS", root / "_internal") if bundle_root is None else bundle_root
        ).resolve()
        ui_dir = bundle / "frontend" / "dist"
    else:
        root = (Path(source).parents[3] if source_root is None else Path(source_root)).resolve()
        ui_dir = root / "frontend" / "dist"
    configured = env.get("DANMAKU_DATA_DIR")
    if configured:
        data_dir = Path(configured).expanduser()
        if not data_dir.is_absolute():
            data_dir = root / data_dir
    else:
        data_dir = root / "data"
    data_dir = data_dir.resolve()
    yukkuri_dir = data_dir / "yukkuri" / "png" if is_frozen else root / "frontend" / "public" / "yukkuri"
    return RuntimePaths(is_frozen, root, ui_dir.resolve(), data_dir, yukkuri_dir.resolve())


def configured_backend_port(environ: dict[str, str] | None = None) -> int | None:
    env = os.environ if environ is None else environ
    raw = env.get("DANMAKU_BACKEND_PORT")
    if raw is None or raw == "":
        return None
    try:
        port = int(raw)
    except ValueError as exc:
        raise LaunchError("DANMAKU_BACKEND_PORT 必须是 1 到 65535 之间的端口号。") from exc
    if not 1 <= port <= 65535:
        raise LaunchError("DANMAKU_BACKEND_PORT 必须是 1 到 65535 之间的端口号。")
    return port


def atomic_text(path: Path, content: str) -> None:
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        handle.write(content)
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def listener(root: Path, preferred_port: int | None = None) -> socket.socket:
    if preferred_port is not None:
        candidates = (preferred_port,)
    else:
        try:
            previous = int((root / LAST_PORT).read_text(encoding="ascii"))
        except (OSError, ValueError):
            previous = 8000
        if not 1 <= previous <= 65535:
            previous = 8000
        candidates = tuple(dict.fromkeys((previous, 8000, 0)))
    for port in candidates:
        sock = socket.socket()
        try:
            if sys.platform == "win32":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind((HOST, port))
            return sock
        except OSError as exc:
            sock.close()
            if preferred_port is not None:
                raise LaunchError(f"无法监听端口 {port}，请关闭占用该端口的程序后重试。") from exc
            if port == 0:
                raise
    raise AssertionError("no loopback port attempted")


def request(port: int, route: str, headers=None) -> bytes | None:
    connection = http.client.HTTPConnection(HOST, port, timeout=1)
    try:
        connection.request("GET", route, headers=headers or {})
        response = connection.getresponse()
        if response.status == 200:
            return response.read(2_000_000)
    except (OSError, http.client.HTTPException):
        pass
    finally:
        connection.close()
    return None


def is_ready(port: int, token: DesktopWindowToken, expected_page: bytes | None = None) -> bool:
    headers = {"Cookie": token.cookie_header()}
    if request(port, "/api/v1/health", headers) != b'{"status":"ok","api_version":"v1"}':
        return False
    page = request(port, "/", headers)
    return bool(page) if expected_page is None else page == expected_page


def notify(message: str) -> None:
    if sys.platform == "win32":
        ctypes.windll.user32.MessageBoxW(None, message, "弹幕迁移工作台", 0x10)


def _write_last_port(root: Path, port: int) -> None:
    try:
        atomic_text(root / LAST_PORT, str(port))
    except OSError as exc:
        event("launcher", "preferred_port_save_failed", logging.WARNING, error=exc)


def _stop_waiting(server: uvicorn.Server, serving: Thread, lifecycle: PortableLifecycle) -> None:
    deadline = monotonic() + 22
    while serving.is_alive() and monotonic() < deadline:
        serving.join(0.5)
    if serving.is_alive():
        lifecycle.windows_exit.set()
        deadline = monotonic() + 8
        while serving.is_alive() and monotonic() < deadline:
            serving.join(0.5)


def _serve_windowed(
    root: Path, index: Path, yukkuri_dir: Path, token: DesktopWindowToken,
    preferred_port: int | None,
) -> int:
    expected_page = index.read_bytes()
    with listener(root, preferred_port) as sock:
        sock.listen(socket.SOMAXCONN)
        port = sock.getsockname()[1]
        finished = Event()
        ready = Event()
        windows_exit = Event()
        server_ref: list[uvicorn.Server | None] = [None]

        def request_exit() -> None:
            server = server_ref[0]
            if server is not None:
                server.should_exit = True

        lifecycle = PortableLifecycle(windows_exit=windows_exit, request_exit=request_exit)
        app = create_app(
            data_dir=root, static_dir=index.parent, local_ports=(port,), portable=lifecycle,
            diagnostic_log=current_log(), desktop_window_token=token, yukkuri_dir=yukkuri_dir,
        )
        server = uvicorn.Server(uvicorn.Config(
            app, host=HOST, port=port, loop="asyncio", http="h11", ws="none", lifespan="on", workers=1,
            proxy_headers=False, access_log=False, log_config=None, timeout_graceful_shutdown=5,
        ))
        server_ref[0] = server
        host = DesktopWindowHost(
            root, window_token=token, debug=os.environ.get("DANMAKU_WEBVIEW_DEBUG") == "1",
        )

        def ready_once() -> str | None:
            if finished.is_set() or not server.started:
                return None
            if is_ready(port, token, expected_page):
                ready.set()
                _write_last_port(root, port)
                return f"http://{HOST}:{port}/"
            return None

        def active_delivery() -> bool:
            tasks = getattr(app.state, "tasks", None)
            return bool(tasks is not None and tasks.has_active_delivery(LOCAL_OWNER_ID))

        serving = Thread(
            target=copy_context().run, args=(server.run, [sock]), name="portable-server", daemon=False,
        )
        result = None
        host.start_wake()
        try:
            serving.start()
            watcher = watch_session_end(
                windows_exit, finished, on_end=host.request_system_exit,
            ) if sys.platform == "win32" else nullcontext()
            with watcher:
                result = host.run(
                    ready_once=ready_once, is_active_delivery=active_delivery,
                    stop_backend=lifecycle.request_stop,
                )
                if result.reason:
                    event("launcher", "desktop_window_failed", logging.ERROR,
                          reason=result.reason, error=result.error, port=port)
                _stop_waiting(server, serving, lifecycle)
        except KeyboardInterrupt:
            lifecycle.request_stop()
            _stop_waiting(server, serving, lifecycle)
        except Exception as exc:
            event("launcher", "desktop_launcher_failed", logging.ERROR, error=exc, port=port)
            lifecycle.request_stop()
            _stop_waiting(server, serving, lifecycle)
            raise LaunchError("桌面窗口启动失败。请查看 data\\logs\\workbench.jsonl。") from exc
        finally:
            finished.set()
            host.stop_wake()
            if serving.ident is not None:
                serving.join(2)
        if result is not None and result.reason:
            if result.reason == "system shutdown":
                return 0
            raise LaunchError(result.reason)
        return 0 if result is not None and result.ready else 1


def _serve_headless(
    root: Path, index: Path, yukkuri_dir: Path, token: DesktopWindowToken,
    preferred_port: int | None,
) -> int:
    expected_page = index.read_bytes()
    with listener(root, preferred_port) as sock:
        sock.listen(socket.SOMAXCONN)
        port = sock.getsockname()[1]
        finished = Event()
        ready = Event()
        windows_exit = Event()
        server_ref: list[uvicorn.Server | None] = [None]

        def request_exit() -> None:
            server = server_ref[0]
            if server is not None:
                server.should_exit = True

        lifecycle = PortableLifecycle(
            windows_exit=windows_exit, request_exit=request_exit, allow_internal_shutdown=True,
        )
        app = create_app(
            data_dir=root, static_dir=index.parent, local_ports=(port,), portable=lifecycle,
            diagnostic_log=current_log(), desktop_window_token=token, yukkuri_dir=yukkuri_dir,
        )
        server = uvicorn.Server(uvicorn.Config(
            app, host=HOST, port=port, loop="asyncio", http="h11", ws="none", lifespan="on", workers=1,
            proxy_headers=False, access_log=False, log_config=None, timeout_graceful_shutdown=5,
        ))
        server_ref[0] = server

        def publish_ready() -> None:
            deadline = monotonic() + 120
            while not finished.is_set() and monotonic() < deadline:
                if server.started and is_ready(port, token, expected_page):
                    ready.set()
                    _write_last_port(root, port)
                    return
                finished.wait(0.2)

        readiness = Thread(target=copy_context().run, args=(publish_ready,), name="portable-readiness", daemon=True)
        try:
            watcher = watch_session_end(windows_exit, finished) if sys.platform == "win32" else nullcontext()
            with watcher:
                readiness.start()
                server.run(sockets=[sock])
        except KeyboardInterrupt:
            lifecycle.request_stop()
        finally:
            finished.set()
            if readiness.ident is not None:
                readiness.join(2)
        return 0 if ready.is_set() and server.started else 1


def launch(
    data_dir: Path, ui_dir: Path, yukkuri_dir: Path, *, frozen: bool = False,
    internal_headless: bool = False, window_token: DesktopWindowToken | None = None,
    preferred_port: int | None = None, runtime_check=None,
) -> int:
    root = data_dir.resolve()
    index = (ui_dir / "index.html").resolve()
    token = window_token if window_token is not None else DesktopWindowToken()
    if not internal_headless and wake_existing_window(root):
        event("launcher", "window_activated", logging.INFO)
        return 0
    deadline = monotonic() + (4 if internal_headless else 25)
    with ExitStack() as stack:
        while True:
            try:
                stack.enter_context(data_directory_lock(root))
                break
            except DataDirectoryBusy:
                if not internal_headless and wake_existing_window(root):
                    event("launcher", "window_activated", logging.INFO)
                    return 0
                if monotonic() >= deadline:
                    raise LaunchError("数据目录正在使用。请先关闭当前工作台，或等待它完成启动或退出。")
                sleep(0.2)
        if not index.is_file():
            if frozen:
                raise LaunchError("前端文件缺失。请重新完整解压发布包，不能只复制 EXE。")
            raise LaunchError(
                "尚未构建前端页面。\n\n请先在项目根目录执行：\n"
                "npm.cmd --prefix frontend run build\n\n完成后再次双击 launch-windows.exe。"
            )
        if not internal_headless:
            runtime = (check_webview2 if runtime_check is None else runtime_check)()
            if not runtime.available:
                reason = runtime.reason or "缺少桌面窗口组件"
                raise LaunchError(
                    f"{reason}。\n\n请先安装 Microsoft Edge WebView2 Runtime，再重新打开工作台。\n"
                    "工作台不会改用外部浏览器。"
                )
        if internal_headless:
            return _serve_headless(root, index, yukkuri_dir, token, preferred_port)
        return _serve_windowed(root, index, yukkuri_dir, token, preferred_port)


async def check_runtime() -> None:
    import sqlite3
    import ssl

    import certifi
    from bilibili_api.utils.utils import get_api
    from bilibili_api.video import Video
    from cryptography.hazmat.primitives.asymmetric import rsa

    from danmaku.adapters.bilibili import BilibiliSession
    from danmaku.adapters.https import system_tls_context

    components = check_desktop_components()
    assert components.available, components.reason

    async with BilibiliSession() as session:
        session.bind()
        assert get_api("video") and Video("BV17x411w7KC").get_aid() > 0
    with sqlite3.connect(":memory:") as connection:
        assert connection.execute("select json_valid('{}')").fetchone() == (1,)
    assert Path(certifi.where()).is_file()
    assert system_tls_context().verify_mode == ssl.CERT_REQUIRED
    assert rsa.generate_private_key(public_exponent=65537, key_size=2048).key_size == 2048


def _internal_token(mode: str) -> DesktopWindowToken | None:
    if mode != INTERNAL_HEADLESS:
        return None
    value = os.environ.get("DANMAKU_INTERNAL_WINDOW_TOKEN")
    if value is None:
        raise LaunchError("内部无界面启动缺少 DANMAKU_INTERNAL_WINDOW_TOKEN。")
    try:
        return DesktopWindowToken(value)
    except ValueError as exc:
        raise LaunchError("DANMAKU_INTERNAL_WINDOW_TOKEN 格式无效。") from exc


def _startup_message(error: Exception) -> str:
    if isinstance(error, LaunchError):
        return str(error)
    if isinstance(error, DataDirectoryBusy):
        return "数据目录正在使用。请先关闭当前工作台，或等待它完成启动或退出。"
    if isinstance(error, PermissionError):
        return "无法写入数据目录。请将程序放在当前用户可写的位置。"
    return "启动失败。请查看 data\\logs\\workbench.jsonl。"


def main() -> int:
    paths = resolve_runtime_paths()
    mode = os.environ.get("DANMAKU_INTERNAL_MODE", "").strip()
    if mode not in {"", INTERNAL_HEADLESS, INTERNAL_CHECK_RUNTIME}:
        if sys.platform == "win32":
            notify("启动失败：内部启动模式无效。")
        return 1
    with ExitStack() as stack:
        if sys.stderr is None:
            sys.stderr = stack.enter_context(open(os.devnull, "w", encoding="utf-8"))
        if sys.stdout is None:
            sys.stdout = sys.stderr
        try:
            sink = open_log(paths.data_dir)
            stack.callback(sink.close)
            stack.enter_context(context(sink))
            stack.enter_context(uvicorn_logging(sink))
            stack.enter_context(pywebview_logging(sink))
            if mode == INTERNAL_CHECK_RUNTIME:
                asyncio.run(check_runtime())
                return 0
            token = _internal_token(mode)
            result = launch(
                paths.data_dir, paths.ui_dir, paths.yukkuri_dir, frozen=paths.frozen,
                internal_headless=mode == INTERNAL_HEADLESS, window_token=token,
                preferred_port=configured_backend_port(),
            )
            if result:
                raise LaunchError("后端未通过启动检查。")
            return 0
        except Exception as exc:
            event("launcher", "startup_failed", logging.ERROR, error=exc)
            if mode not in {INTERNAL_HEADLESS, INTERNAL_CHECK_RUNTIME} and sys.platform == "win32":
                notify(_startup_message(exc))
            return 1


def run_entrypoint() -> int:
    if sys.argv[1:]:
        if sys.stderr is not None:
            sys.stderr.write("工作台不接受命令行启动参数。请双击 launch-windows.exe；测试使用内部环境变量。\n")
        return 2
    return main()


if __name__ == "__main__":
    raise SystemExit(run_entrypoint())
