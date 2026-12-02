import hashlib
import json
import os
from pathlib import Path
import platform
import sys
from zipfile import ZipFile

import pytest

from scripts import package_windows_portable as packaging
from scripts.release_source import git as run_git


VERSION = "v1.2.3"


def git(root, *args):
    return run_git(root, *args).decode("utf-8").strip()


@pytest.fixture
def release(tmp_path):
    root = tmp_path / "github-release"
    root.mkdir()
    git(root, "init", "-b", "main")
    paths = packaging.REQUIRED | {".gitignore"}
    for relative in paths:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("synthetic fixture\n", encoding="utf-8")
    (root / ".gitignore").write_text(".cache/\nrelease/\nfrontend/dist/\n", encoding="utf-8")
    (root / packaging.PSD_SETUP).write_text(
        "@echo off\n:: PYTHON_PAYLOAD_START\nprint('exporter')\n", encoding="utf-8"
    )
    (root / "scripts/portable/app.lock").write_text(
        f"bilibili-api-python=={packaging.SDK_VERSION} --hash=sha256:example\n", encoding="utf-8"
    )
    development = "a" * (64 if git(root, "rev-parse", "--show-object-format") == "sha256" else 40)
    git(root, "add", "--", *sorted(paths))
    git(root, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "-m", "Fixture", "-m", f"Development-Commit: {development}")
    return root, git(root, "rev-parse", "HEAD"), development


def test_stages_only_committed_inputs_from_a_tag(release, tmp_path):
    root, commit, development = release
    local_file = root / "frontend/dist/stale.js"
    local_file.parent.mkdir()
    local_file.write_text("local output", encoding="utf-8")
    git(root, "tag", VERSION, commit)
    git(root, "switch", "--detach", VERSION)

    staging = tmp_path / "stage"
    assert packaging.stage_sources(root, staging, VERSION, commit) == development
    packaging.prepare_exporter(staging)

    assert not (staging / "frontend/dist").exists()
    assert not (staging / packaging.PSD_SETUP).exists()
    assert (staging / "backend/src/danmaku/yukkuri_export.py").read_text(encoding="utf-8") == "print('exporter')\n"


def test_rejects_mismatched_sha_tag_and_dirty_checkout(release, tmp_path):
    root, commit, _ = release
    staging = tmp_path / "stage"
    with pytest.raises(ValueError, match="full public release commit SHA"):
        packaging.stage_sources(root, staging, VERSION, "b" * len(commit))

    other = git(root, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "commit-tree", "HEAD^{tree}", "-m", "Different snapshot")
    git(root, "tag", VERSION, other)
    with pytest.raises(ValueError, match="points to a different commit"):
        packaging.stage_sources(root, staging, VERSION, commit)

    (root / "LICENSE").write_text("local change", encoding="utf-8")
    with pytest.raises(ValueError, match="clean checkout"):
        packaging.stage_sources(root, staging, VERSION, commit)
    assert not staging.exists()


def test_sdk_archive_must_match_lock_and_hash(release, tmp_path, monkeypatch):
    root, _, _ = release
    lock = root / "scripts/portable/app.lock"
    source = tmp_path / packaging.SDK_SOURCE
    source.write_bytes(b"synthetic SDK source")
    notices = tmp_path / "notices"
    with pytest.raises(ValueError, match="SHA-256"):
        packaging.bundle_sdk_source(notices, source, lock)

    monkeypatch.setattr(packaging, "SDK_SHA256", hashlib.sha256(source.read_bytes()).hexdigest())
    packaging.bundle_sdk_source(notices, source, lock)
    assert (notices / packaging.SDK_SOURCE).read_bytes() == source.read_bytes()

    lock.write_text("bilibili-api-python==0.0.1 --hash=sha256:example", encoding="utf-8")
    with pytest.raises(ValueError, match="locked SDK version"):
        packaging.bundle_sdk_source(notices, source, lock)


@pytest.mark.skipif(
    os.name != "nt" or platform.machine() != "AMD64" or sys.version_info[:3] != packaging.PYTHON,
    reason="portable build orchestration requires the pinned Windows toolchain",
)
def test_portable_output_is_replaced_only_after_extracted_smoke(release, monkeypatch, tmp_path):
    root, commit, development = release
    archive = root / packaging.ARCHIVE
    archive.parent.mkdir()
    archive.write_bytes(b"previous artifact")

    def freeze(_python, _stage, work, name, _entry, *_options):
        frozen = work / name
        frozen.mkdir()
        (frozen / f"{name}.exe").write_bytes(b"synthetic exe")
        return frozen

    def fail(_root, _cwd):
        raise ValueError("synthetic startup failure")

    monkeypatch.setattr(packaging, "build_ui", lambda *_args: None)
    monkeypatch.setattr(packaging, "build_environment", lambda *_args: Path("python.exe"))
    monkeypatch.setattr(packaging, "freeze", freeze)
    monkeypatch.setattr(packaging, "copy_python_licenses", lambda _python, path: path.mkdir(parents=True, exist_ok=True))
    monkeypatch.setattr(packaging.subprocess, "check_output", lambda *_args, **_kwargs: "6.0")
    monkeypatch.setattr(packaging, "smoke_start", fail)
    monkeypatch.setattr(packaging, "smoke_converter", lambda *_args: None)

    sdk = tmp_path / packaging.SDK_SOURCE
    sdk.write_bytes(b"synthetic SDK source")
    monkeypatch.setattr(packaging, "SDK_SHA256", hashlib.sha256(sdk.read_bytes()).hexdigest())

    with pytest.raises(ValueError, match="synthetic startup failure"):
        packaging.build_zip(root, VERSION, commit, [], sdk, archive)
    assert archive.read_bytes() == b"previous artifact"

    monkeypatch.setattr(packaging, "smoke_start", lambda *_args: None)
    packaging.build_zip(root, VERSION, commit, [], sdk, archive)
    assert list(archive.parent.iterdir()) == [archive]
    with ZipFile(archive) as zipped:
        metadata = json.loads(zipped.read("build-info.json"))
        assert (metadata["version"], metadata["release_commit"], metadata["source_commit"]) == (
            VERSION, commit, development
        )
        assert f"{packaging.WORKBENCH}.exe" in zipped.namelist()
        assert f"tools/yukkuri/{packaging.CONVERTER}.exe" in zipped.namelist()
        assert f"licenses/Workbench/{packaging.SDK_SOURCE}" in zipped.namelist()
        assert not any(name.endswith(".cmd") for name in zipped.namelist())
