"""Read release provenance and compare Git-normalized file contents."""

import json
import re
import subprocess
from pathlib import Path, PureWindowsPath


MANIFEST_NAME = "root-sync-manifest.json"
PSD_SETUP = "frontend/public/yukkuri/setup-yukkuri-assets.cmd"
DEVELOPMENT_AUDIT_PATHS = {"bugs.md", "docs/audit-plan.md", "docs/audit-report.md"}


def git(root: Path, *args: str, input_data: bytes | None = None) -> bytes:
    result = subprocess.run(["git", "-C", str(root), *args], input=input_data, capture_output=True)
    if result.returncode:
        raise ValueError(result.stderr.decode("utf-8", errors="replace").strip())
    return result.stdout


def git_path(root: Path, option: str) -> Path:
    return Path(git(root, "rev-parse", "--path-format=absolute", option).decode("utf-8").strip()).resolve()


def object_id_length(root: Path) -> int:
    return len(git(root, "rev-parse", "HEAD").strip())


def is_hex_id(value: object, length: int) -> bool:
    return isinstance(value, str) and len(value) == length and re.fullmatch(r"[0-9a-f]+", value) is not None


def development_commit(root: Path, commit: str) -> str:
    trailer = git(root, "show", "-s", "--format=%(trailers:key=Development-Commit,valueonly)", commit)
    return trailer.decode("utf-8").strip()


def manifest_path(root: Path) -> Path:
    return git_path(root, "--absolute-git-dir") / MANIFEST_NAME


def read_manifest(path: Path, oid_length: int) -> dict:
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("schema") not in (1, 2):
        raise ValueError("Unrecognized release sync manifest")
    schema = manifest["schema"]
    files = manifest.get("files")
    if not isinstance(files, dict) or not all(is_hex_id(value, 64 if schema == 1 else oid_length) for value in files.values()):
        raise ValueError("Invalid file IDs in release sync manifest")
    if schema == 2 and not is_hex_id(manifest.get("source_commit"), oid_length):
        raise ValueError("Invalid source commit in release sync manifest")
    return manifest


def validate_release_manifest(manifest: dict) -> None:
    paths = manifest["files"].keys()
    changes = manifest.get("changes")
    if isinstance(changes, dict):
        paths = paths | changes.keys()
    excluded = sorted(path for path in paths if path.casefold() in DEVELOPMENT_AUDIT_PATHS)
    if excluded:
        raise ValueError(f"Release sync record contains development-only paths. Sync again: {', '.join(excluded)}")


def safe_file(root: Path, relative: str) -> Path:
    parts = relative.split("/")
    for part in parts:
        if (not part or part in (".", "..") or part.casefold() == ".git"
                or part.endswith((".", " ")) or PureWindowsPath(part).is_reserved()
                or any(char in part for char in '\\:<>"|?*') or any(ord(char) < 32 for char in part)):
            raise ValueError(f"Unsafe release path: {relative}")
    path = root
    for part in parts:
        path = path / part
        if path.is_symlink() or path.is_junction():
            raise ValueError(f"Linked release path: {relative}")
        if path.exists() and path != root.joinpath(*parts) and not path.is_dir():
            raise ValueError(f"Non-directory parent: {relative}")
    if path.exists() and not path.is_file():
        raise ValueError(f"Not a regular release file: {relative}")
    return path


def file_oid(root: Path, relative: str, path: Path) -> str:
    return git(root, "hash-object", f"--path={relative}", str(path)).decode("ascii").strip()
