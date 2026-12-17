import sqlite3

import httpx
import pytest

from test_analysis import classify
from test_live_sending import (
    ACCOUNT, CONFIRM as LIVE_CONFIRM, FakeSource, account_settings, choose as choose_live, enable_dual,
    make_run, sample, save_secondary,
)
from test_sending import CONFIRM, ScriptedSender, choose, configure_live_run, confirm_review, live_client, send_source, submit
from test_workbench import API, connect_session, open_client


def test_new_analysis_and_explicit_reconfirmation_expire_old_preview(tmp_path):
    sender = ScriptedSender()
    with live_client(tmp_path, [send_source("合成弹幕", 1000, 0)], live_sender=sender) as client:
        headers = connect_session(client)
        project, run = configure_live_run(client, headers)
        revision = choose(client, headers, project, run, [(0, True)])
        old = confirm_review(client, headers, project, run, revision)
        preview_url = f"{API}/projects/{project}/send-preview"
        url = f"{API}/projects/{project}/exports"
        body = dict(run_id=run)
        token = client.post(url + "/preview", headers=headers, json=body).json()["token"]
        assert client.post(url, headers=headers | {"Preview-Token": token}, json=body).is_success
        assert not sender.calls
        assert client.get(preview_url, params={"run_id": run}).json()["review_confirmation"] == old

        with client.app.state.tasks.database() as repository:
            snapshot = repository.run(project, run).snapshot_id
        assert classify(client, project, {"kind": "classify", "snapshot_id": snapshot, "skip_analysis": True},
                        headers, key="new-analysis").status_code == 202
        assert client.get(preview_url, params={"run_id": run}).json()["review_confirmation"] is None
        for stale in (None, old):
            response = submit(client, headers, project, run, revision, review_confirmation=stale, **CONFIRM)
            assert response.status_code == 409 and response.json()["error"]["code"] == "review_confirmation_changed"
        assert not sender.calls

        current = confirm_review(client, headers, project, run, revision)
        assert current and current != old
        created = submit(client, headers, project, run, revision, review_confirmation=current, **CONFIRM)
        assert created.status_code == 202, created.text
        assert confirm_review(client, headers, project, run, revision) != current
        replay = submit(client, headers, project, run, revision, review_confirmation=current, **CONFIRM)
        assert replay.status_code == 202 and replay.json()["id"] == created.json()["id"]


@pytest.mark.parametrize("legacy", [False, True])
def test_idempotent_dual_batch_rejects_explicit_no_secondary(tmp_path, legacy):
    def nav(_request):
        return httpx.Response(200, json={"code": 0, "data": {"isLogin": True, "mid": int(ACCOUNT)}})

    async def disconnected():
        return False

    # Keep the batch queued while the test checks idempotency across unchanged and legacy inputs.
    options = dict(live_source=FakeSource([sample(0), sample(1)]),
                   bilibili_transport=httpx.MockTransport(nav), live_sender=ScriptedSender(),
                   connection_probe=disconnected)
    with open_client(tmp_path, **options) as client:
        headers = connect_session(client)
        assert account_settings(client, headers).is_success
        save_secondary(client, 3)
        enable_dual(client, headers)
        project, run = make_run(client, headers)
        revision = choose_live(client, headers, project, run, [(0, True), (1, True)])
        token = confirm_review(client, headers, project, run, revision)
        created = submit(client, headers, project, run, revision, review_confirmation=token, **LIVE_CONFIRM)
        assert created.status_code == 202, created.text
        task_id = created.json()["id"]
        assert "secondary" in created.json()["checkpoint"]["accounts"]
        if legacy:
            with sqlite3.connect(tmp_path / "workbench.sqlite3") as db:
                db.execute("UPDATE tasks SET inputs = json_remove(inputs, '$.secondary_confirmation_explicit', "
                           "'$.review_confirmation') WHERE id = ?", (task_id,))
            token = None
        explicit = LIVE_CONFIRM["confirmation"] | {"secondary_account_id": None, "secondary_level": None}
        denied = submit(client, headers, project, run, revision, review_confirmation=token, confirmation=explicit)
        assert denied.status_code == 409 and denied.json()["error"]["code"] == "idempotency_conflict"
        replay = submit(client, headers, project, run, revision, review_confirmation=token, **LIVE_CONFIRM)
        assert replay.status_code == 202 and replay.json()["id"] == task_id
