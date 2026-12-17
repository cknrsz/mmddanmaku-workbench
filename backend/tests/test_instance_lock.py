from contextlib import ExitStack
from pathlib import Path
import subprocess
import sys
from time import monotonic, sleep

import httpx

from danmaku.desktop_window import WAKE_FILE, WindowWakeServer, wake_existing_window
from test_workbench import API, connect_session, create_project, download, wait_task


SERVER = """
import asyncio
from pathlib import Path
import socket
import sys

import uvicorn

from danmaku.adapters.credentials import MemoryCredentialStore
from danmaku.main import create_app


async def hold_download(_record):
    await asyncio.Future()


async def connected():
    return True


async def run(data, ready, stop):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        app = create_app(data_dir=data, credential_store=MemoryCredentialStore(),
                         connection_probe=connected, execute_batch=hold_download, local_ports=(port,))
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port,
                                              log_level="warning", access_log=False))
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        while not server.started and not serving.done():
            await asyncio.sleep(0.01)
        if server.started:
            ready_tmp = ready.with_suffix(".tmp")
            ready_tmp.write_text(str(port), encoding="ascii")
            ready_tmp.replace(ready)
            while not serving.done() and not stop.exists():
                await asyncio.sleep(0.01)
            server.should_exit = True
        await serving
        return 0 if server.started else 1


raise SystemExit(asyncio.run(run(*(Path(arg) for arg in sys.argv[1:]))))
"""


def launch(stack, path, name, data):
    ready, stop = path / f"{name}.ready", path / f"{name}.stop"
    process = subprocess.Popen([sys.executable, "-X", "utf8", "-c", SERVER, str(data), str(ready), str(stop)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, encoding="utf-8")

    def close():
        if process.poll() is None:
            stop.touch()
        try:
            process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate(timeout=5)

    stack.callback(close)
    return process, ready, stop


def wait_for_origin(process, ready: Path) -> str:
    deadline = monotonic() + 15
    while not ready.exists() and process.poll() is None and monotonic() < deadline:
        sleep(0.01)
    assert ready.exists(), "workbench subprocess did not start"
    return f"http://127.0.0.1:{ready.read_text(encoding='ascii')}"


def test_data_directory_excludes_other_processes_on_different_ports_until_exit(tmp_path):
    data = tmp_path / "data"
    (tmp_path / "alias").mkdir()
    alias = tmp_path / "alias" / ".." / "data"
    with ExitStack() as stack:
        first, first_ready, stop_first = launch(stack, tmp_path, "first", data)
        origin = wait_for_origin(first, first_ready)
        with httpx.Client(base_url=origin, trust_env=False) as client:
            headers = connect_session(client)
            task_id = download(client, create_project(client, headers), headers).json()["id"]
            running = wait_task(client, task_id, "running")

            duplicate, duplicate_ready, _ = launch(stack, tmp_path, "duplicate", alias)
            _, errors = duplicate.communicate(timeout=15)
            # Newer Uvicorn exits with its startup-failure status (3) during lifespan startup.
            assert duplicate.returncode in {1, 3} and not duplicate_ready.exists()
            assert "此数据目录已由另一工作台实例使用" in errors
            assert client.get(f"{API}/tasks/{task_id}").json() == running

            independent, independent_ready, _ = launch(stack, tmp_path, "independent", tmp_path / "other")
            other_origin = wait_for_origin(independent, independent_ready)
            assert other_origin != origin
            with httpx.Client(base_url=other_origin, trust_env=False) as other:
                assert other.get(f"{API}/health").status_code == 200

        stop_first.touch()
        first.communicate(timeout=15)
        assert first.returncode == 0

        restarted, restarted_ready, _ = launch(stack, tmp_path, "restarted", alias)
        with httpx.Client(base_url=wait_for_origin(restarted, restarted_ready), trust_env=False) as client:
            connect_session(client)
            assert wait_task(client, task_id, "paused")["error"]["code"] == "interrupted"

        restarted.kill()
        restarted.communicate(timeout=15)
        after_crash, after_crash_ready, _ = launch(stack, tmp_path, "after-crash", data)
        with httpx.Client(base_url=wait_for_origin(after_crash, after_crash_ready), trust_env=False) as client:
            assert client.get(f"{API}/health").status_code == 200


def test_window_wake_channel_is_scoped_to_data_directory_and_cleans_up(tmp_path):
    data = tmp_path / "data"
    activated = []
    server = WindowWakeServer(data, lambda: activated.append(True) or True)
    server.start()
    try:
        assert (data / WAKE_FILE).is_file()
        assert wake_existing_window(data)
        assert activated == [True]
        assert not wake_existing_window(tmp_path / "other-data")
    finally:
        server.stop()
    assert not (data / WAKE_FILE).exists()
