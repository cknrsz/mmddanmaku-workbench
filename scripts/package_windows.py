"""Build, package, and verify a synchronized Windows release."""

import argparse
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import sysconfig
import time
from html.parser import HTMLParser
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from urllib.parse import urlsplit
from zipfile import ZIP_DEFLATED, ZipFile

if __package__:
    from .release_source import (
        PSD_SETUP, file_oid, git, git_path, is_hex_id, manifest_path, object_id_length, read_manifest, safe_file,
        validate_release_manifest,
    )
else:
    from release_source import (
        PSD_SETUP, file_oid, git, git_path, is_hex_id, manifest_path, object_id_length, read_manifest, safe_file,
        validate_release_manifest,
    )


ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = "release/danmaku-workbench-windows.zip"
REQUIRED = {"README.md", "launch-windows.cmd", "首次安装.cmd", "backend/pyproject.toml", "backend/src/danmaku/__main__.py",
            "scripts/bootstrap-diagnostics.cmd", "frontend/package.json", "frontend/package-lock.json",
            "frontend/index.html", PSD_SETUP}


def stage_sources(root: Path, staging: Path, source: str) -> list[str]:
    if git_path(root, "--show-toplevel") != root or git(root, "branch", "--show-current").strip() != b"main":
        raise ValueError("Run packaging in the synchronized release repository on main.")
    metadata = manifest_path(root)
    length = object_id_length(root)
    if not metadata.is_file() or metadata.is_symlink():
        raise ValueError("A release sync record is required; synchronize the confirmed source first.")
    manifest = read_manifest(metadata, length)
    validate_release_manifest(manifest)
    if not is_hex_id(source, length) or manifest.get("source_commit") != source:
        raise ValueError("The requested source commit does not match the release sync record.")
    files = manifest["files"]
    if missing := REQUIRED.difference(files):
        raise ValueError(f"Release sync record lacks required files: {', '.join(sorted(missing))}")

    payload = []
    for relative, expected in sorted(files.items()):
        if not (relative in REQUIRED or relative.startswith(("frontend/", "backend/src/danmaku/"))
                or (relative.startswith("docs/") and relative.endswith(".md"))):
            continue
        original = safe_file(root, relative)
        if not original.is_file():
            raise ValueError(f"Missing synchronized input: {relative}")
        candidate = safe_file(staging, relative)
        candidate.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(original, candidate)
        if file_oid(root, relative, candidate) != expected:
            raise ValueError(f"Synchronized input differs from the source commit: {relative}")
        if not relative.startswith("frontend/") or relative == PSD_SETUP:
            payload.append(relative)
    return payload


def build_frontend(frontend: Path) -> None:
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    if npm is None:
        raise ValueError("Node.js and npm are required on the packaging machine.")
    subprocess.run([npm, "ci"], cwd=frontend, check=True)
    subprocess.run([npm, "run", "build"], cwd=frontend, check=True)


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


def fetch(port: int, route: str) -> bytes:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
    try:
        connection.request("GET", route)
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError(f"Smoke check got HTTP {response.status} for {route}")
        return response.read()
    finally:
        connection.close()


def smoke_start(extracted: Path) -> None:
    assets = static_assets(extracted / "frontend/dist")
    with socket.socket() as candidate:
        candidate.bind(("127.0.0.1", 0))
        port = candidate.getsockname()[1]
    # Run the extracted CLI in an isolated interpreter, using only the packaging venv's installed dependencies.
    bootstrap = "import runpy, sys; sys.path[:0] = sys.argv[1:3]; del sys.argv[1:3]; runpy.run_module('danmaku', run_name='__main__')"
    interpreter = sys._base_executable if os.name == "nt" else sys.executable
    command = [interpreter, "-I", "-c", bootstrap, str(extracted / "backend/src"), sysconfig.get_path("purelib"),
               "--port", str(port), "--data-dir", "smoke-data", "--no-browser"]
    if os.name == "nt":
        command.append("--windows-launch")
    with subprocess.Popen(command, cwd=extracted) as process:
        try:
            deadline = time.monotonic() + 25
            while True:
                if process.poll() is not None:
                    raise ValueError(f"Extracted workbench exited with code {process.returncode}.")
                try:
                    health = json.loads(fetch(port, "/api/v1/health"))
                    break
                except (OSError, http.client.HTTPException):
                    if time.monotonic() >= deadline:
                        raise ValueError("Extracted workbench did not become ready in time.") from None
                    time.sleep(0.2)
            if health.get("status") != "ok" or not (extracted / "smoke-data/workbench.sqlite3").is_file():
                raise ValueError("Extracted backend health or temporary database check failed.")
            for route, expected in assets.items():
                if fetch(port, route) != expected:
                    raise ValueError(f"Extracted backend served incorrect content for {route}.")
        finally:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=10)


def package(root: Path, source: str) -> Path:
    with TemporaryDirectory(prefix="danmaku-package-") as directory:
        workspace = Path(directory)
        staging = workspace / "source"
        staging.mkdir()
        payload = stage_sources(root, staging, source)
        build_frontend(staging / "frontend")
        frontend = staging / "frontend/dist"
        static_assets(frontend)
        payload.extend(path.relative_to(staging).as_posix() for path in frontend.rglob("*") if path.is_file())
        provenance = "build-info.json"
        (staging / provenance).write_text(json.dumps({"source_commit": source}) + "\n", encoding="utf-8")
        payload.append(provenance)

        archive = safe_file(root, ARCHIVE)
        archive.parent.mkdir(exist_ok=True)
        with NamedTemporaryFile(dir=archive.parent, suffix=".zip", delete=False) as handle:
            temporary = Path(handle.name)
        try:
            with ZipFile(temporary, "w", compression=ZIP_DEFLATED) as package_zip:
                for relative in sorted(payload):
                    package_zip.write(safe_file(staging, relative), relative)
            extracted = workspace / "extracted"
            with ZipFile(temporary) as package_zip:
                if sorted(package_zip.namelist()) != sorted(payload) or package_zip.testzip() is not None:
                    raise ValueError("ZIP content check failed.")
                package_zip.extractall(extracted)
            smoke_start(extracted)
            temporary.replace(archive)
        finally:
            temporary.unlink(missing_ok=True)
    return archive


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-commit", required=True, help="expected full development commit recorded by sync")
    source = parser.parse_args().source_commit.lower()
    try:
        print(package(ROOT, source))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        if __package__:
            from .tool_diagnostics import failure
        else:
            from tool_diagnostics import failure
        failure("package_windows", error)
        print(f"Packaging failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
