import asyncio
import sqlite3
from threading import Event
from time import monotonic, sleep

import httpx
import pytest

from danmaku.adapters.credentials import MemoryCredentialStore
from danmaku.adapters.synthetic import synthetic_part
from danmaku.application.sessions import LOCAL_OWNER_ID
from danmaku.application.tasks.service import Tasks
from danmaku.domain.inputs import SourceBatch
from danmaku.domain.sending import SendResult, SendWork
from danmaku.domain.workbench import WorkbenchError
from test_live_sending import (
    ACCOUNT, CONFIRM, FakeSource, account_settings, choose, enable_dual, make_run, sample, save_secondary,
)
from test_sending import control, deliveries, no_send_delay, submit
from test_workbench import API, connect_session, connected_probe, create_project, download, open_client, wait_task


async def fast_download(record):
    segment = record.task.checkpoint.completed_batches
    return SourceBatch(part=synthetic_part(record.source_bvid, record.source_page), segment_count=10,
                       segment=segment, items=[sample(segment, time_ms=segment * 360_000)])


def test_worker_retries_only_the_busy_settlement(tmp_path, monkeypatch):
    downloaded = []
    writes = []
    original_save = Tasks._save_download

    async def execute(record):
        result = await fast_download(record)
        downloaded.append(result.segment)
        return result

    def busy_once(self, repository, record, result):
        task = original_save(self, repository, record, result)
        writes.append(result.segment)
        if len(writes) == 1:
            raise WorkbenchError(503, "database_busy", "synthetic SQLite contention", True)
        return task

    monkeypatch.setattr(Tasks, "_save_download", busy_once)
    with open_client(tmp_path, execute_batch=execute, credential_store=MemoryCredentialStore()) as client:
        headers = connect_session(client)
        project = create_project(client, headers)
        task_id = download(client, project, headers).json()["id"]
        done = wait_task(client, task_id, "succeeded")
        assert done["checkpoint"]["completed_batches"] == 10
        assert downloaded == list(range(10))
        assert writes == [0, *downloaded]
        assert client.get(f"{API}/health").status_code == 200


def test_worker_pauses_only_the_task_with_a_failed_write_and_preserves_progress(tmp_path, monkeypatch):
    original_save = Tasks._save_download
    fault = True
    with open_client(tmp_path, execute_batch=fast_download, credential_store=MemoryCredentialStore()) as client:
        headers = connect_session(client)
        affected = create_project(client, headers)
        unaffected = create_project(client, headers)

        def fail_second_segment(self, repository, record, result):
            updated = original_save(self, repository, record, result)
            if fault and record.task.project_id == affected and result.segment == 1:
                raise sqlite3.IntegrityError("synthetic progress write failure")
            return updated

        monkeypatch.setattr(Tasks, "_save_download", fail_second_segment)
        task_id = download(client, affected, headers).json()["id"]
        paused = wait_task(client, task_id, "paused")
        assert paused["checkpoint"]["completed_batches"] == 1
        assert paused["progress"]["done"] == 1
        assert paused["error"]["code"] == "task_settlement_failed"
        other_id = download(client, unaffected, headers).json()["id"]
        wait_task(client, other_id, "succeeded")
        assert client.get(f"{API}/health").status_code == 200
        fault = False
        assert control(client, headers, paused, "resume").status_code == 202
        assert wait_task(client, task_id, "succeeded")["checkpoint"]["completed_batches"] == 10


def test_worker_is_unhealthy_when_recovery_cannot_write_and_shutdown_releases_resources(tmp_path, monkeypatch):
    def cannot_write(*args):
        raise WorkbenchError(503, "database_busy", "synthetic unavailable database", True)

    with monkeypatch.context() as patch:
        patch.setattr(Tasks, "settle", cannot_write)
        patch.setattr(Tasks, "recover_settlement", cannot_write)
        with open_client(tmp_path, execute_batch=fast_download, credential_store=MemoryCredentialStore()) as client:
            headers = connect_session(client)
            task_id = download(client, create_project(client, headers), headers).json()["id"]
            deadline = monotonic() + 5
            while monotonic() < deadline and client.get(f"{API}/health").status_code == 200:
                sleep(0.01)
            assert client.get(f"{API}/health").status_code == 503
            assert client.get(f"{API}/tasks/{task_id}").json()["state"] == "running"

    with open_client(tmp_path, credential_store=MemoryCredentialStore()) as restarted:
        connect_session(restarted)
        assert wait_task(restarted, task_id, "paused")["error"]["code"] == "interrupted"
        assert restarted.get(f"{API}/health").status_code == 200


def test_send_settlement_failure_leaves_the_other_account_in_flight_without_resending(tmp_path, monkeypatch):
    primary_started, secondary_started, release_secondary = Event(), Event(), Event()
    seen = []
    original_settle = Tasks.settle

    class Sender:
        async def send(self, work):
            seen.append(work)
            if work.account_role == "primary":
                primary_started.set()
                while not secondary_started.is_set():
                    await asyncio.sleep(0.01)
            else:
                secondary_started.set()
                while not release_secondary.is_set():
                    await asyncio.sleep(0.01)
            return SendResult(outcome="confirmed", receipt=str(76000 + int(work.delivery_id)))

    def settle(self, work, failure, result):
        if isinstance(work, SendWork) and work.account_role == "primary":
            raise sqlite3.IntegrityError("synthetic failure after remote send")
        return original_settle(self, work, failure, result)

    def platform(request):
        assert request.url.path == "/x/web-interface/nav"
        return httpx.Response(200, json={"code": 0, "data": {"isLogin": True, "mid": int(ACCOUNT)}})

    monkeypatch.setattr(Tasks, "settle", settle)
    items = [sample(i, mode=1, color=0xFFFFFF) for i in range(2)]
    with open_client(tmp_path, live_source=FakeSource(items), live_sender=Sender(),
                     connection_probe=connected_probe, credential_store=MemoryCredentialStore(),
                     bilibili_transport=httpx.MockTransport(platform)) as client:
        headers = connect_session(client)
        assert account_settings(client, headers).status_code == 200
        client.app.state.bilibili_settings.save_level(LOCAL_OWNER_ID, "primary", ACCOUNT, 3)
        no_send_delay(client, headers)
        save_secondary(client, 3)
        enable_dual(client, headers)
        project, run = make_run(client, headers)
        revision = choose(client, headers, project, run, [(0, True), (1, True)])
        task_id = submit(client, headers, project, run, revision, **CONFIRM).json()["id"]
        assert primary_started.wait(5) and secondary_started.wait(5)
        deadline = monotonic() + 5
        statuses = []
        while monotonic() < deadline:
            statuses = [row["status"] for row in deliveries(client, task_id)["items"]]
            if "unknown" in statuses:
                break
            sleep(0.01)
        assert sorted(statuses) == ["in_flight", "unknown"]
        release_secondary.set()
        finished = wait_task(client, task_id, "needs_review")
        assert finished["progress"]["unknown"] == finished["progress"]["done"] == 1
        assert len(seen) == 2 and {work.account_role for work in seen} == {"primary", "secondary"}
        assert client.get(f"{API}/health").status_code == 200
