import os
import sys
from types import SimpleNamespace

import uvicorn

from danmaku import __main__ as cli
from danmaku import main as app_module
from danmaku import windows_launch


def test_cli_port_and_data_are_resolved(monkeypatch, tmp_path):
    (tmp_path / "index.html").write_bytes(b"synthetic UI")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DANMAKU_BACKEND_PORT", "8123")
    monkeypatch.setenv("DANMAKU_DATA_DIR", "instance-data")
    calls = []
    monkeypatch.setattr(app_module, "create_app", lambda **kwargs: calls.append(kwargs))
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: calls.append(kwargs))
    monkeypatch.setattr(sys, "argv", ["danmaku", "--ui-dir", "."])
    cli.main()
    assert calls[0]["data_dir"] == tmp_path / "instance-data"
    assert calls[0]["static_dir"] == tmp_path
    assert calls[0]["local_ports"] == (8123,)
    assert calls[0]["diagnostic_log"].baseFilename.endswith("workbench.jsonl")
    assert calls[1]["port"] == 8123
    assert calls[1]["host"] == "127.0.0.1"

    monkeypatch.setattr(sys, "argv", ["danmaku", "--ui-dir", ".", "--port", "8124", "--data-dir", "overridden"])
    cli.main()
    assert calls[2]["data_dir"] == tmp_path / "overridden"
    assert calls[2]["local_ports"] == (8124,)
    assert calls[3]["port"] == 8124

    monkeypatch.setenv("DANMAKU_FRONTEND_PORT", "5174")
    monkeypatch.setattr(sys, "argv", ["danmaku", "--api-only", "--port", "8124"])
    cli.main()
    assert calls[4]["static_dir"] is None
    assert calls[4]["local_ports"] == (8124, 5174)


def test_windows_launcher_trusts_its_listener_port(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(windows_launch.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0))
    monkeypatch.setattr(windows_launch, "create_app", lambda **kwargs: calls.append(kwargs))
    monkeypatch.setattr(uvicorn, "Server", lambda config: SimpleNamespace(started=True, run=lambda: None))
    assert windows_launch.launch(tmp_path, tmp_path, tmp_path / "data", 8001, open_browser=False) == 0
    assert calls[0]["local_ports"] == (8001,)


def test_launcher_identity_scopes_to_checkout_data_and_port(tmp_path):
    root = tmp_path / "checkout"
    data = root / "data"
    marker = windows_launch.instance_id(root, data, 8000)
    assert marker == windows_launch.instance_id(root / ".", data, 8000)
    assert marker != windows_launch.instance_id(tmp_path / "other", data, 8000)
    assert marker != windows_launch.instance_id(root, data / "other", 8000)
    assert marker != windows_launch.instance_id(root, data, 8001)


def test_launcher_does_not_spawn_backend_when_listener_check_fails(tmp_path, monkeypatch):
    def check(command, *, env):
        assert command[0].casefold() == "powershell.exe"
        assert env["DANMAKU_LAUNCH_PORT"] == "8001"
        assert env["DANMAKU_LAUNCH_ID"] == windows_launch.instance_id(tmp_path, tmp_path / "data", 8001)
        assert all(env[key] == os.environ[key] for key in ("PATH",) if key in os.environ)
        return SimpleNamespace(returncode=1)

    def must_not_spawn(*args, **kwargs):
        raise AssertionError("backend must not start on an unverified listener")

    monkeypatch.setattr(windows_launch.subprocess, "run", check)
    monkeypatch.setattr(windows_launch, "create_app", must_not_spawn)
    assert windows_launch.launch(tmp_path, tmp_path, tmp_path / "data", 8001, open_browser=False) == 1
