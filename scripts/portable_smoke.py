"""Verify the extracted executables with Python and Node absent from PATH."""

from contextlib import closing
from html.parser import HTMLParser
import http.client
import json
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import subprocess
from time import monotonic, sleep
from urllib.parse import urlsplit

from scripts.release_source import safe_file


WORKBENCH = "弹幕迁移工作台"
CONVERTER = "转换油库里素材"
PSD_DIRECTORY = "data/yukkuri/PSD"
CHARACTERS = ("ゆっくりチルノ", "ゆっくり大妖精")


class AssetLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.paths = {}

    def handle_starttag(self, tag, attrs):
        properties = dict(attrs)
        if tag == "script" and properties.get("src"):
            self.paths["script"] = properties["src"]
        if tag == "link" and properties.get("rel") == "stylesheet" and properties.get("href"):
            self.paths["stylesheet"] = properties["href"]


def static_assets(dist: Path) -> dict[str, bytes]:
    index = (dist / "index.html").read_bytes()
    links = AssetLinks()
    links.feed(index.decode("utf-8"))
    if set(links.paths) != {"script", "stylesheet"}:
        raise ValueError("Built index.html lacks a script or stylesheet.")
    assets = {"/": index}
    for url in links.paths.values():
        parsed = urlsplit(url)
        if parsed.scheme or parsed.netloc or not parsed.path.startswith("/assets/"):
            raise ValueError(f"Unexpected built asset URL: {url}")
        data = safe_file(dist, parsed.path.lstrip("/")).read_bytes()
        if not data:
            raise ValueError(f"Empty built asset: {url}")
        assets[parsed.path] = data
    return assets


def fetch(port: int, route: str, headers=None) -> bytes:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
    try:
        connection.request("GET", route, headers=headers or {})
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError(f"Smoke check got HTTP {response.status} for {route}")
        return response.read()
    finally:
        connection.close()


def runtime_env() -> dict[str, str]:
    windows = Path(os.environ["SystemRoot"])
    return {**{key: value for key, value in os.environ.items()
               if not key.upper().startswith(("PYTHON", "DANMAKU_", "_PYI_"))},
            "PATH": os.pathsep.join(map(str, (windows / "System32", windows)))}


def request_status(port: int, method: str, route: str, headers=None) -> int:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request(method, route, headers=headers or {})
        response = connection.getresponse()
        response.read()
        return response.status
    finally:
        connection.close()


def guarded_health(port: int, window_cookie: dict[str, str]) -> bool:
    if request_status(port, "GET", "/api/v1/health") != 403:
        return False
    try:
        return json.loads(fetch(port, "/api/v1/health", window_cookie))["status"] == "ok"
    except ValueError:
        return False


def smoke_start(root: Path, cwd: Path) -> None:
    assets = static_assets(root / "_internal/frontend/dist")
    exe = root / f"{WORKBENCH}.exe"
    env = runtime_env()
    if subprocess.run(
        [exe], cwd=cwd, env={**env, "DANMAKU_INTERNAL_MODE": "check-runtime"}, timeout=30,
    ).returncode:
        log = root / "data/logs/workbench.jsonl"
        detail = log.read_text(encoding="utf-8").splitlines()[-1] if log.is_file() else "no diagnostic log"
        raise ValueError(f"Extracted frozen dependencies failed validation: {detail}")
    token = secrets.token_hex(32)
    window_cookie = {"Cookie": f"danmaku_window={token}"}
    headless_env = {
        **env, "DANMAKU_INTERNAL_MODE": "headless", "DANMAKU_INTERNAL_WINDOW_TOKEN": token,
    }
    with socket.socket() as foreign:
        foreign.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            foreign.bind(("127.0.0.1", 8000))
            foreign.listen()
        except OSError:
            pass  # An existing listener already exercises the collision path.
        with subprocess.Popen([exe], cwd=cwd, env=headless_env) as process:
            try:
                marker = root / "data/.portable-port"
                deadline = monotonic() + 45
                port = None
                while True:
                    if process.poll() is not None:
                        raise ValueError(f"Extracted workbench exited with code {process.returncode}.")
                    try:
                        candidate = int(marker.read_text(encoding="ascii"))
                        if guarded_health(candidate, window_cookie):
                            port = candidate
                            break
                    except (OSError, ValueError, http.client.HTTPException):
                        if monotonic() >= deadline:
                            raise ValueError("Extracted workbench never became ready.") from None
                    sleep(0.2)
                if port == 8000:
                    raise ValueError("Workbench used the occupied port.")
                if request_status(port, "GET", "/") != 403:
                    raise ValueError("An external browser could open the workbench without a window token.")
                for route, expected in assets.items():
                    if fetch(port, route, window_cookie) != expected:
                        raise ValueError(f"Extracted backend served incorrect content for {route}.")
                origin = f"http://127.0.0.1:{port}"
                with_request = {
                    **window_cookie, "Origin": origin, "X-Danmaku-Local": "1", "Sec-Fetch-Site": "same-origin",
                }
                session = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    session.request("POST", "/api/v1/session", headers=with_request)
                    reply = session.getresponse()
                    if reply.status != 201:
                        raise ValueError("Extracted workbench could not open a local session.")
                    cookie = reply.getheader("Set-Cookie").partition(";")[0]
                    reply.read()
                finally:
                    session.close()
                duplicate = subprocess.run([exe], cwd=cwd, env=headless_env, timeout=10)
                if duplicate.returncode == 0:
                    raise ValueError("A duplicate headless launch unexpectedly replaced the active instance.")
                if process.poll() is not None:
                    raise ValueError("Duplicate launch interrupted the existing backend.")
                if json.loads(fetch(port, "/api/v1/health", window_cookie))["status"] != "ok":
                    raise ValueError("A duplicate launch interrupted the backend.")
                if request_status(port, "POST", "/api/v1/portable/shutdown") != 403:
                    raise ValueError("The internal shutdown endpoint accepted an unauthenticated request.")
                if request_status(port, "POST", "/api/v1/portable/shutdown", window_cookie) != 204:
                    raise ValueError("The internal headless shutdown endpoint rejected its window token.")
                if process.wait(timeout=25) != 0:
                    raise ValueError("Extracted workbench failed to shut down cleanly.")
                database = root / "data/workbench.sqlite3"
                with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
                    if connection.execute("PRAGMA quick_check").fetchone() != ("ok",):
                        raise ValueError("Extracted workbench left an invalid database.")
            finally:
                if process.poll() is None:
                    process.terminate()
                process.wait(timeout=10)


def smoke_converter(root: Path, cwd: Path, converter_python: Path) -> None:
    source = root / PSD_DIRECTORY
    if not source.is_dir() or any(source.iterdir()):
        raise ValueError("The extracted PSD input directory must already exist and be empty.")
    generate = """
import sys
from pathlib import Path
from PIL import Image
from psd_tools import PSDImage
from psd_tools.api.layers import Group, PixelLayer

for name in sys.argv[2:]:
    psd = PSDImage.new("RGBA", (12, 12))
    group = Group.new(psd, name="001_fixture")
    PixelLayer.frompil(Image.new("RGBA", (4, 4), (10, 20, 200, 180)), group, name="001_visible")
    hidden = PixelLayer.frompil(Image.new("RGBA", (3, 3), (200, 20, 10, 100)), group, name="002_hidden")
    hidden.visible = False
    psd.save(Path(sys.argv[1]) / (name + ".psd"))
"""
    subprocess.run([converter_python, "-c", generate, source, *CHARACTERS], check=True, timeout=25)
    exe = root / "tools/yukkuri" / f"{CONVERTER}.exe"
    command = [exe, "--batch"]
    options = dict(cwd=cwd, env=runtime_env(), timeout=60, creationflags=subprocess.CREATE_NO_WINDOW)
    subprocess.run(command, check=True, **options)
    output = root / "data/yukkuri/png"
    images = {path.relative_to(output): path.read_bytes() for path in output.rglob("*.png")}
    if len(images) != 4 or any(not data.startswith(b"\x89PNG\r\n\x1a\n") for data in images.values()):
        raise ValueError("Frozen PSD converter did not preserve the synthetic layers.")
    (source / f"{CHARACTERS[1]}.psd").write_bytes(b"synthetic invalid PSD")
    if subprocess.run(command, **options).returncode == 0:
        raise ValueError("Frozen PSD converter accepted an invalid PSD.")
    if images != {path.relative_to(output): path.read_bytes() for path in output.rglob("*.png")}:
        raise ValueError("Failed PSD conversion changed the existing PNGs.")
