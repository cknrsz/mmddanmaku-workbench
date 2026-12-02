"""PyInstaller entry point for the Windows portable workbench."""

import argparse
import asyncio
from contextlib import ExitStack
from contextvars import copy_context
import ctypes
from hmac import compare_digest
import http.client
import json
import logging
import os
from pathlib import Path
import secrets
import socket
import sys
from tempfile import NamedTemporaryFile
from threading import Event, Thread
from time import monotonic, sleep

import uvicorn

from danmaku.adapters.instance_lock import DataDirectoryBusy, data_directory_lock
from danmaku.adapters.windows_session import watch_session_end
from danmaku.diagnostics import context, current_log, event, open_log, uvicorn_logging
from danmaku.main import create_app
from danmaku.portable_lifecycle import PortableLifecycle, instance_proof


HOST = "127.0.0.1"
INSTANCE = ".portable-instance.json"
LAST_PORT = ".portable-port"


def atomic_text(path: Path, content: str) -> None:
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        handle.write(content)
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def read_instance(root: Path) -> tuple[int, str] | None:
    try:
        info = json.loads((root / INSTANCE).read_text(encoding="utf-8"))
        port, token = info["port"], info["instance"]
        if type(port) is int and 1 <= port <= 65535 and isinstance(token, str):
            if len(token) == 64 and all(char in "0123456789abcdef" for char in token):
                return port, token
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return None


def listener(root: Path) -> socket.socket:
    try:
        previous = int((root / LAST_PORT).read_text(encoding="ascii"))
    except (OSError, ValueError):
        previous = 8000
    if not 1 <= previous <= 65535:
        previous = 8000
    for port in dict.fromkeys((previous, 8000, 0)):
        sock = socket.socket()
        try:
            if sys.platform == "win32":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind((HOST, port))
            return sock
        except OSError:
            sock.close()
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


def is_ready(port: int, token: str, expected_page: bytes | None = None) -> bool:
    challenge = secrets.token_hex(32)
    proof = request(port, "/api/v1/portable/instance", {"X-Danmaku-Challenge": challenge})
    if proof is None or not compare_digest(proof, instance_proof(token, challenge.encode())):
        return False
    if request(port, "/api/v1/health") != b'{"status":"ok","api_version":"v1"}':
        return False
    page = request(port, "/")
    return bool(page) if expected_page is None else page == expected_page


def notify(message: str) -> None:
    ctypes.windll.user32.MessageBoxW(None, message, "弹幕迁移工作台", 0x10)


def open_browser(port: int) -> None:
    url = f"http://{HOST}:{port}/"
    try:
        os.startfile(url)
    except OSError:
        event("launcher", "browser_open_failed", logging.WARNING, port=port)
        notify(f"无法打开默认浏览器。请在浏览器地址栏输入 {url}")


def serve(root: Path, index: Path, *, browser: bool) -> int:
    expected_page = index.read_bytes()
    with listener(root) as sock:
        sock.listen(socket.SOMAXCONN)
        port = sock.getsockname()[1]
        token = secrets.token_hex(32)
        atomic_text(root / INSTANCE, json.dumps({"port": port, "instance": token}))
        finished = Event()
        ready = Event()
        windows_exit = Event()
        portable = PortableLifecycle(token, follow_browser=True, windows_exit=windows_exit,
                                     request_exit=lambda: setattr(server, "should_exit", True))
        server = uvicorn.Server(uvicorn.Config(
            create_app(data_dir=root, static_dir=index.parent, local_ports=(port,), portable=portable,
                       diagnostic_log=current_log()),
            host=HOST, port=port, loop="asyncio", http="h11", ws="none", lifespan="on", workers=1,
            proxy_headers=False, access_log=False, log_config=None, timeout_graceful_shutdown=5,
        ))

        def after_start():
            deadline = monotonic() + 120
            while not finished.is_set() and monotonic() < deadline:
                if server.started and is_ready(port, token, expected_page):
                    ready.set()
                    try:
                        atomic_text(root / LAST_PORT, str(port))
                    except OSError as exc:
                        event("launcher", "preferred_port_save_failed", logging.WARNING, error=exc)
                    if browser and not finished.is_set() and not windows_exit.is_set():
                        open_browser(port)
                    return
                finished.wait(0.25)
            if not finished.is_set():
                event("launcher", "readiness_timed_out", logging.ERROR, port=port)
                windows_exit.set()

        opener = Thread(target=copy_context().run, args=(after_start,), name="portable-readiness", daemon=True)
        try:
            with watch_session_end(windows_exit, finished):
                opener.start()
                try:
                    server.run(sockets=[sock])
                finally:
                    finished.set()
        finally:
            if opener.ident is not None:
                opener.join(2)
            (root / INSTANCE).unlink(missing_ok=True)
        return 0 if ready.is_set() else 1


def launch(root: Path, index: Path, *, browser: bool) -> int:
    deadline = monotonic() + 25
    no_record_deadline = monotonic() + 4
    with ExitStack() as stack:
        while True:
            try:
                stack.enter_context(data_directory_lock(root))
            except DataDirectoryBusy:
                record = read_instance(root)
                if record and is_ready(*record):
                    if browser:
                        open_browser(record[0])
                    return 0
                if monotonic() >= (deadline if record else no_record_deadline):
                    raise DataDirectoryBusy("数据目录正在使用。请先关闭旧版，或等当前工作台完成启动或退出。")
                sleep(0.25)
            else:
                return serve(root, index, browser=browser)


async def check_runtime() -> None:
    import sqlite3
    import ssl

    import certifi
    from bilibili_api.utils.utils import get_api
    from bilibili_api.video import Video
    from cryptography.hazmat.primitives.asymmetric import rsa

    from danmaku.adapters.bilibili import BilibiliSession
    from danmaku.adapters.https import system_tls_context

    async with BilibiliSession() as session:
        session.bind()
        assert get_api("video") and Video("BV17x411w7KC").get_aid() > 0
    with sqlite3.connect(":memory:") as connection:
        assert connection.execute("select json_valid('{}')").fetchone() == (1,)
    assert Path(certifi.where()).is_file()
    assert system_tls_context().verify_mode == ssl.CERT_REQUIRED
    assert rsa.generate_private_key(public_exponent=65537, key_size=2048).key_size == 2048


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-browser", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--check-runtime", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    root = Path(sys.executable).resolve().parent / "data"
    index = Path(sys._MEIPASS) / "frontend/dist/index.html"
    with ExitStack() as stack:
        if sys.stderr is None:
            sys.stderr = stack.enter_context(open(os.devnull, "w", encoding="utf-8"))
        if sys.stdout is None:
            sys.stdout = sys.stderr
        sink = open_log(root)
        stack.callback(sink.close)
        stack.enter_context(context(sink))
        stack.enter_context(uvicorn_logging(sink))
        try:
            if args.check_runtime:
                asyncio.run(check_runtime())
                return 0
            result = launch(root, index, browser=not args.no_browser)
            if result:
                raise RuntimeError("后端未通过启动检查")
            return 0
        except Exception as exc:
            event("launcher", "startup_failed", logging.ERROR, error=exc)
            if not (args.no_browser or args.check_runtime):
                if isinstance(exc, DataDirectoryBusy):
                    message = str(exc)
                elif not index.is_file():
                    message = "前端文件缺失。请重新完整解压 ZIP。"
                elif isinstance(exc, PermissionError):
                    message = "无法写入数据目录。请将 ZIP 解压到当前用户可写的位置。"
                else:
                    message = "启动失败。请查看 data\\logs\\workbench.jsonl。"
                notify(message)
            return 1


if __name__ == "__main__":
    raise SystemExit(main())
