import asyncio
from threading import Event

import httpx

from danmaku.adapters.credentials import MemoryCredentialStore
from danmaku.application.sessions import LOCAL_OWNER_ID
from danmaku.domain.sending import SendResult
from danmaku.portable_launcher import is_ready
from danmaku.portable_lifecycle import PortableLifecycle, instance_proof
from test_live_sending import ACCOUNT, CONFIRM, FakeSource, account_settings, choose, make_run, sample
from test_sending import deliveries, no_send_delay, submit
from test_workbench import API, connect_session, connected_probe, open_client, wait_task


SECRET = "ab" * 32


def test_last_page_starts_a_new_grace_period():
    time = 0
    windows_exit = Event()
    lifecycle = PortableLifecycle(SECRET, follow_browser=True, windows_exit=windows_exit,
                                  request_exit=lambda: None, clock=lambda: time)
    with lifecycle.page():
        with lifecycle.page():
            time = 70
        assert not lifecycle.exit_due()
    time += 14
    assert not lifecycle.exit_due()
    with lifecycle.page():
        time += 20
        assert not lifecycle.exit_due()
    time += 15
    assert lifecycle.exit_due()
    with lifecycle.page():
        windows_exit.set()
        assert lifecycle.exit_due()


def test_repeated_launch_requires_challenge_proof_and_working_ui(monkeypatch):
    seen = []

    def request(port, route, headers=None):
        assert port == 8123
        if route.endswith("/instance"):
            challenge = headers["X-Danmaku-Challenge"].encode()
            seen.append(challenge)
            return instance_proof(SECRET, challenge)
        if route.endswith("/health"):
            return b'{"status":"ok","api_version":"v1"}'
        return b"workbench"

    monkeypatch.setattr("danmaku.portable_launcher.request", request)
    assert is_ready(8123, SECRET, b"workbench")
    assert not is_ready(8123, "ff" * 32)
    assert not is_ready(8123, SECRET, b"wrong page")
    assert len(set(seen)) == 3


def test_portable_only_routes_require_local_session(tmp_path):
    lifecycle = PortableLifecycle(SECRET, follow_browser=False, windows_exit=Event(), request_exit=lambda: None)
    with open_client(tmp_path, portable=lifecycle) as client:
        assert client.get(f"{API}/portable/page").status_code == 401
        connect_session(client)
        assert client.get(f"{API}/portable/page").status_code == 403
        challenge = "12" * 32
        response = client.get(f"{API}/portable/instance", headers={"X-Danmaku-Challenge": challenge})
        assert response.content == instance_proof(SECRET, challenge.encode())
        assert SECRET not in response.text


def test_shutdown_drains_a_known_receipt_and_does_not_send_the_next_item(tmp_path):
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
    lifecycle = PortableLifecycle(SECRET, follow_browser=False, windows_exit=windows_exit,
                                  request_exit=stopping.set)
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
        windows_exit.set()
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
