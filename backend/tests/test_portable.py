import asyncio
from contextlib import contextmanager
import http.client
from pathlib import Path
import socket
import subprocess
import sys
from threading import Event, Thread
from time import monotonic, sleep

import httpx
import pytest

from danmaku.adapters.credentials import MemoryCredentialStore
from danmaku.adapters.instance_lock import DataDirectoryBusy
from danmaku.application.sessions import LOCAL_OWNER_ID
from danmaku.desktop_window import DesktopWindowToken, WINDOW_COOKIE_NAME, WebView2Check
from danmaku.domain.sending import SendResult
from danmaku import portable_launcher
from danmaku.portable_launcher import RuntimePaths, is_ready
from danmaku.portable_lifecycle import PortableLifecycle
from test_live_sending import ACCOUNT, CONFIRM, FakeSource, account_settings, choose, make_run, sample
from test_sending import deliveries, no_send_delay, submit
from test_workbench import API, connect_session, connected_probe, open_client, wait_task


SECRET = "ab" * 32


def test_lifecycle_stops_only_for_window_or_session_exit():
    windows_exit = Event()
    lifecycle = PortableLifecycle(windows_exit=windows_exit, request_exit=lambda: None)
    assert not lifecycle.exit_due()
    lifecycle.request_stop()
    assert lifecycle.exit_due()

    second_events = Event()
    second = PortableLifecycle(windows_exit=second_events, request_exit=lambda: None)
    assert not second.exit_due()
    second_events.set()
    assert second.exit_due()


def test_runtime_paths_follow_source_and_frozen_layouts(tmp_path):
    source = tmp_path / "checkout"
    launcher_file = source / "backend/src/danmaku/portable_launcher.py"
    launcher_file.parent.mkdir(parents=True)
    launcher_file.write_text("", encoding="utf-8")
    original = portable_launcher.resolve_runtime_paths(
        frozen=False, source_file=launcher_file, environ={},
    )
    assert original.root == source
    assert original.ui_dir == source / "frontend/dist"
    assert original.data_dir == source / "data"
    assert original.yukkuri_dir == source / "frontend/public/yukkuri"

    isolated = portable_launcher.resolve_runtime_paths(
        frozen=False, source_file=launcher_file, environ={"DANMAKU_DATA_DIR": "isolated-data"},
    )
    assert isolated.data_dir == source / "isolated-data"
    assert isolated.yukkuri_dir == source / "frontend/public/yukkuri"

    executable = tmp_path / "portable/弹幕迁移工作台.exe"
    bundle = executable.parent / "_internal"
    frozen = portable_launcher.resolve_runtime_paths(
        frozen=True, executable=executable, bundle_root=bundle, environ={},
    )
    assert frozen.root == executable.parent
    assert frozen.ui_dir == bundle / "frontend/dist"
    assert frozen.data_dir == executable.parent / "data"
    assert frozen.yukkuri_dir == executable.parent / "data/yukkuri/png"

    frozen_override = portable_launcher.resolve_runtime_paths(
        frozen=True, executable=executable, bundle_root=bundle,
        environ={"DANMAKU_DATA_DIR": "chosen-data"},
    )
    assert frozen_override.yukkuri_dir == executable.parent / "chosen-data/yukkuri/png"


def test_ready_request_uses_the_window_cookie(monkeypatch):
    token = DesktopWindowToken(SECRET)
    assert SECRET not in repr(token)
    seen = []

    def request(port, route, headers=None):
        assert port == 8123
        seen.append((route, headers))
        if route == "/api/v1/health":
            return b'{"status":"ok","api_version":"v1"}'
        return b"workbench"

    monkeypatch.setattr("danmaku.portable_launcher.request", request)
    assert is_ready(8123, token, b"workbench")
    assert seen == [
        ("/api/v1/health", {"Cookie": token.cookie_header()}),
        ("/", {"Cookie": token.cookie_header()}),
    ]
    assert not is_ready(8123, token, b"other page")


def test_window_token_guard_is_optional_and_protects_all_paths(tmp_path):
    data = tmp_path / "data"
    ui = tmp_path / "frontend/dist"
    ui.mkdir(parents=True)
    (ui / "index.html").write_text("<div>workbench</div>", encoding="utf-8")
    token = DesktopWindowToken(SECRET)

    with open_client(data, static_dir=ui) as unrestricted:
        assert unrestricted.get("/api/v1/health").status_code == 200

    with open_client(data, static_dir=ui, desktop_window_token=token) as guarded:
        assert guarded.get("/").status_code == 403
        assert guarded.get("/api/v1/health").status_code == 403
        wrong = f"{WINDOW_COOKIE_NAME}={'cd' * 32}"
        assert guarded.get("/", headers={"Cookie": wrong}).status_code == 403
        authorized = {"Cookie": token.cookie_header()}
        assert guarded.get("/", headers=authorized).text == "<div>workbench</div>"
        assert guarded.get("/api/v1/health", headers=authorized).status_code == 200


def test_yukkuri_directory_is_explicit_for_unified_runtime(tmp_path):
    data = tmp_path / "data"
    ui = tmp_path / "frontend/dist"
    ui.mkdir(parents=True)
    (ui / "index.html").write_text("<div>workbench</div>", encoding="utf-8")
    yukkuri = tmp_path / "chosen/yukkuri/png"
    yukkuri.mkdir(parents=True)
    (yukkuri / "sample.png").write_bytes(b"synthetic-png")
    token = DesktopWindowToken(SECRET)
    with open_client(
        data, static_dir=ui, yukkuri_dir=yukkuri, desktop_window_token=token,
    ) as client:
        response = client.get("/yukkuri/sample.png", headers={"Cookie": token.cookie_header()})
        assert response.status_code == 200, response.text
        assert response.content == b"synthetic-png"


def test_internal_shutdown_route_exists_only_in_headless_lifecycle(tmp_path):
    ui = tmp_path / "frontend/dist"
    ui.mkdir(parents=True)
    (ui / "index.html").write_text("<div>workbench</div>", encoding="utf-8")
    token = DesktopWindowToken(SECRET)
    authorized = {"Cookie": token.cookie_header()}
    lifecycle = PortableLifecycle(
        windows_exit=Event(), request_exit=lambda: None, allow_internal_shutdown=True,
    )
    with open_client(tmp_path / "headless", static_dir=ui, portable=lifecycle,
                     desktop_window_token=token) as client:
        assert client.post("/api/v1/portable/shutdown").status_code == 403
        response = client.post("/api/v1/portable/shutdown", headers=authorized)
        assert response.status_code == 204
        assert lifecycle.exit_due()

    normal = PortableLifecycle(windows_exit=Event(), request_exit=lambda: None)
    with open_client(tmp_path / "normal", static_dir=ui, portable=normal,
                     desktop_window_token=token) as client:
        assert client.post("/api/v1/portable/shutdown", headers=authorized).status_code in {404, 405}


def test_headless_main_uses_matching_window_token_for_port_readiness_and_shutdown(tmp_path, monkeypatch):
    data = tmp_path / "data"
    ui = tmp_path / "frontend/dist"
    ui.mkdir(parents=True)
    page = b"<div>headless workbench</div>"
    (ui / "index.html").write_bytes(page)
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    token = DesktopWindowToken(SECRET)
    paths = RuntimePaths(False, tmp_path, ui, data, tmp_path / "yukkuri")
    monkeypatch.setattr(portable_launcher, "resolve_runtime_paths", lambda: paths)
    monkeypatch.setenv("DANMAKU_INTERNAL_MODE", "headless")
    monkeypatch.setenv("DANMAKU_INTERNAL_WINDOW_TOKEN", token.value)
    monkeypatch.setenv("DANMAKU_BACKEND_PORT", str(port))
    results = []
    serving = Thread(target=lambda: results.append(portable_launcher.main()))
    serving.start()
    try:
        deadline = monotonic() + 10
        while monotonic() < deadline:
            try:
                published = int((data / portable_launcher.LAST_PORT).read_text(encoding="ascii"))
                if published == port and is_ready(port, token, page):
                    break
            except (OSError, ValueError):
                pass
            sleep(0.05)
        else:
            pytest.fail("headless server did not publish the matching random-token port")
        assert portable_launcher.request(port, "/api/v1/health") is None
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            connection.request("POST", "/api/v1/portable/shutdown", headers={"Cookie": token.cookie_header()})
            response = connection.getresponse()
            response.read()
            assert response.status == 204
        finally:
            connection.close()
        serving.join(10)
        assert not serving.is_alive()
        assert results == [0]
    finally:
        if serving.is_alive():
            lifecycle_port = int((data / portable_launcher.LAST_PORT).read_text(encoding="ascii"))
            connection = http.client.HTTPConnection("127.0.0.1", lifecycle_port, timeout=5)
            try:
                connection.request("POST", "/api/v1/portable/shutdown", headers={"Cookie": token.cookie_header()})
                connection.getresponse().read()
            finally:
                connection.close()
            serving.join(5)


def test_frontend_missing_and_webview2_missing_show_desktop_messages(tmp_path, monkeypatch):
    data = tmp_path / "data"
    ui = tmp_path / "frontend/dist"
    paths = RuntimePaths(False, tmp_path, ui, data, tmp_path / "frontend/public/yukkuri")
    notices = []
    monkeypatch.setattr(portable_launcher, "resolve_runtime_paths", lambda: paths)
    monkeypatch.setattr(portable_launcher, "notify", notices.append)
    monkeypatch.delenv("DANMAKU_INTERNAL_MODE", raising=False)

    assert portable_launcher.main() == 1
    assert notices and "npm.cmd --prefix frontend run build" in notices[-1]

    ui.mkdir(parents=True)
    (ui / "index.html").write_text("<div>workbench</div>", encoding="utf-8")
    monkeypatch.setattr(
        portable_launcher, "check_webview2",
        lambda: WebView2Check(False, "未检测到 Microsoft Edge WebView2 Runtime"),
    )
    assert portable_launcher.main() == 1
    assert "WebView2 Runtime" in notices[-1]
    assert "不会改用外部浏览器" in notices[-1]


def test_missing_webview2_never_starts_a_browser_server(tmp_path, monkeypatch):
    ui = tmp_path / "frontend/dist"
    ui.mkdir(parents=True)
    (ui / "index.html").write_text("<div>workbench</div>", encoding="utf-8")
    data = tmp_path / "data"
    served = []
    monkeypatch.setattr(portable_launcher, "wake_existing_window", lambda root: False)
    monkeypatch.setattr(portable_launcher, "_serve_windowed", lambda *args: served.append(args) or 0)
    with pytest.raises(portable_launcher.LaunchError, match="WebView2 Runtime"):
        portable_launcher.launch(
            data, ui, tmp_path / "yukkuri", runtime_check=lambda: WebView2Check(False, "缺少 WebView2"),
        )
    assert served == []


def test_main_shows_a_specific_window_failure_instead_of_the_generic_launch_error(tmp_path, monkeypatch):
    paths = RuntimePaths(False, tmp_path, tmp_path / "frontend/dist", tmp_path / "data", tmp_path / "yukkuri")
    notices = []

    def fail(*_args, **_kwargs):
        raise portable_launcher.LaunchError("无法给桌面窗口设置访问凭据")

    monkeypatch.setattr(portable_launcher, "resolve_runtime_paths", lambda: paths)
    monkeypatch.setattr(portable_launcher, "launch", fail)
    monkeypatch.setattr(portable_launcher, "notify", notices.append)
    monkeypatch.delenv("DANMAKU_INTERNAL_MODE", raising=False)

    assert portable_launcher.main() == 1
    assert notices == ["无法给桌面窗口设置访问凭据"]


@pytest.mark.parametrize("trigger", ["system", "window"])
def test_shutdown_drains_a_known_receipt_and_does_not_send_the_next_item(tmp_path, trigger):
    entered, finish, stopping = Event(), Event(), Event()
    sent = []

    class Sender:
        async def send(self, work):
            sent.append(work)
            entered.set()
            while not finish.is_set():
                await asyncio.sleep(0.01)
            return SendResult(outcome="confirmed", receipt="99999")

    def platform(request):
        assert request.url.path == "/x/web-interface/nav"
        return httpx.Response(200, json={"code": 0, "data": {"isLogin": True, "mid": int(ACCOUNT)}})

    windows_exit = Event()
    lifecycle = PortableLifecycle(windows_exit=windows_exit, request_exit=stopping.set)
    items = [sample(index, mode=1, color=0xFFFFFF) for index in range(2)]
    with open_client(tmp_path, portable=lifecycle, live_source=FakeSource(items), live_sender=Sender(),
                     connection_probe=connected_probe, credential_store=MemoryCredentialStore(),
                     bilibili_transport=httpx.MockTransport(platform)) as client:
        headers = connect_session(client)
        assert account_settings(client, headers).status_code == 200
        client.app.state.bilibili_settings.save_level(LOCAL_OWNER_ID, "primary", ACCOUNT, 3)
        no_send_delay(client, headers)
        project, run = make_run(client, headers)
        revision = choose(client, headers, project, run, [(0, True), (1, True)])
        task_id = submit(client, headers, project, run, revision, **CONFIRM).json()["id"]
        assert entered.wait(5)
        assert client.app.state.tasks.has_active_delivery(LOCAL_OWNER_ID)
        if trigger == "system":
            windows_exit.set()
        else:
            lifecycle.request_stop()
        wait_task(client, task_id, "pausing")
        finish.set()
        assert stopping.wait(5)
        assert [row["status"] for row in deliveries(client, task_id)["items"]] == ["confirmed", "pending"]
        assert not client.app.state.tasks.has_active_delivery(LOCAL_OWNER_ID)
        assert len(sent) == 1

    with open_client(tmp_path) as restarted:
        connect_session(restarted)
        assert wait_task(restarted, task_id, "paused")
        assert [row["status"] for row in deliveries(restarted, task_id)["items"]] == ["confirmed", "pending"]


def test_window_launch_wakes_existing_window_without_starting_server(tmp_path, monkeypatch):
    served = []
    monkeypatch.setattr(portable_launcher, "wake_existing_window", lambda root: True)
    monkeypatch.setattr(portable_launcher, "_serve_windowed", lambda *args: served.append(args) or 0)
    assert portable_launcher.launch(tmp_path / "data", tmp_path, tmp_path) == 0
    assert served == []


def test_window_launch_waits_for_starting_window_to_publish_wake_endpoint(tmp_path, monkeypatch):
    @contextmanager
    def busy(root):
        raise DataDirectoryBusy("busy")
        yield

    wake_calls = []
    monkeypatch.setattr(portable_launcher, "wake_existing_window",
                        lambda root: wake_calls.append(root) or len(wake_calls) >= 3)
    monkeypatch.setattr(portable_launcher, "data_directory_lock", busy)
    assert portable_launcher.launch(tmp_path / "data", tmp_path, tmp_path) == 0
    assert len(wake_calls) == 3


@pytest.mark.parametrize("value,expected", [(None, None), ("8123", 8123), ("", None)])
def test_backend_port_environment_is_optional(value, expected):
    env = {} if value is None else {"DANMAKU_BACKEND_PORT": value}
    assert portable_launcher.configured_backend_port(env) == expected


def test_backend_port_environment_rejects_invalid_values():
    with pytest.raises(portable_launcher.LaunchError):
        portable_launcher.configured_backend_port({"DANMAKU_BACKEND_PORT": "70000"})


@pytest.mark.parametrize("flag", ["--browser", "--no-browser", "--api-only", "--windows-launch"])
def test_removed_launch_flags_are_not_a_cli_surface(flag):
    result = subprocess.run(
        [sys.executable, "-m", "danmaku", flag], capture_output=True, timeout=10,
    )
    assert result.returncode == 2
    assert b"launch-windows.exe" in result.stderr
