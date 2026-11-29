import asyncio
from datetime import datetime
from threading import Event
from time import monotonic, sleep

import pytest

from danmaku.domain.sending import SendResult
from test_live_sending import ACCOUNT, enable_dual, save_secondary
from test_publication import ACTOR, BVIDS, check, create, initialize, setup, stage
from test_sending import control, deliveries
from test_workbench import API, connect_session, wait_task


class HeldOrdinarySender:
    def __init__(self, secondary_result=None):
        self.calls = []
        self.entered = {role: Event() for role in ("primary", "secondary")}
        self.release = {role: Event() for role in self.entered}
        self.secondary_result = secondary_result

    async def send(self, work):
        self.calls.append(work)
        if work.target_cid == "72001" and not self.entered[work.account_role].is_set():
            self.entered[work.account_role].set()
            while not self.release[work.account_role].is_set():
                await asyncio.sleep(0.01)
            if work.account_role == "primary":
                return SendResult(outcome="unknown")
            if self.secondary_result is not None:
                return self.secondary_result
        return SendResult(outcome="confirmed", receipt=str(76000 + len(self.calls)))


def stage_ordinary(client, headers, count):
    normal = client.post(f"{API}/projects?source=bilibili", headers=headers, json={
        "target_bvid": "BV0000000021", "target_page": 1,
    })
    assert normal.status_code == 201, normal.text
    return stage(client, headers, normal.json()["id"], 72001, count=count)[0]


def release_publication(client, clock, platform, ordinary, staged):
    clock.now = platform.times[BVIDS[0]] + 5
    check(client)
    check(client)
    task = client.get(f"{API}/tasks/{ordinary}").json()
    assert task["checkpoint"]["next_send_task_id"] == staged
    assert task["checkpoint"]["priority_source"] == "publication"
    return task


@pytest.mark.parametrize("mode", ["single", "dual", "shared_limit"])
def test_publication_handoff_survives_unknown_and_preserves_cooldowns(setup, mode):
    clock, platform, open_test_client, _ = setup
    dual = mode != "single"
    shared_limit = mode == "shared_limit"
    sender = HeldOrdinarySender(
        SendResult(outcome="limited", retry_after_seconds=30, rate_limit_scope="global") if shared_limit else None,
    )
    with open_test_client(sender, item_count=3) as client:
        headers = initialize(client)
        assert client.put(f"{API}/settings/sending", headers=headers, json={
            "item_min_seconds": 12, "item_max_seconds": 12, "rate_limit_seconds": 0,
        }).is_success
        staged, _ = stage(client, headers, create(client, headers), 101)
        if dual:
            save_secondary(client, 3)
            enable_dual(client, headers)
        ordinary = stage_ordinary(client, headers, count=3 if dual else 2)
        assert sender.entered["primary"].wait(5)
        if dual:
            assert sender.entered["secondary"].wait(5)

        head = release_publication(client, clock, platform, ordinary["id"], staged["id"])
        if dual:
            assert control(client, headers, head, "pause").json()["state"] == "pausing"
        sender.release["primary"].set()
        if dual:
            deadline = monotonic() + 5
            while monotonic() < deadline:
                settling = client.get(f"{API}/tasks/{ordinary['id']}").json()
                if settling["progress"]["unknown"]:
                    break
                sleep(0.01)
            assert settling["state"] == "pausing" and settling["progress"]["unknown"] == 1
            assert settling["checkpoint"]["next_send_task_id"] == staged["id"]
            assert len(sender.calls) == 2
            sender.release["secondary"].set()

        waiting = wait_task(client, staged["id"], "backoff")
        wait_seconds = 30 if shared_limit else 12
        assert datetime.fromisoformat(waiting["next_attempt_at"]).timestamp() == clock.now + wait_seconds
        assert deliveries(client, ordinary["id"], status="unknown")["total_count"] == 1
        ordinary_state = client.get(f"{API}/tasks/{ordinary['id']}").json()
        assert ordinary_state["state"] == ("paused" if dual else "queued")
        assert ordinary_state["checkpoint"]["next_send_task_id"] is None
        with client.app.state.tasks.database() as repository:
            assert repository.send_queue_head(ACTOR.id).id == staged["id"]
            assert repository.live_cooldown(ACCOUNT).deadline.timestamp() == clock.now + 12
        clock.now += wait_seconds - 1
        assert client.app.state.tasks.next_send_work(()) is None
        assert all(work.task_id == ordinary["id"] for work in sender.calls)
        clock.now += 1
        after_first = wait_task(client, staged["id"], "backoff", after_version=waiting["version"])
        assert after_first["progress"]["done"] == 1 and sender.calls[-1].task_id == staged["id"]
        clock.now += 12
        wait_task(client, staged["id"], "succeeded")
        assert sender.calls[-1].task_id == staged["id"]


def test_publication_handoff_survives_restart_with_interrupted_ordinary_receipt(setup):
    clock, platform, open_test_client, _ = setup
    sender = HeldOrdinarySender()
    with open_test_client(sender) as client:
        headers = initialize(client)
        staged, _ = stage(client, headers, create(client, headers), 101)
        ordinary = stage_ordinary(client, headers, count=2)
        assert sender.entered["primary"].wait(5)
        release_publication(client, clock, platform, ordinary["id"], staged["id"])

    with open_test_client(sender) as restarted:
        headers = connect_session(restarted)
        pending = wait_task(restarted, staged["id"], "paused")
        interrupted = wait_task(restarted, ordinary["id"], "paused")
        assert interrupted["progress"]["unknown"] == 1
        assert interrupted["checkpoint"]["waiting_after_priority"]
        with restarted.app.state.tasks.database() as repository:
            assert repository.send_queue_head(ACTOR.id).id == staged["id"]
        assert control(restarted, headers, pending, "resume").status_code == 202
        wait_task(restarted, staged["id"], "succeeded")
        assert [work.task_id for work in sender.calls] == [ordinary["id"], staged["id"]]
