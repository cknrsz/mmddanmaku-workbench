import asyncio
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from datetime import UTC, datetime
from danmaku.application.tasks.service import Tasks
import sqlite3
from threading import Event
from time import time

import httpx
import pytest
from sqlalchemy import select

from danmaku.adapters.credentials import MemoryCredentialStore
from danmaku.application.sending.publication import Preload
from danmaku.application.sending.service import UNKNOWN, Sending
from danmaku.application.sessions import LOCAL_OWNER_ID
from danmaku.domain.publication import ArchivePublication
from danmaku.domain.sending import SendResult
from danmaku.domain.workbench import Principal
from danmaku.persistence.database import Database, SCHEMA_VERSION
from danmaku.persistence.repository import TaskEventRow, TaskRow
from test_live_sending import (
    ACCOUNT, CREDENTIAL, NOTICE, SECONDARY, FakeSource, account_settings, choose, enable_dual, sample, save_secondary,
)
from test_sending import ScriptedSender, control, deliveries, no_send_delay, resolve, submit
from test_workbench import API, connect_session, open_client, wait_task

BVIDS = ("BV0000000010", "BV0000000011", "BV0000000012")
ACTOR = Principal(id=LOCAL_OWNER_ID)


class Platform:
    def __init__(self, clock):
        self.times = {bvid: clock + 120 for bvid in BVIDS}
        self.created_at = clock - 300
        self.creator_published = {}
        self.public = set()
        self.probes = []
        self.detail_checks = 0
        self.logged_in = True
        self.account_id = ACCOUNT
        self.account_level = None
        self.public_http_error = False
        self.detail_http_error = False

    def rows(self):
        for index, (bvid, timestamp) in enumerate(self.times.items(), 1):
            actual = self.creator_published.get(bvid)
            yield {"Archive": {"bvid": bvid, "aid": index, "dtime": 0 if actual else timestamp,
                               "ptime": actual or self.created_at, "title": f"合成稿件 {index}",
                               "state": 0 if actual else -40},
                   "Videos": [{"cid": index * 100 + page, "index": page, "duration": 15,
                               "title": f"合成分 P{page}"} for page in (1, 2)]}

    def __call__(self, request):
        path = request.url.path
        if path == "/x/web-interface/nav":
            if not self.logged_in:
                return httpx.Response(200, json={"code": -101})
            return self.ok({"isLogin": True, "mid": int(self.account_id),
                            "level_info": {"current_level": self.account_level}})
        if path == "/login/exit/v2":
            return self.ok({})
        if path == "/x/web-interface/view":
            assert "cookie" not in request.headers
            bvid = request.url.params["bvid"]
            self.probes.append(bvid)
            if self.public_http_error:
                return httpx.Response(503)
            if bvid not in self.public:
                return httpx.Response(200, json={"code": -404})
            row = next(row for row in self.rows() if row["Archive"]["bvid"] == bvid)
            return self.ok({"bvid": bvid, "state": 0,
                            "pages": [{"page": part["index"], "cid": part["cid"]} for part in row["Videos"]]})
        assert request.url.host == "member.bilibili.com"
        assert "SESSDATA=synthetic" in request.headers["Cookie"]
        if path == "/x/web/archives":
            assert request.url.params["status"] == "is_pubing,pubed,not_pubed"
            rows = list(self.rows())
            for row in rows:
                if row["Archive"]["bvid"] == BVIDS[2]:
                    del row["Videos"]
            return self.ok({"arc_audits": rows + [{"Archive": {"state": -30}}]})
        assert path == "/x/vupre/web/archive/view"
        self.detail_checks += 1
        if self.detail_http_error:
            return httpx.Response(503)
        row = next(row for row in self.rows() if row["Archive"]["bvid"] == request.url.params["bvid"])
        return self.ok({"archive": row["Archive"], "videos": row["Videos"]})

    @staticmethod
    def ok(data):
        return httpx.Response(200, json={"code": 0, "data": data})


@pytest.fixture
def setup(tmp_path, monkeypatch):
    class Clock:
        now = int(time())

    clock = Clock()
    monkeypatch.setattr("danmaku.main.Preload", partial(Preload, clock=lambda: clock.now))
    monkeypatch.setattr("danmaku.main.Tasks", partial(Tasks, clock=lambda: datetime.fromtimestamp(clock.now, UTC)))
    monkeypatch.setattr("danmaku.application.projects.time", lambda: clock.now)
    platform = Platform(clock.now)
    credentials = MemoryCredentialStore()
    background = Event()
    run = Preload.run

    async def scheduler(*args):
        if background.is_set():
            await run(*args)
        else:
            await asyncio.Future()

    # Drive the publication scheduler deterministically. The real delivery worker still runs.
    monkeypatch.setattr(Preload, "run", scheduler)

    def client(sender, item_count=2):
        return open_client(tmp_path, bilibili_transport=httpx.MockTransport(platform), credential_store=credentials,
                           live_source=FakeSource([sample(index) for index in range(item_count)]), live_sender=sender)

    return clock, platform, client, background


def create(client, headers, bvid=BVIDS[0], page=1):
    response = client.post(f"{API}/preload/projects", json={"bvid": bvid, "page": page}, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["id"]


def stage(client, headers, project, target_cid, count=1):
    response = client.post(f"{API}/projects/{project}/tasks", json={
        "kind": "download", "mode": "bilibili", "source_bvid": "BV0000000020", "source_page": 1,
    }, headers=headers | {"Idempotency-Key": "source"})
    assert response.status_code == 202, response.text
    snapshot = wait_task(client, response.json()["id"], "succeeded")
    response = client.post(f"{API}/projects/{project}/tasks", json={
        "kind": "classify", "snapshot_id": snapshot["id"], "skip_analysis": True,
    }, headers=headers | {"Idempotency-Key": "analysis"})
    assert response.status_code == 202, response.text
    run = response.json()["id"]
    choices = [(0, True), (1, count >= 2)]
    if count == 3:
        choices.append((2, True))
    revision = choose(client, headers, project, run, choices)
    confirmation = {"account_id": ACCOUNT, "target_cid": str(target_cid)}
    response = submit(client, headers, project, run, revision, mode="live", confirmation=confirmation)
    assert response.status_code == 202, response.text
    return response.json(), (project, run, revision, confirmation)


def initialize(client):
    headers = connect_session(client)
    assert account_settings(client, headers, CREDENTIAL).status_code == 200
    no_send_delay(client, headers)
    return headers


def check(client):
    client.portal.call(client.app.state.preload.check_next, ACTOR)


def status(client, project):
    return client.get(f"{API}/projects/{project}").json()["publication_status"]


def edit_delivery(client, headers, task, delivery, action):
    return control(client, headers, task, f"deliveries/{delivery['id']}/{action}")


@pytest.mark.parametrize("remove", ["cancel", "cancel-resubmit", "withdraw", "delete"])
def test_removing_waiting_batch_retains_schedule_across_restart(setup, remove):
    clock, platform, open_test_client, _ = setup
    sender = ScriptedSender()
    with open_test_client(sender) as client:
        headers = initialize(client)
        project = create(client, headers)
        original, selection = stage(client, headers, project, 101, count=2 if remove == "cancel" else 1)
        if remove in {"cancel", "cancel-resubmit"}:
            first = control(client, headers, original, "send-cancel")
            assert first.status_code == 202
            assert first.json()["state"] == "cancelled"
            assert control(client, headers, original, "send-cancel").json() == first.json()
        elif remove == "withdraw":
            [row] = deliveries(client, original["id"], status="pending")["items"]
            first = edit_delivery(client, headers, original, row, "withdraw")
            assert first.status_code == 200
            assert first.json()["state"] == "succeeded"
        else:
            assert client.delete(f"{API}/tasks/{original['id']}", headers=headers).status_code == 204
        assert not client.get(f"{API}/projects/{project}/inputs").json()["send_in_queue"]
        assert status(client, project) is None
        assert client.get(f"{API}/projects/{project}").json()["preload_publish_at"] == platform.times[BVIDS[0]]
        assert not sender.calls

    with open_test_client(sender) as client:
        headers = connect_session(client)
        project, run, revision, confirmation = selection
        if remove in {"delete", "cancel-resubmit"}:
            fresh = submit(client, headers, project, run, revision, key="new-plan", mode="live",
                           confirmation=confirmation)
        else:
            rows = deliveries(client, original["id"], status="withdrawn")["items"]
            assert all(row["can_resend"] for row in rows)
            fresh = edit_delivery(client, headers, first.json(), rows[0], "resend")
        assert fresh.status_code == 202, fresh.text
        new_task = fresh.json()
        assert new_task["checkpoint"]["publication"] == "pending"
        [pending] = deliveries(client, new_task["id"], status="pending")["items"]
        assert pending["status"] == "pending"
        assert new_task["progress"]["withdrawn"] == int(remove == "cancel")
        withdrawn = deliveries(client, new_task["id"], status="withdrawn")
        assert withdrawn["total_count"] == int(remove == "cancel")
        assert all(row["id"] != pending["id"] for row in withdrawn["items"])
        assert status(client, project) == "waiting"
        if remove == "cancel-resubmit":
            [withdrawn] = deliveries(client, original["id"], status="withdrawn")["items"]
            blocked = edit_delivery(client, headers, first.json(), withdrawn, "resend")
            assert blocked.status_code == 409 and blocked.json()["error"]["code"] == "send_active"
        previous = platform.times[BVIDS[0]]
        platform.times[BVIDS[0]] += 60
        clock.now = previous - 10
        check(client)
        clock.now = previous + 5
        check(client)
        assert not sender.calls
        clock.now = platform.times[BVIDS[0]] + 5
        check(client)
        check(client)
        wait_task(client, new_task["id"], "succeeded")
        assert [work.delivery_id for work in sender.calls] == [pending["id"]]


@pytest.mark.parametrize("case", ["scheduled", "resend", "public", "unknown"])
def test_restore_lost_plan_from_frozen_batch(setup, case):
    clock, platform, open_test_client, _ = setup
    sender = ScriptedSender()
    with open_test_client(sender) as client:
        headers = initialize(client)
        original, (project, run, revision, confirmation) = stage(client, headers, create(client, headers), 101)
        cancelled = control(client, headers, original, "send-cancel").json()
        with client.app.state.tasks.database(write=True) as repository:
            repository.delete_publication(project)
        assert client.get(f"{API}/projects/{project}").json()["preload_publish_at"] is None

        if case == "public":
            platform.public.add(BVIDS[0])
        elif case == "unknown":
            platform.public_http_error = True

        if case == "resend":
            [row] = deliveries(client, original["id"], status="withdrawn")["items"]
            response = edit_delivery(client, headers, cancelled, row, "resend")
        else:
            def send(key):
                return submit(client, headers, project, run, revision, key=key, mode="live",
                              confirmation=confirmation)

            if case == "scheduled":
                with ThreadPoolExecutor(max_workers=3) as pool:
                    requests = list(pool.map(send, ["restore", "restore", "another"]))
                accepted = [entry for entry in requests if entry.status_code == 202]
                rejected = [entry for entry in requests if entry.status_code == 409]
                assert len(accepted) + len(rejected) == 3 and accepted and rejected
                assert len({entry.json()["id"] for entry in accepted}) == 1
                assert all(entry.json()["error"]["code"] == "send_active" for entry in rejected)
                response = accepted[0]
                winner = "restore" if requests[0].status_code == 202 else "another"
                assert send(winner).json()["id"] == response.json()["id"]
            else:
                response = send("restore")
        if case == "unknown":
            assert response.status_code == 502
            assert response.json()["error"]["retryable"]
            assert not sender.calls
            assert not client.get(f"{API}/projects/{project}/inputs").json()["send_in_queue"]
            platform.public_http_error = False
            response = send("restore")
        assert response.status_code == 202, response.text
        task = response.json()
        if case == "public":
            assert task["checkpoint"]["publication"] is None
        else:
            assert task["checkpoint"]["publication"] == "pending"
            assert status(client, project) == "waiting"
            assert not sender.calls
            clock.now = platform.times[BVIDS[0]] + 5
            check(client)
            check(client)
        wait_task(client, task["id"], "succeeded")
        assert [work.task_id for work in sender.calls] == [task["id"]]


def test_retry_rejected_delivery_after_dispatch_uses_normal_queue(setup):
    clock, platform, open_test_client, _ = setup
    sender = ScriptedSender("confirmed", "rejected", "rejected", "confirmed")
    with open_test_client(sender) as client:
        headers = initialize(client)
        task, _ = stage(client, headers, create(client, headers), 101, count=2)
        clock.now = platform.times[BVIDS[0]] - 10
        check(client)
        clock.now += 15
        check(client)
        failed = wait_task(client, task["id"], "failed")
        [row] = deliveries(client, task["id"], status="failed")["items"]
        assert row["can_resend"]
        response = edit_delivery(client, headers, failed, row, "resend")
        assert response.status_code == 202
        assert response.json()["checkpoint"]["publication"] is None
        assert response.json()["progress"]["failed"] == 0
        wait_task(client, task["id"], "succeeded")
        assert len(sender.calls) == 4
        assert not platform.probes


def test_in_flight_schedule_check_cannot_update_reattached_batch(setup, monkeypatch):
    clock, platform, open_test_client, _ = setup
    sender = ScriptedSender()
    with open_test_client(sender) as client:
        headers = initialize(client)
        task, (project, _, _, _) = stage(client, headers, create(client, headers), 101)
        publish_at = platform.times[BVIDS[0]]
        clock.now = publish_at - 10
        entered, release = Event(), Event()

        async def stale_schedule(*_):
            entered.set()
            while not release.is_set():
                await asyncio.sleep(0.01)
            return ArchivePublication(publish_at + 60)

        with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as pool:
            patch.setattr(client.app.state.preload.source, "publication_time", stale_schedule)
            checking = pool.submit(check, client)
            try:
                assert entered.wait(5)
                cancelled = control(client, headers, task, "send-cancel").json()
                [row] = deliveries(client, task["id"], status="withdrawn")["items"]
                assert edit_delivery(client, headers, cancelled, row, "resend").status_code == 202
            finally:
                release.set()
            checking.result(timeout=5)

        assert client.get(f"{API}/projects/{project}").json()["preload_publish_at"] == publish_at
        assert not sender.calls
        clock.now = publish_at + 5
        platform.times[BVIDS[0]] = 0
        platform.public.add(BVIDS[0])
        check(client)
        check(client)
        wait_task(client, task["id"], "succeeded")
        assert len(sender.calls) == 1
        assert platform.probes == [BVIDS[0]]


def test_refresh_reschedules_only_when_creator_time_changes(setup):
    clock, platform, open_test_client, _ = setup
    sender = ScriptedSender()
    with open_test_client(sender) as client:
        headers = initialize(client)
        task, (project, _, _, _) = stage(client, headers, create(client, headers), 101)
        original = platform.times[BVIDS[0]]

        unchanged = control(client, headers, task, "publication-refresh").json()
        assert unchanged == {"task": task, "publish_at": original, "outcome": "unchanged"}
        for offset in (-40, 45):
            publish_at = original + offset
            platform.times[BVIDS[0]] = publish_at
            result = control(client, headers, task, "publication-refresh").json()
            assert result["outcome"] == "rescheduled" and result["publish_at"] == publish_at
            assert result["task"]["version"] == task["version"] + 1
            task = result["task"]
            assert client.get(f"{API}/projects/{project}").json()["preload_publish_at"] == publish_at

        platform.detail_http_error = True
        assert control(client, headers, task, "publication-refresh").status_code == 502
        assert client.get(f"{API}/tasks/{task['id']}").json() == task
        platform.detail_http_error = False
        checks = platform.detail_checks
        clock.now = publish_at - 11
        check(client)
        assert platform.detail_checks == checks
        clock.now += 1
        check(client)
        assert platform.detail_checks == checks + 1
        assert not sender.calls and not platform.probes


def test_elapsed_dtime_only_confirms_publication_when_the_part_is_visible(setup):
    clock, platform, open_test_client, _ = setup
    with open_test_client(ScriptedSender()) as client:
        headers = initialize(client)
        task, _ = stage(client, headers, create(client, headers), 101)
        platform.times[BVIDS[0]] = clock.now - 2
        rescheduled = control(client, headers, task, "publication-refresh").json()
        assert rescheduled["outcome"] == "rescheduled"
        platform.public.add(BVIDS[0])
        published = control(client, headers, rescheduled["task"], "publication-refresh").json()
        assert published["outcome"] == "published"
        assert published["publish_at"] == clock.now
        assert platform.probes == [BVIDS[0], BVIDS[0]]


@pytest.mark.parametrize("send", [True, False])
def test_manual_publication_decision_survives_restart_and_only_changes_its_batch(setup, send):
    clock, platform, open_test_client, _ = setup
    sender = ScriptedSender()
    with open_test_client(sender) as client:
        headers = initialize(client)
        task, (project, _, _, _) = stage(client, headers, create(client, headers), 101)
        other, (other_project, _, _, _) = stage(client, headers, create(client, headers, BVIDS[1]), 201)
        platform.creator_published[BVIDS[0]] = clock.now - 1
        result = control(client, headers, task, "publication-refresh")
        assert result.status_code == 200, result.text
        published = result.json()
        assert published["outcome"] == "published"
        assert published["publish_at"] == clock.now - 1
        assert status(client, project) == "awaiting_decision"
        assert client.get(f"{API}/preload/overdue").json() is None
        assert control(client, headers, task, "publication-refresh").status_code == 409
        check(client)
        assert not sender.calls

    with open_test_client(sender) as client:
        headers = connect_session(client)
        assert status(client, project) == "awaiting_decision"
        checks = platform.detail_checks
        repeated = control(client, headers, published["task"], "publication-refresh").json()
        assert repeated == published and platform.detail_checks == checks
        url = f"{API}/tasks/{task['id']}/publication-decision"
        body = {"expected_version": published["task"]["version"], "send": send}
        decision = client.post(url, headers=headers, json=body)
        assert decision.status_code == 200, decision.text
        next_task = decision.json()
        assert next_task["id"] == task["id"]
        assert client.post(url, headers=headers, json=body).status_code == 409
        assert status(client, other_project) == "waiting"
        assert client.get(f"{API}/tasks/{other['id']}").json() == other
        if send:
            assert next_task["checkpoint"]["publication"] == "dispatch"
        else:
            assert next_task["state"] == "paused"
            assert next_task["checkpoint"]["publication"] is None
            assert next_task["progress"] == task["progress"]
            assert status(client, project) is None
            assert not sender.calls
            with client.app.state.tasks.database() as repository:
                assert repository.publication(project) is None
                assert repository.unpublished_batch(project) is None
                assert repository.has_project_send_in_queue(project)
                assert repository.send_queue_head(ACTOR.id).id == task["id"]
            assert control(client, headers, next_task, "resume").status_code == 202
        wait_task(client, task["id"], "succeeded")
        assert [work.task_id for work in sender.calls] == [task["id"]]
        assert not platform.probes


def test_automatic_check_dispatches_early_publication_without_confirmation(setup):
    clock, platform, open_test_client, _ = setup
    sender = ScriptedSender()
    with open_test_client(sender) as client:
        headers = initialize(client)
        task, _ = stage(client, headers, create(client, headers), 101)
        clock.now = platform.times[BVIDS[0]] - 10
        platform.creator_published[BVIDS[0]] = clock.now
        check(client)
        wait_task(client, task["id"], "succeeded")
        assert client.get(f"{API}/preload/overdue").json() is None
        assert [work.task_id for work in sender.calls] == [task["id"]]
        assert not platform.probes


def test_publication_rechecks_account_level_before_first_request(setup):
    clock, platform, open_test_client, _ = setup
    sender = ScriptedSender()
    platform.account_level = 3
    with open_test_client(sender) as client:
        headers = initialize(client)
        task, _ = stage(client, headers, create(client, headers), 101, count=2)
        assert task["progress"]["done"] == 0
        platform.account_level = 2
        clock.now = platform.times[BVIDS[0]] - 10
        platform.creator_published[BVIDS[0]] = clock.now
        check(client)
        done = wait_task(client, task["id"], "succeeded")
        assert not sender.calls
        assert not done["checkpoint"]["publication_first_pending"]
        assert done["progress"]["skipped"] == 2 and done["progress"]["failed"] == 0
        skipped = deliveries(client, task["id"], status="skipped")["items"]
        assert len(skipped) == 2
        assert all(row["error_code"] == "insufficient_account_level" and not row["attempts"] for row in skipped)


def test_pending_manual_confirmation_allows_other_batches_and_remembers_deferred_dispatch(setup, monkeypatch):
    clock, platform, open_test_client, _ = setup
    sender = ScriptedSender()
    with open_test_client(sender) as client:
        headers = initialize(client)
        task, (project, _, _, _) = stage(client, headers, create(client, headers), 101)
        other, _ = stage(client, headers, create(client, headers, BVIDS[1]), 201)
        platform.creator_published[BVIDS[0]] = clock.now
        refreshed = control(client, headers, task, "publication-refresh").json()

        clock.now = platform.times[BVIDS[1]] - 10
        platform.creator_published[BVIDS[1]] = clock.now
        check(client)
        wait_task(client, other["id"], "succeeded")
        assert status(client, project) == "awaiting_decision"
        assert [work.task_id for work in sender.calls] == [other["id"]]

        with monkeypatch.context() as patch:
            patch.setattr(Sending, "activate_publication", lambda *_: False)
            decision = client.post(f"{API}/tasks/{task['id']}/publication-decision", headers=headers, json={
                "expected_version": refreshed["task"]["version"], "send": True,
            })
            assert decision.status_code == 200, decision.text
            assert decision.json()["checkpoint"]["publication"] == "pending"
        assert status(client, project) == "blocked"
        assert [work.task_id for work in sender.calls] == [other["id"]]

    with open_test_client(sender) as client:
        connect_session(client)
        assert client.get(f"{API}/preload/overdue").json() is None
        check(client)
        wait_task(client, task["id"], "succeeded")
        assert [work.task_id for work in sender.calls] == [other["id"], task["id"]]


def test_manual_refresh_claims_publication_before_concurrent_automatic_check(setup, monkeypatch):
    clock, platform, open_test_client, _ = setup
    sender = ScriptedSender()
    with open_test_client(sender) as client:
        headers = initialize(client)
        task, (project, _, _, _) = stage(client, headers, create(client, headers), 101)
        clock.now = platform.times[BVIDS[0]] - 10
        entered, release = Event(), Event()

        async def published(*_):
            if not entered.is_set():
                entered.set()
                while not release.is_set():
                    await asyncio.sleep(0.01)
            return ArchivePublication(clock.now, published=True)

        monkeypatch.setattr(client.app.state.preload.source, "publication_time", published)
        with ThreadPoolExecutor(max_workers=1) as pool:
            automatic = pool.submit(check, client)
            try:
                assert entered.wait(5)
                result = control(client, headers, task, "publication-refresh").json()
                assert result["outcome"] == "published"
            finally:
                release.set()
            automatic.result(timeout=5)
        assert status(client, project) == "awaiting_decision"
        assert not sender.calls
        url = f"{API}/tasks/{task['id']}/publication-decision"
        assert client.post(url, headers=headers, json={
            "expected_version": result["task"]["version"], "send": True,
        }).status_code == 200
        check(client)
        wait_task(client, task["id"], "succeeded")
        assert [work.task_id for work in sender.calls] == [task["id"]]


def test_catalog_marks_existing_parts_and_rejects_duplicate_create(setup):
    clock, platform, open_test_client, _ = setup
    with open_test_client(ScriptedSender()) as client:
        headers = initialize(client)
        url = f"{API}/preload/parts"
        assert len(client.get(url).json()) == 6
        project = create(client, headers, page=2)
        entries = client.get(url).json()
        assert [(item["part"]["bvid"], item["part"]["page"]) for item in entries if item["already_created"]] == [(BVIDS[0], 2)]
        assert client.get(f"{API}/projects/{project}").json()["preload_publish_at"] == clock.now + 120
        duplicate = client.post(f"{API}/preload/projects", json={"bvid": BVIDS[0], "page": 2}, headers=headers)
        assert (duplicate.status_code, duplicate.json()["error"]["message"]) == (409, "项目已创建")
        platform.times.clear()
        assert client.get(url).json() == []


def test_preload_projects_freeze_repost_notice_at_creation(setup):
    _, _, open_test_client, _ = setup
    with open_test_client(ScriptedSender()) as client:
        headers = initialize(client)
        original = create(client, headers)
        settings = f"{API}/settings"
        assert client.put(settings, headers=headers, json={"sending": {
            "repost_notice_enabled": False, "repost_notice_text": "预装合成声明",
        }}).status_code == 200
        disabled = create(client, headers, page=2)
        assert client.put(settings, headers=headers, json={"sending": {"repost_notice_enabled": True}}).status_code == 200
        custom = create(client, headers, bvid=BVIDS[1])
        with client.app.state.projects.database() as repository:
            assert [repository.project_repost_notice_text(project) for project in (original, disabled, custom)] == [
                NOTICE, None, "预装合成声明",
            ]


@pytest.mark.parametrize(("outcome", "item_delay"), [("blocked", 0), ("rejected", 0), ("rejected", 90), ("limited", 0)])
def test_schedule_change_dispatch_and_first_delivery_retry(setup, outcome, item_delay):
    clock, platform, open_test_client, _ = setup
    result = SendResult(outcome=outcome, error_code="bilibili_access_denied" if outcome == "blocked" else None,
                        retry_after_seconds=35 if outcome == "limited" else None)
    sender = ScriptedSender(result)
    with open_test_client(sender) as client:
        headers = initialize(client)
        if item_delay:
            assert client.put(f"{API}/settings/sending", headers=headers, json={
                "item_min_seconds": item_delay, "item_max_seconds": item_delay, "rate_limit_seconds": 0,
            }).status_code == 200
        project = create(client, headers)
        task, _ = stage(client, headers, project, 101)
        original = platform.times[BVIDS[0]]
        platform.times[BVIDS[0]] += 60
        clock.now = original - 11
        check(client)
        assert platform.detail_checks == 0
        clock.now += 1
        check(client)
        assert platform.detail_checks == 1
        assert client.get(f"{API}/projects/{project}").json()["preload_publish_at"] == original + 60
        clock.now = original + 50
        check(client)
        assert platform.detail_checks == 2
        clock.now = original + 64
        check(client)
        assert not sender.calls
        clock.now += 1
        check(client)
        retry = wait_task(client, task["id"], "backoff")
        deadline = int(datetime.fromisoformat(retry["next_attempt_at"]).timestamp())
        if outcome == "limited":
            assert deadline == clock.now + 35
            assert retry["checkpoint"]["publication_retry_at"] is None
        else:
            assert deadline == clock.now + max(60, item_delay)
            assert int(datetime.fromisoformat(retry["checkpoint"]["publication_retry_at"]).timestamp()) == clock.now + 60
            paused = control(client, headers, retry, "pause").json()
            resumed = control(client, headers, paused, "resume").json()
            assert resumed["next_attempt_at"] == retry["next_attempt_at"]
        clock.now = deadline - 1
        check(client)
        assert len(sender.calls) == 1
        clock.now = deadline
        wait_task(client, task["id"], "succeeded")
        assert [work.delivery_id for work in sender.calls] == [sender.calls[0].delivery_id] * 2
        assert not platform.probes


@pytest.mark.parametrize(("outcome", "interruption"), [
    ("confirmed", "after_receipt"), ("confirmed", "in_flight"), ("confirmed", "manual_pause"),
    ("skip", "after_receipt"), ("retry", "after_receipt"), ("cancel", "after_receipt"),
])
def test_unknown_first_delivery_requires_a_versioned_decision(setup, outcome, interruption):
    clock, platform, open_test_client, _ = setup
    entered, released = Event(), Event()

    async def first_receipt():
        entered.set()
        if interruption == "in_flight":
            await asyncio.Future()
        if interruption == "manual_pause":
            assert await asyncio.to_thread(released.wait, 5)
        return SendResult(outcome="unknown")

    sender = ScriptedSender(first_receipt)
    with open_test_client(sender) as client:
        headers = initialize(client)
        assert client.put(f"{API}/settings/sending", headers=headers, json={
            "item_min_seconds": 11, "item_max_seconds": 11, "rate_limit_seconds": 0,
        }).status_code == 200
        project = create(client, headers)
        task, _ = stage(client, headers, project, 101, count=2)
        task_id = task["id"]
        first, second = deliveries(client, task_id, status="active")["items"]
        if outcome == "retry":
            # Bring back an earlier row after adjudication to challenge the first-delivery ordering.
            assert edit_delivery(client, headers, task, first, "withdraw").status_code == 200
            first, second = second, first
        clock.now = platform.times[BVIDS[0]] + 5
        check(client)
        check(client)
        assert entered.wait(5)
        if interruption == "manual_pause":
            try:
                running = wait_task(client, task_id, "running")
                assert control(client, headers, running, "pause").json()["state"] == "pausing"
            finally:
                released.set()
        if interruption != "in_flight":
            assert wait_task(client, task_id, "paused")["progress"]["unknown"] == 1

    with open_test_client(sender) as client:
        headers = connect_session(client)
        paused = wait_task(client, task_id, "paused")
        assert paused["checkpoint"]["publication_first_pending"]
        assert paused["checkpoint"]["publication_first_delivery_id"] == first["id"]
        project_status = client.get(f"{API}/projects/{project}").json()
        assert project_status["send_needs_review"] and not project_status["activity"]["running"]
        [unknown] = deliveries(client, task_id, status="unknown")["items"]
        assert unknown["id"] == first["id"] and len(unknown["attempts"]) == 1
        assert client.app.state.tasks.next_send_work(()) is None
        assert len(sender.calls) == 1
        resume_all = f"{API}/send-queue/resume-interrupted"
        assert client.post(resume_all, headers=headers).json() == 0
        response = client.post(resume_all, headers=headers, json={
            "task_id": task_id, "expected_version": paused["version"],
        })
        assert response.status_code == 409 and response.json()["error"]["code"] == "delivery_unknown"
        response = control(client, headers, paused, "resume")
        assert response.status_code == 409 and response.json()["error"]["code"] == "delivery_unknown"
        if outcome == "cancel":
            cancelled = control(client, headers, paused, "send-cancel").json()
            assert cancelled["state"] == "cancelled" and cancelled["progress"]["withdrawn"] == 1
            assert not cancelled["checkpoint"]["publication_first_pending"]
            assert resolve(client, headers, cancelled, unknown, "retry").status_code == 409
            assert resolve(client, headers, cancelled, unknown, "confirmed").status_code == 200
            assert wait_task(client, task_id, "cancelled")["progress"]["unknown"] == 0
            assert len(sender.calls) == 1
            return
        stale = paused | {"version": paused["version"] - 1}
        assert resolve(client, headers, stale, unknown, outcome).status_code == 409
        assert resolve(client, headers, paused, unknown, outcome).status_code == 200
        if outcome != "confirmed" or interruption == "manual_pause":
            paused = wait_task(client, task_id, "paused", after_version=paused["version"])
            if outcome == "retry":
                edited = edit_delivery(client, headers, paused, second, "resend")
                assert edited.status_code == 202 and edited.json()["state"] == "paused"
                paused = edited.json()
            else:
                clock.now += 11
                assert client.app.state.tasks.next_send_work(()) is None
                assert len(sender.calls) == 1
            assert control(client, headers, paused, "resume").status_code == 202
        if interruption != "manual_pause" and outcome != "skip":
            waiting = wait_task(client, task_id, "backoff")
            assert int(datetime.fromisoformat(waiting["next_attempt_at"]).timestamp()) == clock.now + 11
            clock.now += 10
            assert client.app.state.tasks.next_send_work(()) is None
            assert len(sender.calls) == 1
            clock.now += 1
        if outcome == "retry":
            wait_task(client, task_id, "backoff", after_version=waiting["version"])
            clock.now += 11
        done = wait_task(client, task_id, "succeeded")
        assert done["progress"]["unknown"] == 0 and done["progress"]["done"] == 2
        assert done["progress"]["skipped"] == int(outcome == "skip")
        assert not done["checkpoint"]["publication_first_pending"]
        expected = [first["id"], first["id"], second["id"]] if outcome == "retry" else [first["id"], second["id"]]
        assert [work.delivery_id for work in sender.calls] == expected


@pytest.mark.parametrize("history", [
    "left_pending", "prior_crash", "prior_crash_reconciled", "prior_crash_reconciled_in_flight",
    "manual_pause", "other_unknown", "other_reconciled",
    "first_reconciled", "first_confirmed", "terminal",
])
def test_restart_repairs_only_an_unresolved_legacy_first_receipt(setup, monkeypatch, history):
    clock, platform, open_test_client, _ = setup
    first_pending, release = Event(), Event()
    reconciled_crash = history in {"prior_crash_reconciled", "prior_crash_reconciled_in_flight"}
    later_in_flight = history == "prior_crash_reconciled_in_flight"

    async def manually_paused_receipt():
        first_pending.set()
        assert await asyncio.to_thread(release.wait, 5)
        return SendResult(outcome="unknown")

    async def lost_ordinary_receipt():
        first_pending.set()
        await asyncio.Future()

    if history == "manual_pause":
        sender = ScriptedSender(manually_paused_receipt)
    elif later_in_flight:
        sender = ScriptedSender("unknown", lost_ordinary_receipt)
    else:
        sender = ScriptedSender("confirmed" if history == "first_confirmed" else "unknown",
                                "confirmed" if history == "terminal" else "unknown")
    count = 2 if history in {"left_pending", "prior_crash", "manual_pause", "terminal"} else 3
    settle_unknown = Sending._unknown

    def forget_first_receipt(self, repository, record, delivery, *args, **kwargs):
        checkpoint = record.task.checkpoint
        if checkpoint.publication_first_pending:
            record.task = record.task.model_copy(update={
                "checkpoint": checkpoint.model_copy(update={"publication_first_pending": False}),
            })
        return settle_unknown(self, repository, record, delivery, *args, **kwargs)

    with monkeypatch.context() as legacy:
        legacy.setattr(Sending, "_unknown", forget_first_receipt)
        with open_test_client(sender, count) as client:
            headers = initialize(client)
            assert client.put(f"{API}/settings/sending", headers=headers, json={
                "item_min_seconds": 11, "item_max_seconds": 11, "rate_limit_seconds": 0,
            }).status_code == 200
            task, _ = stage(client, headers, create(client, headers), 101, count=count)
            task_id = task["id"]
            clock.now = platform.times[BVIDS[0]] + 5
            check(client)
            check(client)
            if history == "manual_pause":
                try:
                    assert first_pending.wait(5)
                    running = wait_task(client, task_id, "running")
                    assert control(client, headers, running, "pause").json()["state"] == "pausing"
                finally:
                    release.set()
                old = wait_task(client, task_id, "paused")
            else:
                old = wait_task(client, task_id, "backoff")
                if history not in {"left_pending", "prior_crash"} and not reconciled_crash:
                    clock.now += 11
                    old = wait_task(client, task_id, "needs_review" if history == "terminal" else "backoff",
                                    after_version=old["version"])
            assert not old["checkpoint"]["publication_first_pending"]
            first, second, *_ = deliveries(client, task_id)["items"]
            if history == "first_reconciled":
                assert resolve(client, headers, old, first, "confirmed").status_code == 200
            if history == "prior_crash" or reconciled_crash:
                # Old crash recovery stored the unknown with a pause and left its first marker set.
                with client.app.state.tasks.database(write=True) as repository:
                    row = repository.session.scalar(select(TaskRow).where(TaskRow.id == task_id))
                    event = repository.session.get(TaskEventRow, (task_id, old["version"]))
                    row.state, row.error = "paused", UNKNOWN.model_dump(mode="json")
                    row.checkpoint = {**row.checkpoint, "publication_first_pending": True}
                    event.snapshot = {**event.snapshot, "state": row.state, "error": row.error,
                                      "checkpoint": row.checkpoint}
                if reconciled_crash:
                    assert resolve(client, headers, old, first, "confirmed").status_code == 200
                if later_in_flight:
                    clock.now += 11
                    assert first_pending.wait(5)

    # Only the first two already recorded requests are generated by the old worker.
    sender = ScriptedSender("unknown") if history == "prior_crash_reconciled" else ScriptedSender()
    with open_test_client(sender, count) as client:
        headers = connect_session(client)
        if history == "terminal":
            assert wait_task(client, task_id, "needs_review")["version"] == old["version"]
            assert not sender.calls
            return
        paused = wait_task(client, task_id, "paused")
        if history in {"first_reconciled", "first_confirmed"} or reconciled_crash:
            assert not paused["checkpoint"].get("publication_first_needs_review")
            assert not paused["checkpoint"]["publication_first_pending"]
            assert paused["error"]["code"] == ("delivery_unknown" if later_in_flight else "interrupted")
            assert control(client, headers, paused, "resume").status_code == 202
            if history == "prior_crash_reconciled":
                waiting = wait_task(client, task_id, "backoff")
                clock.now += 11
                waiting = wait_task(client, task_id, "backoff", after_version=waiting["version"])
                assert waiting["progress"]["unknown"] == 1
                assert not waiting["checkpoint"].get("publication_first_needs_review")
                clock.now += 11
                wait_task(client, task_id, "needs_review")
            elif later_in_flight:
                assert paused["progress"]["unknown"] == 1
                clock.now += 11
                wait_task(client, task_id, "needs_review")
            return
        assert paused["checkpoint"]["publication_first_needs_review"]
        assert paused["checkpoint"]["publication_first_delivery_id"] == first["id"]
        assert control(client, headers, paused, "resume").json()["error"]["code"] == "delivery_unknown"
        client.app.state.tasks.recover()
        assert wait_task(client, task_id, "paused")["version"] == paused["version"]
        if history == "other_reconciled":
            assert resolve(client, headers, paused, second, "confirmed").status_code == 200
            paused = wait_task(client, task_id, "paused", after_version=paused["version"])
            assert paused["checkpoint"]["publication_first_needs_review"]
        outcome = "retry" if history == "other_unknown" else "confirmed"
        assert resolve(client, headers, paused, first, outcome).status_code == 200
        if history in {"manual_pause", "other_unknown"}:
            paused = wait_task(client, task_id, "paused", after_version=paused["version"])
            assert not paused["checkpoint"].get("publication_first_needs_review")
            assert client.app.state.tasks.next_send_work(()) is None
            assert control(client, headers, paused, "resume").status_code == 202
        waiting = wait_task(client, task_id, "backoff")
        clock.now += 11
        if history == "other_unknown":
            wait_task(client, task_id, "backoff", after_version=waiting["version"])
            assert [work.delivery_id for work in sender.calls] == [first["id"]]
            clock.now += 11
        state = "needs_review" if history == "other_unknown" else "succeeded"
        wait_task(client, task_id, state)


@pytest.mark.parametrize("repeated_rejection", [False, True])
def test_exhausted_first_delivery_returns_batch_to_manual(setup, monkeypatch, repeated_rejection):
    clock, platform, open_test_client, _ = setup
    monkeypatch.setattr("danmaku.application.sending.service.LIVE_FAILURE_COOLDOWN_SECONDS", 120)
    blocked = SendResult(outcome="blocked", error_code="bilibili_access_denied")
    outcomes = ["rejected"] * 3 if repeated_rejection else [blocked, "rejected", blocked]
    sender = ScriptedSender(*outcomes)
    with open_test_client(sender) as client:
        headers = initialize(client)
        task, (project, run, revision, confirmation) = stage(client, headers, create(client, headers), 101, count=2)
        clock.now = platform.times[BVIDS[0]] + 5
        check(client)
        check(client)
        version = 0
        for attempts in (1, 2):
            waiting = wait_task(client, task["id"], "backoff", after_version=version)
            version = waiting["version"]
            assert int(datetime.fromisoformat(waiting["next_attempt_at"]).timestamp()) == clock.now + 60
            clock.now += 59
            check(client)
            assert len(sender.calls) == attempts
            clock.now += 1
        final = wait_task(client, task["id"], "cancelled")
        assert final["checkpoint"]["publication"] == "returned"
        assert final["progress"]["withdrawn"] == 2
        assert len(sender.calls) == 3
        assert len({work.delivery_id for work in sender.calls}) == 1
        assert not client.get(f"{API}/projects/{project}/inputs").json()["send_in_queue"]
        manual = submit(client, headers, project, run, revision, key="manual", mode="live", confirmation=confirmation)
        assert manual.status_code == 202
        if repeated_rejection:
            waiting = wait_task(client, manual.json()["id"], "backoff")
            assert waiting["error"]["code"] == "send_repeated_failures"
            assert int(datetime.fromisoformat(waiting["next_attempt_at"]).timestamp()) == clock.now + 120
            clock.now += 119
            assert client.app.state.tasks.next_send_work(()) is None and len(sender.calls) == 3
            clock.now += 1
        wait_task(client, manual.json()["id"], "succeeded")


@pytest.mark.parametrize("release", ["cancel", "prioritize", "cancel_after_secondary"])
def test_rejected_publication_first_preserves_uid_cooldown_after_queue_change(setup, release):
    clock, platform, open_test_client, _ = setup
    sender = ScriptedSender("rejected")
    with open_test_client(sender) as client:
        headers = initialize(client)
        assert client.put(f"{API}/settings/sending", headers=headers, json={
            "item_min_seconds": 22, "item_max_seconds": 22, "rate_limit_seconds": 0,
        }).status_code == 200
        secondary_first = release == "cancel_after_secondary"
        if secondary_first:
            save_secondary(client, 3)
            enable_dual(client, headers)
        staged, _ = stage(client, headers, create(client, headers), 101, count=2 if secondary_first else 1)
        if secondary_first:
            [primary] = deliveries(client, staged["id"], status="active", account_role="primary")["items"]
            assert edit_delivery(client, headers, staged, primary, "withdraw").status_code == 200
        clock.now = platform.times[BVIDS[0]] + 5
        check(client)
        check(client)
        retry = wait_task(client, staged["id"], "backoff")
        work = sender.calls[0]
        with client.app.state.tasks.database() as repository:
            attempt = repository.delivery(staged["id"], work.delivery_id).attempts[0]
            assert attempt.outcome == "rejected" and attempt.account_id == work.account_id
            assert work.account_id == (SECONDARY if secondary_first else ACCOUNT)
            assert attempt.pacing_wait_seconds == 22
            cooldown = repository.live_cooldown(work.account_id)
            assert int(cooldown.deadline.timestamp()) == clock.now + 22
            assert cooldown.consecutive_failures == 1
            if secondary_first:
                assert repository.live_cooldown(ACCOUNT) is None
        normal = client.post(f"{API}/projects?source=bilibili", headers=headers, json={
            "target_bvid": "BV0000000021", "target_page": 1,
        }).json()["id"]
        ordinary, _ = stage(client, headers, normal, 72001)
        if release != "prioritize":
            assert control(client, headers, retry, "send-cancel").status_code == 202
        else:
            response = client.post(f"{API}/tasks/{ordinary['id']}/send-priority", headers=headers, json={
                "expected_version": ordinary["version"], "confirmed_preload_task_id": staged["id"],
            })
            assert response.status_code == 202
        if not secondary_first:
            waiting = wait_task(client, ordinary["id"], "backoff")
            assert int(datetime.fromisoformat(waiting["next_attempt_at"]).timestamp()) == clock.now + 22
            clock.now += 21
            assert client.app.state.tasks.next_send_work(()) is None and len(sender.calls) == 1
            clock.now += 1
        wait_task(client, ordinary["id"], "succeeded")
        assert [work.task_id for work in sender.calls] == [staged["id"], ordinary["id"]]
        assert sender.calls[-1].account_id == ACCOUNT


@pytest.mark.parametrize("send", [True, False])
def test_missed_publications_wait_for_decision_and_keep_schedule_order(setup, send):
    clock, platform, open_test_client, _ = setup
    sender = ScriptedSender()
    # The earliest publication is created second, and shares its time with the third project.
    platform.times[BVIDS[0]] += 40
    with open_test_client(sender) as client:
        headers = initialize(client)
        projects = [create(client, headers, bvid) for bvid in BVIDS]
        tasks = [stage(client, headers, project, (index + 1) * 100 + 1)[0]
                 for index, project in enumerate(projects)]
        assert client.get(f"{API}/preload/overdue").json() is None
    clock.now = platform.times[BVIDS[1]] + 1
    platform.public.update(BVIDS)
    with open_test_client(sender) as client:
        headers = connect_session(client)
        overdue_url = f"{API}/preload/overdue"
        assert client.get(overdue_url).json() == tasks[1]["id"]
        assert status(client, projects[1]) == "blocked"
        assert status(client, projects[0]) == "waiting"
        check(client)
        assert not sender.calls
        if send:
            platform.logged_in = False
            decision = {"task_id": tasks[1]["id"], "send": True}
            assert client.post(overdue_url, json=decision, headers=headers).json()["error"]["code"] == "bilibili_credential_rejected"
            assert client.get(overdue_url).json() == tasks[1]["id"]
            platform.logged_in = True
        assert client.post(overdue_url, json={"task_id": tasks[1]["id"], "send": send},
                           headers=headers).status_code == 204
        assert client.get(overdue_url).json() is None
        if send:
            for index in (1, 2, 0):
                clock.now = max(clock.now, platform.times[BVIDS[index]] + 5)
                check(client)
                check(client)
                wait_task(client, tasks[index]["id"], "succeeded")
            assert [work.task_id for work in sender.calls] == [tasks[i]["id"] for i in (1, 2, 0)]
        else:
            for task in tasks:
                final = wait_task(client, task["id"], "cancelled")
                assert final["checkpoint"]["publication"] == "returned"
            assert not sender.calls


def test_scheduled_inserts_at_delivery_boundary_and_manual_priority_requires_confirmation(setup):
    clock, platform, open_test_client, _ = setup
    ordinary_started, release_ordinary = Event(), Event()
    scheduled_started, release_scheduled = Event(), Event()

    async def block(started, release):
        started.set()
        assert await asyncio.to_thread(release.wait, 15)
        return SendResult(outcome="confirmed", receipt="76001")

    sender = ScriptedSender(partial(block, ordinary_started, release_ordinary),
                            partial(block, scheduled_started, release_scheduled))
    with open_test_client(sender) as client:
        headers = initialize(client)
        scheduled = create(client, headers)
        planned, _ = stage(client, headers, scheduled, 101)
        other_plan, _ = stage(client, headers, create(client, headers, BVIDS[1]), 201)
        normal = client.post(f"{API}/projects?source=bilibili", headers=headers, json={
            "target_bvid": "BV0000000021", "target_page": 1,
        }).json()["id"]
        ordinary, _ = stage(client, headers, normal, 72001, count=2)
        assert ordinary_started.wait(5)
        try:
            clock.now = platform.times[BVIDS[0]] - 10
            check(client)
            check(client)
            clock.now += 15
            check(client)
            head = client.get(f"{API}/tasks/{ordinary['id']}").json()
            assert head["checkpoint"]["next_send_task_id"] == planned["id"]
            assert status(client, scheduled) == "blocked"
            release_ordinary.set()
            assert scheduled_started.wait(5)
            check(client)
            assert not platform.probes
            queued = client.get(f"{API}/tasks/{ordinary['id']}").json()
            priority = f"{API}/tasks/{ordinary['id']}/send-priority"
            body = {"expected_version": queued["version"]}
            warning = client.post(priority, json=body, headers=headers)
            assert warning.status_code == 409 and warning.json()["error"]["code"] == "preload_priority_confirmation"
            assert client.post(priority, json=body | {"confirmed_preload_task_id": planned["id"]},
                               headers=headers).status_code == 202
        finally:
            release_ordinary.set()
            release_scheduled.set()
        wait_task(client, ordinary["id"], "succeeded")
        wait_task(client, planned["id"], "succeeded")
        check(client)
        wait_task(client, other_plan["id"], "succeeded")
        assert [work.task_id for work in sender.calls] == [
            ordinary["id"], planned["id"], ordinary["id"], other_plan["id"],
        ]


def test_backend_dispatches_due_job_without_an_open_ui(setup):
    clock, platform, open_test_client, background = setup
    sender = ScriptedSender()
    background.set()
    with open_test_client(sender) as client:
        headers = initialize(client)
        task, _ = stage(client, headers, create(client, headers), 101)
        platform.public.add(BVIDS[0])
        clock.now = platform.times[BVIDS[0]] + 5
        wait_task(client, task["id"], "succeeded")
        assert [work.task_id for work in sender.calls] == [task["id"]]


def test_checked_schedule_survives_restart(setup):
    clock, platform, open_test_client, _ = setup
    sender = ScriptedSender()
    with open_test_client(sender) as client:
        headers = initialize(client)
        task, _ = stage(client, headers, create(client, headers), 101)
        clock.now = platform.times[BVIDS[0]] - 10
        check(client)
        assert platform.detail_checks == 1
    with open_test_client(sender) as client:
        connect_session(client)
        assert client.get(f"{API}/preload/overdue").json() is None
        clock.now += 15
        check(client)
        wait_task(client, task["id"], "succeeded")
        assert platform.detail_checks == 1
        assert not platform.probes


def test_publication_schema_upgrade_preserves_projects(tmp_path):
    path = tmp_path / "workbench.sqlite3"
    with open_client(tmp_path) as client:
        headers = connect_session(client)
        project = client.post(f"{API}/projects", json={"target_bvid": BVIDS[0], "target_page": 1},
                              headers=headers).json()
    with sqlite3.connect(path) as connection:
        connection.execute("DROP TABLE publications")
        connection.execute("UPDATE schema_version SET version=24")
    database = Database(path)
    try:
        database.initialize()
        with database() as repository:
            assert repository.project(ACTOR.id, project["id"]).target_bvid == BVIDS[0]
            assert repository.publication(project["id"]) is None
        with sqlite3.connect(path) as connection:
            assert connection.execute("SELECT version FROM schema_version").fetchone() == (SCHEMA_VERSION,)
        assert path.with_name("workbench.sqlite3.v24.bak").is_file()
    finally:
        database.close()


def test_publication_schema_upgrade_preserves_waiting_plan(setup, tmp_path):
    _, platform, open_test_client, _ = setup
    with open_test_client(ScriptedSender()) as client:
        headers = initialize(client)
        task, (project, _, _, _) = stage(client, headers, create(client, headers), 101)
    path = tmp_path / "workbench.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute("ALTER TABLE publications DROP COLUMN release_state")
        connection.execute("UPDATE schema_version SET version=35")
    with open_test_client(ScriptedSender()) as client:
        connect_session(client)
        assert status(client, project) == "waiting"
        with client.app.state.tasks.database() as repository:
            plan = repository.publication(project)
            assert plan.task_id == task["id"] and plan.publish_at == platform.times[BVIDS[0]]
            assert plan.release_state is None
    assert path.with_name("workbench.sqlite3.v35.bak").is_file()
