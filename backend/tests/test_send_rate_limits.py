from datetime import UTC, datetime, timedelta
import sqlite3

import pytest

from danmaku.adapters.credentials import MemoryCredentialStore
from danmaku.application.sending.service import RetryBudget, retry_budget
from danmaku.domain.sending import Attempt, BilibiliSendDiagnostic, Delivery, LiveSendCooldown, SendItem, SendResult
from danmaku.persistence.database import SCHEMA_VERSION, Database
from test_live_sending import (
    ACCOUNT, CID, CONFIRM, SECONDARY, FakeSource, account_settings, choose, enable_dual, live_clock, make_run,
    sample, save_secondary, transport,
)
from test_sending import control, deliveries, no_send_delay, submit
from test_workbench import API, connect_session, open_client, wait_task


async def offline():
    return False


def test_rate_limit_budget_uses_uid_and_the_last_retry_boundary():
    now = datetime(2026, 1, 1, tzinfo=UTC)
    account_frequency = BilibiliSendDiagnostic(http_status=200, code=36703)
    attempts = [
        Attempt(number=1, started_at=now, outcome="limited", resolution="retry", account_id=ACCOUNT),
        Attempt(number=2, started_at=now, outcome="limited", account_id=ACCOUNT, account_role="secondary",
                rate_limit_scope="account"),
        Attempt(number=3, started_at=now, outcome="limited", account_id=ACCOUNT, account_role="primary",
                rate_limit_scope="account"),
        Attempt(number=4, started_at=now, outcome="limited", account_id=SECONDARY, account_role="primary",
                rate_limit_scope="account"),
        Attempt(number=5, started_at=now, outcome="limited", account_role="primary", bilibili_error=account_frequency),
        Attempt(number=6, started_at=now, outcome="limited", account_id=SECONDARY, rate_limit_scope="target"),
        Attempt(number=7, started_at=now, outcome="limited", account_id=SECONDARY),
        Attempt(number=8, started_at=now, outcome="blocked", account_id=ACCOUNT, post_attempted=False),
    ]
    item = SendItem(item_id="id:2000", text="合成条目", time_ms=50, mode=1, color_rgb=0xFFFFFF, font_size=25)
    row = Delivery(id="000000000001", item=item, status="pending", attempts=attempts)

    assert retry_budget(row, ACCOUNT) == RetryBudget(account_limits=2, shared_limits=2, requests=6)
    assert retry_budget(row, SECONDARY) == RetryBudget(account_limits=3, shared_limits=2, requests=6)


@pytest.mark.parametrize("same_uid", [False, True])
def test_fourth_account_limit_uses_actual_sender_in_settlement(tmp_path, transport, live_clock, same_uid):
    gateway, calls = transport
    with open_client(tmp_path, live_source=FakeSource([sample(0)]), bilibili_transport=gateway,
                     credential_store=MemoryCredentialStore(), connection_probe=offline) as client:
        headers = connect_session(client)
        assert account_settings(client, headers).status_code == 200
        no_send_delay(client, headers)
        project, run = make_run(client, headers)
        revision = choose(client, headers, project, run, [(0, True)])
        task = submit(client, headers, project, run, revision, **CONFIRM).json()
        tasks = client.app.state.tasks
        with tasks.database(write=True) as repository:
            for number in range(1, 4):
                repository.save_attempt(task["id"], "000000000001", Attempt(
                    number=number, started_at=live_clock.now, finished_at=live_clock.now,
                    outcome="limited", rate_limit_scope="account",
                    account_id=ACCOUNT if same_uid else SECONDARY,
                    account_role="secondary" if same_uid else "primary",
                ))
        work = tasks.next_send_work(())
        assert work.account_id == ACCOUNT and work.account_role == "primary" and work.attempt == 4
        settled = tasks.settle(work, None, SendResult(outcome="limited", rate_limit_scope="account"))
        row = deliveries(client, task["id"])["items"][0]
        assert row["status"] == "pending"
        assert settled.checkpoint.automatic_retry_started is same_uid
        assert row["attempts"][-1]["resolution"] == ("retry" if same_uid else None)
        assert not calls


@pytest.mark.parametrize("scope", [None, "global", "target"])
def test_shared_rate_limit_waits_across_uids_and_restart(tmp_path, transport, live_clock, scope):
    gateway, calls = transport
    options = dict(live_source=FakeSource([sample(index, mode=1) for index in range(3)]), bilibili_transport=gateway,
                   credential_store=MemoryCredentialStore(), connection_probe=offline)
    with open_client(tmp_path, **options) as client:
        headers = connect_session(client)
        assert account_settings(client, headers).status_code == 200
        no_send_delay(client, headers)
        save_secondary(client, 3)
        enable_dual(client, headers)
        project, run = make_run(client, headers)
        revision = choose(client, headers, project, run, [(0, True), (1, True), (2, True)])
        task = submit(client, headers, project, run, revision, **CONFIRM).json()
        tasks = client.app.state.tasks
        primary = tasks.next_send_work(())
        secondary = tasks.next_send_work((primary,))
        assert (primary.account_id, secondary.account_id) == (ACCOUNT, SECONDARY)
        tasks.settle(secondary, None, SendResult(outcome="limited", retry_after_seconds=30, rate_limit_scope=scope))
        assert tasks.next_send_work((primary,)) is None
        tasks.settle(primary, None, SendResult(outcome="confirmed", receipt="76000"))
        assert tasks.next_send_work(()) is None
        assert not calls

    with open_client(tmp_path, **options) as client:
        headers = connect_session(client)
        tasks = client.app.state.tasks
        with tasks.database() as repository:
            shared = repository.shared_send_cooldown(CID)
            assert shared.deadline == live_clock.now + timedelta(seconds=30)
            assert (repository.shared_send_cooldown("88888") is None) == (scope == "target")
            row = repository.delivery(task["id"], secondary.delivery_id)
            assert row.attempts[0].rate_limit_scope == (scope or "global")
        paused = wait_task(client, task["id"], "paused")
        assert control(client, headers, paused, "resume").status_code == 202
        live_clock.advance(29)
        assert tasks.next_send_work(()) is None
        live_clock.advance(1)
        resumed = tasks.next_send_work(())
        assert resumed.delivery_id == secondary.delivery_id and resumed.attempt == 2
        assert not calls


def test_round_cap_counts_across_uids_and_ignores_unattempted_post(tmp_path, transport, live_clock):
    gateway, calls = transport
    with open_client(tmp_path, live_source=FakeSource([sample(0)]), bilibili_transport=gateway,
                     credential_store=MemoryCredentialStore(), connection_probe=offline) as client:
        headers = connect_session(client)
        assert account_settings(client, headers).status_code == 200
        no_send_delay(client, headers)
        project, run = make_run(client, headers)
        revision = choose(client, headers, project, run, [(0, True)])
        task = submit(client, headers, project, run, revision, **CONFIRM).json()
        tasks = client.app.state.tasks
        with tasks.database(write=True) as repository:
            for number, owner_id in enumerate([SECONDARY] * 3 + ["17003"] * 3, 1):
                repository.save_attempt(task["id"], "000000000001", Attempt(
                    number=number, started_at=live_clock.now, finished_at=live_clock.now,
                    outcome="limited", rate_limit_scope="account", account_id=owner_id,
                ))
            repository.save_attempt(task["id"], "000000000001", Attempt(
                number=7, started_at=live_clock.now, finished_at=live_clock.now, outcome="rejected",
            ))
            repository.save_attempt(task["id"], "000000000001", Attempt(
                number=8, started_at=live_clock.now, finished_at=live_clock.now, outcome="blocked",
                account_id=ACCOUNT, post_attempted=False,
            ))
        work = tasks.next_send_work(())
        assert work.attempt == 9
        settled = tasks.settle(work, None, SendResult(outcome="limited", rate_limit_scope="account"))
        assert settled.checkpoint.automatic_retry_started
        [row] = deliveries(client, task["id"])["items"]
        assert row["attempts"][-1]["resolution"] == "retry"
        new_round = tasks.next_send_work(())
        assert new_round.attempt == 10
        assert not calls


@pytest.mark.parametrize("limited", [True, False])
def test_settlement_recovery_keeps_shared_wait_and_unknown_receipt(tmp_path, transport, live_clock, limited):
    gateway, calls = transport
    with open_client(tmp_path, live_source=FakeSource([sample(0)]), bilibili_transport=gateway,
                     credential_store=MemoryCredentialStore(), connection_probe=offline) as client:
        headers = connect_session(client)
        assert account_settings(client, headers).status_code == 200
        no_send_delay(client, headers)
        project, run = make_run(client, headers)
        revision = choose(client, headers, project, run, [(0, True)])
        task = submit(client, headers, project, run, revision, **CONFIRM).json()
        tasks = client.app.state.tasks
        work = tasks.next_send_work(())
        result = (SendResult(outcome="limited", retry_after_seconds=45) if limited else SendResult(
            outcome="blocked", error_code="bilibili_credential_missing", post_attempted=False,
        ))
        recovered = tasks.recover_settlement(work, result)
        assert recovered.state == "needs_review"
        assert deliveries(client, task["id"])["items"][0]["status"] == "unknown"
        with tasks.database() as repository:
            row = repository.delivery(task["id"], work.delivery_id)
            assert retry_budget(row, ACCOUNT).requests == int(limited)
            if limited:
                assert repository.live_cooldown(ACCOUNT).deadline == live_clock.now + timedelta(seconds=45)
                assert repository.shared_send_cooldown(CID).deadline == live_clock.now + timedelta(seconds=45)
            else:
                assert repository.shared_send_cooldown(CID) is None
        assert not calls


def test_upgrade_v34_promotes_only_verifiable_active_shared_wait(tmp_path, transport, monkeypatch):
    gateway, calls = transport
    now = datetime(2026, 1, 1, tzinfo=UTC)

    class MigrationClock(datetime):
        @classmethod
        def now(cls, tz):
            return now.astimezone(tz)

    monkeypatch.setattr("danmaku.persistence.delivery_migration.datetime", MigrationClock)
    file = tmp_path / "workbench.sqlite3"
    expected = now + timedelta(seconds=45)
    with open_client(tmp_path, live_source=FakeSource([sample(0)]), bilibili_transport=gateway,
                     credential_store=MemoryCredentialStore(), connection_probe=offline) as client:
        headers = connect_session(client)
        assert account_settings(client, headers).status_code == 200
        project, run = make_run(client, headers)
        revision = choose(client, headers, project, run, [(0, True)])
        task = submit(client, headers, project, run, revision, **CONFIRM).json()
        stale = now - timedelta(days=1, seconds=5)
        recent = now - timedelta(seconds=20)
        rows = [
            (ACCOUNT, 429, None, recent, 90, expected),
            (SECONDARY, 200, -509, recent, 30, now + timedelta(seconds=90)),
            ("17003", 429, None, stale, 86_400, now + timedelta(seconds=120)),
            ("17004", 429, None, recent, 90_000, now + timedelta(seconds=170)),
            ("17005", 200, 36703, recent, 180, now + timedelta(seconds=180)),
            (None, 429, None, recent, 180, None),
        ]
        with client.app.state.tasks.database(write=True) as repository:
            for number, (uid, status, code, finished, wait, deadline) in enumerate(rows, 1):
                repository.save_attempt(task["id"], "000000000001", Attempt(
                    number=number, started_at=finished, finished_at=finished,
                    outcome="limited", account_id=uid, account_role="primary",
                    bilibili_error=BilibiliSendDiagnostic(http_status=status, code=code), pacing_wait_seconds=wait,
                ))
                if uid is not None:
                    repository.save_live_cooldown(uid, LiveSendCooldown(deadline, reason="rate_limit"))
        assert not calls

    retirement = '{"preserved":13}'
    with sqlite3.connect(file) as connection:
        connection.execute("UPDATE schema_version SET version = 34, simulation_retirement = ?", (retirement,))
    database = Database(file)
    assert database.initialize() is None
    with database() as repository:
        shared = repository.shared_send_cooldown(CID)
        assert expected <= shared.deadline <= expected + timedelta(milliseconds=1)
        for uid, _, _, _, _, deadline in rows:
            if uid is not None:
                assert repository.live_cooldown(uid).deadline == deadline
    with sqlite3.connect(file) as connection:
        assert connection.execute("SELECT version, simulation_retirement FROM schema_version").fetchone() == (
            SCHEMA_VERSION, retirement,
        )
