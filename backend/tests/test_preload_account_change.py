from concurrent.futures import ThreadPoolExecutor

import httpx

from danmaku.application.tasks.state import advance
from test_live_sending import ACCOUNT, FakeSource, account_settings, choose, make_run, sample
from test_publication import ACTOR, BVIDS, check, create, initialize, setup, stage
from test_publication_priority import HeldOrdinarySender, stage_ordinary
from test_review import get_review, patch_review
from test_sending import ScriptedSender, control, deliveries, submit
from test_workbench import API, open_client, wait_task

OTHER_ACCOUNT = "987654"


def test_logout_holds_queue_when_the_last_receipt_finishes_the_current_batch(setup):
    clock, platform, test_client, _ = setup
    sender = HeldOrdinarySender()
    login = f"{API}/bilibili/login"
    with test_client(sender) as client:
        headers = initialize(client)
        staged, _ = stage(client, headers, create(client, headers), 101)
        current = stage_ordinary(client, headers, count=1)
        assert sender.entered["primary"].wait(5)
        queued = stage_ordinary(client, headers, count=1)
        impact = client.get(f"{login}/logout-impact").json()
        command = {
            "account_confirmation": impact["account_confirmation"],
            "preload_confirmation": impact["preload_confirmation"],
            "pause_active": True,
        }
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(client.request, "DELETE", f"{login}/", headers=headers, json=command)
            try:
                wait_task(client, current["id"], "pausing")
                clock.now = platform.times[BVIDS[0]] + 5
                check(client)
                assert client.get(f"{API}/tasks/{staged['id']}").json()["checkpoint"]["publication"] == "pending"
            finally:
                sender.release["primary"].set()
            assert wait_task(client, current["id"], "needs_review")["progress"]["unknown"] == 1
            assert pending.result(timeout=5).status_code == 204
        assert client.get(f"{API}/tasks/{queued['id']}").json()["state"] == "queued"
        assert wait_task(client, staged["id"], "cancelled")
        assert [work.task_id for work in sender.calls] == [current["id"]]


def test_logout_reconfirms_changed_preloads_after_ordinary_receipt(setup):
    _, _, test_client, _ = setup
    sender = HeldOrdinarySender()
    login = f"{API}/bilibili/login"
    with test_client(sender) as client:
        headers = initialize(client)
        waiting, _ = stage(client, headers, create(client, headers), 101)
        ordinary = stage_ordinary(client, headers, count=2)
        assert sender.entered["primary"].wait(5)
        impact = client.get(f"{login}/logout-impact").json()
        assert impact["pause_required"] and impact["preload_confirmation"]
        command = {
            "account_confirmation": impact["account_confirmation"],
            "preload_confirmation": impact["preload_confirmation"],
            "pause_active": True,
        }
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(client.request, "DELETE", f"{login}/", headers=headers, json=command)
            try:
                wait_task(client, ordinary["id"], "pausing")
                assert client.get(f"{API}/tasks/{waiting['id']}").json()["state"] == "queued"
                another, _ = stage(client, headers, create(client, headers, BVIDS[1]), 201)
            finally:
                sender.release["primary"].set()
            stale = pending.result(timeout=5)
        assert wait_task(client, ordinary["id"], "paused")["progress"]["unknown"] == 1
        assert stale.status_code == 409 and stale.json()["error"]["code"] == "preload_logout_confirmation"
        assert client.get(f"{API}/settings/bilibili").json()["account_id"] == ACCOUNT
        for task in (waiting, another):
            assert client.get(f"{API}/tasks/{task['id']}").json()["state"] == "queued"
        updated = client.get(f"{login}/logout-impact").json()
        assert not updated["pause_required"] and updated["preload_confirmation"] != impact["preload_confirmation"]
        command["preload_confirmation"] = updated["preload_confirmation"]
        assert client.request("DELETE", f"{login}/", headers=headers, json=command).status_code == 204
        for task in (waiting, another):
            assert wait_task(client, task["id"], "cancelled")
        assert wait_task(client, ordinary["id"], "paused")


def select_uploader_comment(client, headers, project, run):
    endpoint = f"{API}/projects/{project}/review"
    review = get_review(client, endpoint, run)
    notice = next(row for row in review["items"] if row["checkbox_type"] == 4)
    response = patch_review(client, endpoint, run, review["revision"], [notice["item_id"]], True, headers)
    assert response.is_success, response.text
    return response.json()["revision"]


def test_primary_logout_confirmation_is_atomic_and_restage_uses_frozen_time(setup):
    clock, platform, test_client, _ = setup
    sender = ScriptedSender()
    with test_client(sender) as client:
        headers = initialize(client)
        original, (project, run, _, confirmation) = stage(client, headers, create(client, headers), 101)
        revision = select_uploader_comment(client, headers, project, run)
        login = f"{API}/bilibili/login"
        token_url = f"{login}/logout-confirmation"
        token = client.get(token_url).json()
        assert token
        second, _ = stage(client, headers, create(client, headers, BVIDS[1]), 201)
        platform.account_id = OTHER_ACCOUNT

        rejected = account_settings(client, headers)
        assert rejected.status_code == 409 and rejected.json()["error"]["code"] == "preload_rebind_requires_cancel"
        for body in (None, {"preload_confirmation": token}):
            rejected = client.request("DELETE", f"{login}/", headers=headers, json=body)
            assert rejected.status_code == 409 and rejected.json()["error"]["code"] == "preload_logout_confirmation"
        assert client.get(f"{API}/settings/bilibili").json()["account_id"] == ACCOUNT
        assert client.get(f"{API}/tasks/{original['id']}").json()["state"] == "queued"

        current = client.get(token_url).json()
        assert current and current != token
        assert client.request("DELETE", f"{login}/", headers=headers, json={"preload_confirmation": current}).status_code == 204
        for task in (original, second):
            stopped = wait_task(client, task["id"], "cancelled")
            assert stopped["progress"]["withdrawn"] == 1
        assert account_settings(client, headers).status_code == 200

        preview = client.get(f"{API}/projects/{project}/send-preview", params={"run_id": run}).json()
        assert preview["preload_uses_saved_time"] and preview["uploader_skip_count"] == 1
        assert preview["selected_count"] == 2
        confirmation = confirmation | {
            "account_id": OTHER_ACCOUNT, "allow_saved_publication_time": True, "skip_uploader_comments": True,
        }
        created = submit(client, headers, project, run, revision, key="new-account", confirmation=confirmation)
        assert created.status_code == 202, created.text
        task_id = created.json()["id"]
        refresh = client.post(f"{API}/tasks/{task_id}/publication-refresh", headers=headers,
                              json={"expected_version": created.json()["version"]})
        assert refresh.status_code == 409 and refresh.json()["error"]["code"] == "bilibili_account_changed"
        scheduled = platform.times[BVIDS[0]]
        for instant in (scheduled - 10, scheduled + 4):
            clock.now = instant
            check(client)
            assert not sender.calls
        clock.now = scheduled + 5
        check(client)
        wait_task(client, task_id, "succeeded")
        assert [work.account_id for work in sender.calls] == [OTHER_ACCOUNT]
        assert platform.detail_checks == 0
        [skipped] = deliveries(client, task_id, status="skipped")["items"]
        assert skipped["error_code"] == "send_uploader_not_owner" and not skipped["can_resend"]


def test_overdue_wrong_uid_preserves_old_plan_until_reconfirmed_submission(setup):
    clock, platform, test_client, _ = setup
    sender = ScriptedSender()
    with test_client(sender) as client:
        headers = initialize(client)
        original, (project, run, revision, confirmation) = stage(client, headers, create(client, headers), 101)
        # Represent an old installation that accepted a different bound UID for this plan.
        with client.app.state.tasks.database(write=True) as repository:
            bound = repository.bilibili_account(ACTOR.id)
            repository.save_bilibili_account(ACTOR.id, bound.model_copy(update={"account_id": OTHER_ACCOUNT}))
        platform.account_id = OTHER_ACCOUNT
        clock.now = platform.times[BVIDS[0]] + 5
        check(client)
        detail = client.get(f"{API}/preload/overdue-details").json()
        assert detail["project_id"] == project and detail["account_id"] == ACCOUNT
        replacement = detail["task"]
        assert replacement["task_id"] == original["id"]
        denied = client.post(f"{API}/preload/overdue", headers=headers, json={"task_id": original["id"], "send": True})
        assert denied.status_code == 409 and client.get(f"{API}/preload/overdue-details").json() == detail

        response = control(client, headers, {"id": original["id"], "version": replacement["expected_version"]},
                           "send-reconfirmation")
        assert response.status_code == 200, response.text
        review = response.json()["workflow"]["review"]
        assert review["run_id"] == run and review["revision"] == revision
        assert not sender.calls
        confirmation = confirmation | {"account_id": OTHER_ACCOUNT}
        kwargs = {"review_confirmation": review["token"], "replaces": replacement}
        rejected = submit(client, headers, project, run, revision, key="replacement", confirmation=confirmation, **kwargs)
        assert rejected.status_code == 409 and rejected.json()["error"]["code"] == "send_publication_confirmation_changed"
        assert client.get(f"{API}/preload/overdue-details").json() == detail and not sender.calls
        confirmation["allow_saved_publication_time"] = True
        accepted = submit(client, headers, project, run, revision, key="replacement", confirmation=confirmation, **kwargs)
        assert accepted.status_code == 202, accepted.text
        assert client.get(f"{API}/preload/overdue-details").json() is None
        assert wait_task(client, original["id"], "cancelled")["progress"]["withdrawn"] == 1
        assert not sender.calls
        check(client)
        wait_task(client, accepted.json()["id"], "succeeded")
        assert [work.account_id for work in sender.calls] == [OTHER_ACCOUNT]


def test_ordinary_owner_metadata_must_match_the_frozen_part(tmp_path):
    sender = ScriptedSender()
    match_cid = False

    def upstream(request):
        if request.url.path == "/x/web-interface/nav":
            data = {"isLogin": True, "mid": int(ACCOUNT)}
        else:
            assert request.url.path == "/x/web-interface/view" and "cookie" not in request.headers
            data = {"bvid": request.url.params["bvid"], "owner": {"mid": int(OTHER_ACCOUNT)},
                    "pages": [{"page": 2, "cid": "72002" if match_cid else "1985"}]}
        return httpx.Response(200, json={"code": 0, "data": data})

    with open_client(tmp_path, live_source=FakeSource([sample(0)]), live_sender=sender,
                     bilibili_transport=httpx.MockTransport(upstream)) as client:
        headers = initialize(client)
        project, run = make_run(client, headers)
        choose(client, headers, project, run, [(0, True)])
        revision = select_uploader_comment(client, headers, project, run)
        with client.app.state.tasks.database(write=True) as repository:
            parts = repository.video_parts(project)
            repository.save_video_parts(project, parts.model_copy(update={
                "target": parts.target.model_copy(update={"owner_id": None}),
            }))
        endpoint = f"{API}/projects/{project}/send-preview"
        assert client.get(endpoint, params={"run_id": run}).json()["uploader_owner_unknown"]
        confirmation = {"account_id": ACCOUNT, "target_cid": "72002"}
        rejected = submit(client, headers, project, run, revision, confirmation=confirmation)
        assert rejected.status_code == 409 and rejected.json()["error"]["code"] == "send_uploader_owner_unknown"
        assert not sender.calls
        match_cid = True
        preview = client.get(endpoint, params={"run_id": run}).json()
        assert not preview["uploader_owner_unknown"] and preview["uploader_skip_count"] == 1
        confirmation["skip_uploader_comments"] = True
        accepted = submit(client, headers, project, run, revision, confirmation=confirmation)
        assert accepted.status_code == 202, accepted.text
        task = wait_task(client, accepted.json()["id"], "succeeded")
        assert len(sender.calls) == 1 and sender.calls[0].item.checkbox_type == 0
        [skipped] = deliveries(client, task["id"], status="skipped")["items"]
        resend = control(client, headers, task, f"deliveries/{skipped['id']}/resend")
        assert resend.status_code == 409 and resend.json()["error"]["code"] == "delivery_resend_unavailable"


def test_unverified_ordinary_batch_pauses_even_if_previously_claimed(tmp_path):
    sender = ScriptedSender()
    connected = False

    async def probe():
        return connected

    def upstream(request):
        assert request.url.path == "/x/web-interface/nav"
        return httpx.Response(200, json={"code": 0, "data": {"isLogin": True, "mid": int(ACCOUNT)}})

    with open_client(tmp_path, live_source=FakeSource([sample(0)]), live_sender=sender,
                     bilibili_transport=httpx.MockTransport(upstream), connection_probe=probe) as client:
        headers = initialize(client)
        project, run = make_run(client, headers)
        revision = select_uploader_comment(client, headers, project, run)
        confirmation = {"account_id": ACCOUNT, "target_cid": "72002"}
        created = submit(client, headers, project, run, revision, confirmation=confirmation)
        assert created.status_code == 202, created.text
        task_id = created.json()["id"]
        with client.app.state.tasks.database(write=True) as repository:
            batch = repository.send_batch(task_id)
            repository.save_send_batch(batch.model_copy(update={
                "target": batch.target.model_copy(update={"owner_id": None}),
            }))
            record = repository.task(task_id)
            advance(repository, record, checkpoint=record.task.checkpoint.model_copy(update={"started": True}))
        connected = True
        paused = wait_task(client, task_id, "paused")
        assert paused["error"]["code"] == "send_uploader_reconfirmation_required" and not sender.calls
        assert control(client, headers, paused, "resume").status_code == 409
        assert control(client, headers, paused, "send-reconfirmation").status_code == 200
