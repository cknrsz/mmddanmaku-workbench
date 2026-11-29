from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import check_dev_environment as environment


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    prefix = root / ".venv"
    monkeypatch.setattr(environment.sys, "prefix", str(prefix))
    specs = {
        "danmaku": root / "backend/src/danmaku/__init__.py",
        "pytest": prefix / "Lib/site-packages/pytest/__init__.py",
        "truststore": prefix / "Lib/site-packages/truststore/__init__.py",
    }
    monkeypatch.setattr(environment, "find_spec", lambda name: SimpleNamespace(origin=str(specs[name])) if name in specs else None)
    monkeypatch.setattr(environment, "distribution", lambda name: SimpleNamespace(
        read_text=lambda name: environment.json.dumps({"url": (root / "backend").as_uri(), "dir_info": {"editable": True}})))
    monkeypatch.setattr(environment.subprocess, "run", lambda command: SimpleNamespace(returncode=0))
    return root, specs


def test_accepts_current_editable_install(checkout):
    root, _ = checkout
    environment.check(root, tests=True)


def test_rejects_another_virtual_environment(checkout, monkeypatch):
    root, _ = checkout
    monkeypatch.setattr(environment.sys, "prefix", str(root.parent / "other" / ".venv"))
    with pytest.raises(ValueError, match="expected"):
        environment.check(root, tests=True)


def test_rejects_wrong_import_and_missing_test_dependency(checkout):
    root, specs = checkout
    origin = specs["danmaku"]
    specs["danmaku"] = Path(root.parent / "other/backend/src/danmaku/__init__.py")
    with pytest.raises(ValueError, match="danmaku resolves"):
        environment.check(root, tests=True)
    specs["danmaku"] = origin
    specs.pop("pytest")
    with pytest.raises(ValueError, match="pytest is missing"):
        environment.check(root, tests=True)
    environment.check(root, tests=False)


def test_rejects_missing_system_tls_dependency(checkout):
    root, specs = checkout
    specs.pop("truststore")
    with pytest.raises(ValueError, match="truststore is missing"):
        environment.check(root, tests=False)
