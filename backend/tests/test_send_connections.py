import asyncio
from threading import Event

import httpx
import pytest

from danmaku.adapters.bilibili_sender import BilibiliGateway, BilibiliSender
from danmaku.adapters.credentials import MemoryCredentialStore
from danmaku.application.sending.service import RetryBudget, execute_send, retry_budget
from danmaku.domain.sending import SendResult
from test_live_sending import (
    ACCOUNT, CID, CONFIRM, SECONDARY, FakeSource, account_settings, choose, enable_dual, live_clock, make_run,
    sample, save_secondary, transport,
)
from test_publication import BVIDS, check, create, initialize, setup as publication_setup, stage
from test_sending import ScriptedSender, control, deliveries, no_send_delay, submit
from test_workbench import API, connect_session, open_client, wait_task


NOT_STARTED = "bilibili_send_not_started"
EXHAUSTED = "bilibili_send_connection_retries_exhausted"
NOT_SENT = SendResult(outcome="not_sent", error_code=NOT_STARTED, post_attempted=False)


async def offline():
    return False


def prepare_batch(client, count=1):
    headers = connect_session(client)
    assert account_settings(client, headers).status_code == 200
    no_send_delay(client, headers)
    if count == 2:
        save_secondary(client, 3)
        enable_dual(client, headers)
    project, run = make_run(client, headers)
    revision = choose(client, headers, project, run, [(index, True) for index in range(count)])
    response = submit(client, headers, project, run, revision, **CONFIRM)
    assert response.status_code == 202, response.text
    return headers, response.json()["id"]


@pytest.mark.parametrize(("error", "stage", "expected"), [
    (httpx.ConnectError, "send", "not_sent"),
    (httpx.ConnectTimeout, "send", "not_sent"),
    (httpx.PoolTimeout, "send", "not_sent"),
    (httpx.ReadError, "send", "unknown"),
    (httpx.ReadTimeout, "send", "unknown"),
    (httpx.WriteError, "send", "unknown"),
    (httpx.WriteTimeout, "send", "unknown"),
    (httpx.RemoteProtocolError, "send", "unknown"),
    (httpx.TimeoutException, "send", "unknown"),
    (TimeoutError, "send", "unknown"),
    (httpx.ConnectError, "body", "unknown"),
    (httpx.ConnectTimeout, "close", "unknown"),
])
def test_post_classifies_transport_errors_by_stage(tmp_path, transport, live_clock, error, stage, expected):
    gateway, calls = transport

    class ResponseStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            if stage == "body":
                raise error("synthetic body failure")
            yield b'{"code":0,"data":{"dmid_str":"76001"}}'

        async def aclose(self):
            if stage == "close":
                raise error("synthetic close failure")

    async def reply(request):
        assert request.method == "POST"
        if stage == "send":
            raise error("synthetic transport failure")
        return httpx.Response(200, stream=ResponseStream())

    options = dict(live_source=FakeSource([sample(0)]), bilibili_transport=gateway,
                   credential_store=MemoryCredentialStore(), connection_probe=offline)
    with open_client(tmp_path, **options) as client:
        _, task_id = prepare_batch(client)
        tasks = client.app.state.tasks
        work = tasks.next_send_work(())

        async def send():
            async with httpx.AsyncClient(transport=httpx.MockTransport(reply), trust_env=False) as upstream:
                sender = BilibiliSender(client.app.state.bilibili_settings, BilibiliGateway(upstream))
                return await execute_send(sender, work)

        result = asyncio.run(send())
        assert result.outcome == expected
        assert result.post_attempted == (expected == "unknown")
        settled = tasks.settle(work, None, result)
        [row] = deliveries(client, task_id)["items"]
        if expected == "not_sent":
            assert settled.state == "backoff" and settled.progress.unknown == 0
            assert row["status"] == "pending" and row["attempts"][0]["error_code"] == NOT_STARTED
        else:
            assert settled.state == "needs_review" and settled.progress.unknown == 1
            assert row["status"] == "unknown" and tasks.next_send_work(()) is None
        assert not calls


def test_transport_failure_waits_for_probe_and_retries_the_same_item(tmp_path, transport):
    gateway, calls = transport
    disconnected = Event()
    reconnect = Event()
    invocations = 0

    async def probe():
        return not disconnected.is_set() or reconnect.is_set()

    async def reply(request):
        nonlocal invocations
        if request.method == "POST":
            invocations += 1
            if invocations == 1:
                disconnected.set()
                raise httpx.ConnectError("synthetic handshake failure", request=request)
        return await gateway.handle_async_request(request)

    with open_client(tmp_path, live_source=FakeSource([sample(0)]), bilibili_transport=httpx.MockTransport(reply),
                     credential_store=MemoryCredentialStore(), connection_probe=probe) as client:
        _, task_id = prepare_batch(client)
        assert disconnected.wait(5)
        parked = wait_task(client, task_id, "backoff")
        assert parked["progress"]["unknown"] == 0
        assert client.get(f"{API}/send-queue/connection").json() is False
        assert invocations == 1 and not calls
        reconnect.set()
        wait_task(client, task_id, "succeeded")
        [row] = deliveries(client, task_id)["items"]
        assert [attempt["error_code"] for attempt in row["attempts"]] == [NOT_STARTED, None]
        assert invocations == 2 and len(calls) == 1


@pytest.mark.parametrize("recover_settlement", [False, True])
def test_connection_retry_limit_survives_restart_and_preserves_request_budgets(
    tmp_path, transport, live_clock, recover_settlement,
):
    gateway, calls = transport
    options = dict(live_source=FakeSource([sample(0)]), bilibili_transport=gateway,
                   credential_store=MemoryCredentialStore(), connection_probe=offline)

    def settle_connection_failure(tasks):
        work = tasks.next_send_work(())
        if recover_settlement:
            settled = tasks.recover_settlement(work, NOT_SENT)
            assert tasks.recover_settlement(work, NOT_SENT) == settled
        else:
            settled = tasks.settle(work, None, NOT_SENT)
        return settled

    with open_client(tmp_path, **options) as client:
        _, task_id = prepare_batch(client)
        tasks = client.app.state.tasks
        first = tasks.next_send_work(())
        tasks.settle(first, None, SendResult(outcome="limited", retry_after_seconds=45))
        with tasks.database() as repository:
            previous_wait = repository.live_cooldown(ACCOUNT)
            previous_shared_wait = repository.shared_send_cooldown(CID)
        assert tasks.next_send_work(()) is None
        live_clock.advance(45)
        for _ in range(3):
            assert settle_connection_failure(tasks).state == "backoff"

    with open_client(tmp_path, **options) as client:
        headers = connect_session(client)
        tasks = client.app.state.tasks
        interrupted = wait_task(client, task_id, "paused")
        assert control(client, headers, interrupted, "resume").status_code == 202
        exhausted = settle_connection_failure(tasks)
        assert exhausted.state == "paused" and exhausted.error.code == EXHAUSTED and exhausted.error.retryable
        assert exhausted.progress.done == exhausted.progress.unknown == 0
        assert tasks.next_send_work(()) is None
        with tasks.database() as repository:
            row = repository.delivery(task_id, first.delivery_id)
            assert row.status == "pending"
            assert [entry.error_code for entry in row.attempts] == [
                "send_rate_limited", NOT_STARTED, NOT_STARTED, NOT_STARTED, EXHAUSTED,
            ]
            assert all(not entry.post_attempted and entry.pacing_wait_seconds is None for entry in row.attempts[1:])
            assert retry_budget(row, ACCOUNT) == RetryBudget(account_limits=1, shared_limits=1, requests=1)
            assert repository.live_cooldown(ACCOUNT) == previous_wait
            assert repository.shared_send_cooldown(CID) == previous_shared_wait

    with open_client(tmp_path, **options) as client:
        headers = connect_session(client)
        tasks = client.app.state.tasks
        paused = wait_task(client, task_id, "paused")
        assert paused["error"]["code"] == EXHAUSTED
        assert control(client, headers, paused, "resume").status_code == 202
        assert settle_connection_failure(tasks).state == "backoff"
        resumed = tasks.next_send_work(())
        assert resumed.attempt == 7 and resumed.delivery_id == first.delivery_id
        assert tasks.settle(resumed, None, SendResult(outcome="confirmed", receipt="76001")).state == "succeeded"
        assert not calls


@pytest.mark.parametrize("cancel", [False, True])
def test_dual_batch_stops_new_sends_and_drains_the_other_account_when_the_limit_is_reached(
    tmp_path, transport, live_clock, cancel,
):
    gateway, _ = transport
    with open_client(tmp_path, live_source=FakeSource([sample(0, mode=1), sample(1, mode=1)]), bilibili_transport=gateway,
                     credential_store=MemoryCredentialStore(), connection_probe=offline) as client:
        headers, task_id = prepare_batch(client, count=2)
        tasks = client.app.state.tasks
        primary = tasks.next_send_work(())
        secondary = tasks.next_send_work((primary,))
        assert (primary.account_id, secondary.account_id) == (ACCOUNT, SECONDARY)
        for index in range(4):
            current = primary if index == 0 else tasks.next_send_work((secondary,))
            assert current.delivery_id == primary.delivery_id
            settled = tasks.settle(current, None, NOT_SENT)
        assert settled.state == "pausing" and settled.error.code == EXHAUSTED
        assert tasks.next_send_work((secondary,)) is None
        if cancel:
            assert control(client, headers, settled.model_dump(mode="json"), "send-cancel").json()["state"] == "cancelling"
            settled = tasks.settle(secondary, None, NOT_SENT)
            assert settled.state == "cancelled" and settled.progress.withdrawn == 2 and settled.progress.unknown == 0
            assert [row["status"] for row in deliveries(client, task_id)["items"]] == ["withdrawn", "withdrawn"]
            with tasks.database() as repository:
                assert repository.live_cooldown(SECONDARY) is None
                assert repository.delivery(task_id, secondary.delivery_id).attempts[-1].post_attempted is False
        else:
            settled = tasks.settle(secondary, None, SendResult(outcome="confirmed", receipt="76001"))
            assert settled.state == "paused" and settled.error.code == EXHAUSTED
            assert [row["status"] for row in deliveries(client, task_id)["items"]] == ["pending", "confirmed"]


def test_preloaded_first_item_keeps_priority_and_its_separate_platform_failure_budget(publication_setup):
    clock, platform, open_test_client, _ = publication_setup
    sender = ScriptedSender(*[NOT_SENT] * 4, "rejected")
    with open_test_client(sender) as client:
        headers = initialize(client)
        project = create(client, headers)
        task, _ = stage(client, headers, project, 101, count=2)
        task_id = task["id"]
        first, second = deliveries(client, task_id)["items"]
        clock.now = platform.times[BVIDS[0]] + 5
        check(client)
        check(client)
        paused = wait_task(client, task_id, "paused")
        assert paused["error"]["code"] == EXHAUSTED
        assert paused["checkpoint"]["publication_first_pending"]
        assert not paused["checkpoint"].get("publication_first_needs_review")
        assert [work.delivery_id for work in sender.calls] == [first["id"]] * 4

        assert control(client, headers, paused, "resume").status_code == 202
        retry = wait_task(client, task_id, "backoff")
        assert retry["checkpoint"]["publication_first_pending"]
        assert retry["checkpoint"]["publication_retry_at"] is not None
        clock.now += 60
        done = wait_task(client, task_id, "succeeded")
        assert not done["checkpoint"]["publication_first_pending"]
        assert [work.delivery_id for work in sender.calls] == [first["id"]] * 6 + [second["id"]]
