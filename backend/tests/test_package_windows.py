import json
import subprocess
from pathlib import Path
from zipfile import ZipFile

import pytest

from scripts import package_windows as packaging
from scripts.release_source import file_oid, manifest_path


@pytest.fixture
def release(tmp_path):
    root = tmp_path / "github-release"
    root.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(root)], check=True, capture_output=True)
    for relative in packaging.REQUIRED:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"synthetic fixture")
    subprocess.run(["git", "-C", str(root), "add", "--", "README.md"], check=True)
    subprocess.run(["git", "-C", str(root), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "commit", "-m", "Fixture"], check=True, capture_output=True)
    expected = "a" * len(packaging.git(root, "rev-parse", "HEAD").strip())
    manifest = {"schema": 2, "source_commit": expected,
                "files": {path: file_oid(root, path, root / path) for path in sorted(packaging.REQUIRED)}}
    manifest_path(root).write_text(json.dumps(manifest), encoding="utf-8")
    return root, expected


def synthetic_build(frontend: Path):
    assert not (frontend / "dist").exists()
    assert not (frontend / "public/yukkuri/local.png").exists()
    assets = frontend / "dist/assets"
    assets.mkdir(parents=True)
    (assets / "index.js").write_bytes(b"synthetic script")
    (assets / "index.css").write_bytes(b"synthetic stylesheet")
    (assets.parent / "index.html").write_bytes(
        b'<script src="/assets/index.js"></script><link rel="stylesheet" href="/assets/index.css">')


def test_builds_only_synchronized_inputs_and_records_provenance(release, monkeypatch):
    root, expected = release
    for relative in ("frontend/dist/old.js", "frontend/public/yukkuri/local.png"):
        extra = root / relative
        extra.parent.mkdir(parents=True, exist_ok=True)
        extra.write_bytes(b"not for release")
    monkeypatch.setattr(packaging, "build_frontend", synthetic_build)
    monkeypatch.setattr(packaging, "smoke_start", lambda extracted: packaging.static_assets(extracted / "frontend/dist"))

    archive = packaging.package(root, expected)
    with ZipFile(archive) as zipped:
        assert json.loads(zipped.read("build-info.json"))["source_commit"] == expected
        assert zipped.read("README.md") == (root / "README.md").read_bytes()
        assert zipped.read("frontend/dist/assets/index.js") == b"synthetic script"
        assert "frontend/dist/old.js" not in zipped.namelist()
        assert "frontend/public/yukkuri/local.png" not in zipped.namelist()
        assert zipped.read(packaging.PSD_SETUP) == (root / packaging.PSD_SETUP).read_bytes()
        assert "launch-windows.cmd" in zipped.namelist()


def test_refuses_stale_development_audit_inputs_before_build(release, monkeypatch):
    root, expected = release
    record = manifest_path(root)
    manifest = json.loads(record.read_text(encoding="utf-8"))
    relative = "docs/audit-report.md"
    audit_report = root / relative
    audit_report.parent.mkdir()
    audit_report.write_bytes(b"development only")
    manifest["files"][relative] = file_oid(root, relative, audit_report)
    record.write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr(packaging, "build_frontend", lambda frontend: pytest.fail("must not build"))

    with pytest.raises(ValueError, match="development-only paths"):
        packaging.package(root, expected)
    assert not (root / packaging.ARCHIVE).exists()


@pytest.mark.parametrize("modified", ["launch-windows.cmd", "README.md"])
def test_refuses_unknown_or_modified_source_before_build(release, monkeypatch, modified):
    root, expected = release
    monkeypatch.setattr(packaging, "build_frontend", lambda frontend: pytest.fail("must not build"))
    with pytest.raises(ValueError, match="does not match"):
        packaging.package(root, "b" * len(expected))
    (root / modified).write_bytes(b"changed locally")
    with pytest.raises(ValueError, match="differs from the source commit"):
        packaging.package(root, expected)


@pytest.mark.parametrize("failure", ["build_frontend", "smoke_start"])
def test_failure_preserves_previous_zip(release, monkeypatch, failure):
    root, expected = release
    original = root / packaging.ARCHIVE
    original.parent.mkdir()
    original.write_bytes(b"previous artifact")

    def fail(path):
        raise ValueError("synthetic failure")

    monkeypatch.setattr(packaging, "build_frontend", synthetic_build)
    monkeypatch.setattr(packaging, failure, fail)
    with pytest.raises(ValueError, match="synthetic failure"):
        packaging.package(root, expected)
    assert original.read_bytes() == b"previous artifact"
    assert list(original.parent.iterdir()) == [original]
