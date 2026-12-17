"""Build and smoke-test the Windows x64 portable ZIP from one public commit."""

import argparse
from hashlib import file_digest
from io import BytesIO
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
from urllib.request import urlopen
import venv
from zipfile import ZIP_DEFLATED, ZipFile

from scripts.portable_smoke import CONVERTER, PSD_DIRECTORY, WORKBENCH, smoke_converter, smoke_start, static_assets
from scripts.release_source import PSD_SETUP, development_commit, git, git_path, is_hex_id, safe_file


ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = "release/danmaku-workbench-windows-portable-x64.zip"
PYTHON = (3, 12, 13)
NODE = "v24.14.0"
SDK_VERSION = "17.4.2"
SDK_SOURCE = f"bilibili_api_python-{SDK_VERSION}.tar.gz"
SDK_URL = ("https://files.pythonhosted.org/packages/2e/09/"
           f"d091a888423185038b232555868c4bd82cf351677b24ec633f287acca0d3/{SDK_SOURCE}")
SDK_SHA256 = "3ec62eaa45702779957eaf70fba0c5ff7c858054804cb605780f76fee388ebd5"
REQUIRED = {
    "LICENSE", "scripts/package_windows_portable.py", "scripts/portable_smoke.py", "scripts/release_source.py",
    "scripts/portable/README.md", "scripts/portable/app.lock", "scripts/portable/converter.lock",
    "scripts/portable/freeze.lock", "backend/src/danmaku/portable_launcher.py",
    "backend/src/danmaku/portable_converter.py", "backend/src/danmaku/desktop_window.py",
    "backend/src/danmaku/assets/workbench.ico", "frontend/index.html", "frontend/package.json",
    "frontend/package-lock.json", PSD_SETUP,
}
SOURCE_PATHS = ("LICENSE", "backend/src/danmaku", "frontend", "scripts/package_windows_portable.py",
                "scripts/portable_smoke.py", "scripts/release_source.py", "scripts/portable")


def stage_sources(root: Path, staging: Path, version: str, commit: str) -> str:
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z]+(?:[.-][0-9A-Za-z]+)*)?", version):
        raise ValueError("Use a release tag such as v1.2.3 or v1.2.3-rc.1.")
    if git_path(root, "--show-toplevel") != root or git(root, "status", "--porcelain", "--untracked-files=all"):
        raise ValueError("Use a clean checkout of the public release repository.")
    head = git(root, "rev-parse", "HEAD").decode("ascii").strip()
    if not is_hex_id(commit, len(head)) or commit != head:
        raise ValueError("Check out the full public release commit SHA before packaging.")
    tag = f"refs/tags/{version}"
    if git(root, "for-each-ref", "--format=%(refname)", tag) and (
        git(root, "rev-parse", f"{tag}^{{commit}}").decode("ascii").strip() != commit
    ):
        raise ValueError(f"{version} already points to a different commit.")
    development = development_commit(root, commit)
    if not is_hex_id(development, len(commit)):
        raise ValueError("The public commit lacks a valid Development-Commit trailer. Commit the synced source first.")

    files = {}
    for entry in git(root, "ls-tree", "-rz", commit, "--", *SOURCE_PATHS).decode("utf-8").split("\0"):
        if not entry:
            continue
        metadata, relative = entry.split("\t", 1)
        mode, _, oid = metadata.split()
        if mode not in ("100644", "100755"):
            raise ValueError(f"Build input is not a regular tracked file: {relative}")
        files[relative] = oid
    if missing := REQUIRED - files.keys():
        raise ValueError(f"Public commit lacks build inputs: {', '.join(sorted(missing))}")
    if len({path.casefold() for path in files}) != len(files):
        raise ValueError("Build inputs contain paths that collide on Windows.")
    requested = "".join(f"{oid}\n" for oid in files.values()).encode("ascii")
    snapshot = BytesIO(git(root, "cat-file", "--batch", input_data=requested))
    for relative, oid in files.items():
        target = safe_file(staging, relative)
        header = snapshot.readline().split()
        if len(header) != 3 or header[:2] != [oid.encode("ascii"), b"blob"]:
            raise ValueError(f"Git did not return the committed blob: {relative}")
        data = snapshot.read(int(header[2]))
        if snapshot.read(1) != b"\n":
            raise ValueError(f"Git returned a truncated blob: {relative}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return development


def prepare_exporter(staging: Path) -> None:
    setup = safe_file(staging, PSD_SETUP)
    _, exporter = setup.read_text(encoding="utf-8").split("\n:: PYTHON_PAYLOAD_START\n", 1)
    (staging / "backend/src/danmaku/yukkuri_export.py").write_text(exporter, encoding="utf-8")
    setup.unlink()


def bundle_sdk_source(notices: Path, local_source: Path | None, app_lock: Path) -> None:
    requirement = f"bilibili-api-python=={SDK_VERSION}"
    if not any(line.split(maxsplit=1)[:1] == [requirement] for line in app_lock.read_text(encoding="utf-8").splitlines()):
        raise ValueError("Update the Bilibili SDK source archive when changing the locked SDK version.")
    target = notices / SDK_SOURCE
    target.parent.mkdir(parents=True, exist_ok=True)
    if local_source is None:
        with urlopen(SDK_URL, timeout=30) as response, target.open("wb") as output:
            shutil.copyfileobj(response, output)
    else:
        shutil.copyfile(local_source, target)
    with target.open("rb") as source:
        if file_digest(source, "sha256").hexdigest() != SDK_SHA256:
            raise ValueError("Bilibili SDK source archive SHA-256 does not match the pinned distribution.")


def build_environment(root: Path, lock: Path, wheels: list[Path]) -> Path:
    venv.EnvBuilder(with_pip=True).create(root)
    python = root / "Scripts/python.exe"
    source = ["--no-index", *[part for wheel in wheels for part in ("--find-links", str(wheel))]] if wheels else []
    pip = [python, "-I", "-m", "pip", "--disable-pip-version-check"]
    for filename in ("freeze.lock", lock.name):
        subprocess.run([*pip, "install", "--no-build-isolation", "--require-hashes", *source,
                        "-r", lock.with_name(filename)], check=True)
    subprocess.run([*pip, "check"], check=True)
    return python


def freeze(python: Path, staging: Path, workspace: Path, name: str, entry: str, *options: str) -> Path:
    source = staging / "backend/src"
    subprocess.run([
        python, "-I", "-m", "PyInstaller", "--noconfirm", "--clean", "--onedir", "--noupx",
        "--name", name, "--paths", source, "--distpath", workspace / "dist", "--workpath", workspace / "build",
        "--specpath", workspace, *options, source / "danmaku" / entry,
    ], cwd=workspace, check=True)
    result = workspace / "dist" / name
    for required in (result / f"{name}.exe", result / "_internal/python312.dll",
                     result / "_internal/vcruntime140.dll"):
        if not required.is_file():
            raise ValueError(f"Frozen runtime dependency missing: {required.name}")
    return result


def verify_webview_bundle(bundle: Path) -> None:
    """Fail the build when pywebview or its WebView2 interop files were dropped."""

    internal = bundle / "_internal"
    files = [path.relative_to(bundle).as_posix().casefold()
             for path in internal.rglob("*") if path.is_file()]

    def present(suffix: str) -> bool:
        expected = suffix.casefold().lstrip("/")
        return any(path == expected or path.endswith("/" + expected) for path in files)

    required = {
        "WebView2Loader.dll": "WebView2Loader.dll",
        "Microsoft.Web.WebView2.Core.dll": "Microsoft.Web.WebView2.Core.dll",
        "Microsoft.Web.WebView2.WinForms.dll": "Microsoft.Web.WebView2.WinForms.dll",
        "Python.Runtime.dll": "Python.Runtime.dll",
        "ClrLoader.dll": "ClrLoader.dll",
        "webview/js/api.js": "/webview/js/api.js",
        "danmaku/assets/workbench.ico": "/danmaku/assets/workbench.ico",
    }
    missing = [label for label, suffix in required.items() if not present(suffix)]
    if missing:
        raise ValueError("Frozen desktop window dependency missing: " + ", ".join(missing))


def copy_python_licenses(python: Path, target: Path) -> None:
    collect = """
from importlib.metadata import distributions
from pathlib import Path
import shutil
import sys

root = Path(sys.argv[1])
for distribution in distributions():
    package = distribution.metadata["Name"]
    for relative in distribution.files or ():
        is_notice = relative.name.casefold().startswith(("license", "licence", "copying", "notice", "authors"))
        if not is_notice or not any(part.endswith(".dist-info") for part in relative.parts):
            continue
        original = distribution.locate_file(relative)
        if original.is_file():
            output = root / package / relative.name
            output.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(original, output)
"""
    subprocess.run([python, "-I", "-c", collect, target], check=True)
    shutil.copyfile(Path(sys.base_prefix) / "LICENSE.txt", target / "Python-LICENSE.txt")


def verify_workbench_licenses(target: Path) -> None:
    missing = [package for package in ("pywebview", "pythonnet", "clr_loader", "bottle")
               if not (target / package).is_dir() or not any((target / package).iterdir())]
    if missing:
        raise ValueError("Frozen desktop window licenses missing: " + ", ".join(missing))


def build_ui(frontend: Path, notices: Path) -> None:
    npm = shutil.which("npm.cmd")
    node = shutil.which("node.exe")
    if not npm or not node or subprocess.check_output([node, "--version"], text=True).strip() != NODE:
        raise ValueError(f"The packaging machine requires Node {NODE} and npm.")
    subprocess.run([npm, "ci", "--no-audit", "--no-fund"], cwd=frontend, check=True)
    env = {**os.environ, "VITE_DANMAKU_PORTABLE": "1"}
    subprocess.run([npm, "run", "build"], cwd=frontend, env=env, check=True)
    static_assets(frontend / "dist")
    listed = subprocess.check_output([npm, "ls", "--omit=dev", "--all", "--parseable"], cwd=frontend)
    for entry in listed.decode("utf-8").splitlines():
        package = Path(entry)
        if not package.is_relative_to(frontend / "node_modules"):
            continue
        for file in package.iterdir():
            if file.is_file() and file.name.lower().startswith(("license", "licence", "copying", "notice")):
                parts = package.relative_to(frontend).parts
                target = notices.joinpath(*(part for part in parts if part != "node_modules"), file.name)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(file, target)


def build_zip(root: Path, version: str, commit: str, wheels: list[Path], sdk_source: Path | None, archive: Path) -> None:
    if os.name != "nt" or platform.machine() != "AMD64" or sys.maxsize <= 2**32 or sys.version_info[:3] != PYTHON:
        raise ValueError(f"Build on Windows x64 using CPython {'.'.join(map(str, PYTHON))} x64.")
    cache = root / ".cache"
    cache.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="portable-build-", dir=cache) as directory:
        work = Path(directory)
        staging = work / "source"
        staging.mkdir()
        development = stage_sources(root, staging, version, commit)
        prepare_exporter(staging)
        packaging = staging / "scripts/portable"
        notices = work / "notices"
        bundle_sdk_source(notices / "Workbench", sdk_source, packaging / "app.lock")
        build_ui(staging / "frontend", notices / "WebUI")
        main_python = build_environment(work / "app-venv", packaging / "app.lock", wheels)
        converter_python = build_environment(work / "converter-venv", packaging / "converter.lock", wheels)
        bundle = freeze(
            main_python, staging, work, WORKBENCH, "portable_launcher.py", "--windowed",
            "--add-data", f"{staging / 'frontend/dist'}:frontend/dist",
            "--add-data", f"{staging / 'backend/src/danmaku/assets/workbench.ico'}:danmaku/assets",
            "--collect-data", "bilibili_api", "--collect-data", "certifi", "--collect-data", "tzdata",
            "--collect-all", "webview", "--collect-all", "pythonnet", "--collect-all", "clr_loader",
            "--hidden-import", "bilibili_api.clients.HTTPXClient",
            "--hidden-import", "webview.platforms.winforms",
            "--hidden-import", "webview.platforms.edgechromium",
            "--hidden-import", "clr", "--hidden-import", "pythonnet",
            "--collect-submodules", "uvicorn",
            "--icon", str(staging / "backend/src/danmaku/assets/workbench.ico"),
            "--exclude-module", "PyQt5", "--exclude-module", "PyQt6",
            "--exclude-module", "PySide2", "--exclude-module", "PySide6",
            "--exclude-module", "cefpython3",
        )
        verify_webview_bundle(bundle)
        converter = freeze(converter_python, staging, work, CONVERTER, "portable_converter.py",
                           "--collect-data", "psd_tools")
        target = bundle / "tools/yukkuri"
        target.parent.mkdir()
        converter.rename(target)
        copy_python_licenses(main_python, notices / "Workbench")
        verify_workbench_licenses(notices / "Workbench")
        copy_python_licenses(converter_python, notices / "Converter")
        notices.rename(bundle / "licenses")
        shutil.copyfile(staging / "LICENSE", bundle / "LICENSE")
        shutil.copyfile(packaging / "README.md", bundle / "使用说明.md")
        pyinstaller_version = subprocess.check_output([main_python, "-I", "-m", "PyInstaller", "--version"],
                                                       text=True).strip()
        (bundle / "build-info.json").write_text(json.dumps({
            "version": version, "release_commit": commit, "source_commit": development, "python": platform.python_version(),
            "pyinstaller": pyinstaller_version, "node": NODE, "architecture": "windows-x64",
            "desktop_window": "pywebview-edgechromium",
        }, indent=2) + "\n", encoding="utf-8")

        payload = sorted(file.relative_to(bundle).as_posix() for file in bundle.rglob("*") if file.is_file())
        if (len({path.casefold() for path in payload}) != len(payload)
                or any(path.startswith("data/") or Path(path).suffix.lower() in {".psd", ".sqlite3", ".log", ".cmd"}
                       or any(part.lower() in {".git", ".venv", ".env", "yukkuri-assets"}
                              for part in Path(path).parts) for path in payload)):
            raise ValueError("Unsafe path or private data in the frozen ZIP payload.")
        archive.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=archive.parent, suffix=".zip", delete=False) as handle:
            temporary = Path(handle.name)
        try:
            with ZipFile(temporary, "w", compression=ZIP_DEFLATED, compresslevel=6) as output:
                output.mkdir(f"{PSD_DIRECTORY}/")
                for path in payload:
                    output.write(safe_file(bundle, path), path)
            extracted = work / "解压 验收"
            with ZipFile(temporary) as output:
                if output.namelist() != [f"{PSD_DIRECTORY}/", *payload] or output.testzip() is not None:
                    raise ValueError("ZIP file listing or CRC check failed.")
                output.extractall(extracted)
            smoke_start(extracted, work)
            smoke_converter(extracted, work, converter_python)
            temporary.replace(archive)
        finally:
            temporary.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True, help="release tag, for example v1.2.3")
    parser.add_argument("--release-commit", required=True, help="full public commit SHA checked out for this build")
    parser.add_argument("--wheelhouse", type=Path, action="append", default=[])
    parser.add_argument("--sdk-source", type=Path, help="local Bilibili SDK source archive for an offline build")
    args = parser.parse_args()
    try:
        archive = safe_file(ROOT, ARCHIVE)
        build_zip(ROOT, args.version, args.release_commit.lower(),
                  [wheel.resolve() for wheel in args.wheelhouse], args.sdk_source, archive)
        print(f"{args.version}  {args.release_commit.lower()}")
        with archive.open("rb") as handle:
            print(f"{file_digest(handle, 'sha256').hexdigest()}  {archive}")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Portable packaging failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
