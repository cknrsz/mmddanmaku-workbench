from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sqlite3
from threading import Barrier

import pytest

from danmaku.application.classification.model import ModelFailure
from danmaku.domain.analysis import Classification
from danmaku.persistence.analysis_repository import AnalysisRunRow, ClassificationRow
from danmaku.domain.inputs import SourceItem
from test_analysis import LABELED, RecordingModel, app_with_inputs, classify, prepare, results, source, upload_subtitle
from test_workbench import API, create_project, download, open_client, connect_session, wait_task


def get_review(client, endpoint, run, **filters):
    response = client.get(endpoint, params={"run_id": run, **filters})
    assert response.status_code == 200, response.text
    return response.json()


def patch_review(client, endpoint, run, revision, ids, selected, headers):
    return client.patch(endpoint, json={"run_id": run, "item_ids": ids, "selected": selected}, headers=headers)


def test_failed_runs_are_diagnostic_only_and_excluded_from_review_pagination(tmp_path):
    class SwitchableModel(RecordingModel):
        fail = True

        async def generate(self, config, secret, operation, instructions, data):
            if self.fail:
                raise ModelFailure("llm_invalid_response")
            return await super().generate(config, secret, operation, instructions, data)

    model = SwitchableModel()
    with app_with_inputs(tmp_path, [source("合成弹幕", 1000, 0)], model=model) as client:
        headers = connect_session(client)
        project, body = prepare(client, headers)
        endpoint = f"{API}/projects/{project}"
        runs = f"{endpoint}/runs"
        failed = classify(client, project, body, headers).json()["id"]
        task = wait_task(client, failed, "failed")
        assert task["error"]["code"] == "llm_invalid_response"
        assert client.get(runs, params={"reviewable": True}).json() == {"items": [], "next_cursor": None}
        assert client.get(endpoint).json()["activity"]["stage"] == "classify"
        assert client.get(f"{runs}/{failed}").json()["state"] == "failed"
        events = client.get(f"{API}/tasks/{failed}/events", params={"analysis_console": "true"})
        assert events.status_code == 200 and "event: analysis.console.end" in events.text

        skipped = classify(client, project, {"kind": "classify", "snapshot_id": body["snapshot_id"],
                                             "skip_analysis": True}, headers, "synthetic-skipped").json()["id"]
        model.fail = False
        succeeded = classify(client, project, body, headers, "synthetic-succeeded").json()["id"]
        wait_task(client, succeeded, "succeeded")
        model.fail = True
        latest_failed = classify(client, project, body, headers, "synthetic-latest-failed").json()["id"]
        wait_task(client, latest_failed, "failed")
        assert {run["id"] for run in client.get(runs).json()["items"]} == {
            failed, skipped, succeeded, latest_failed,
        }
        assert client.get(endpoint).json()["activity"]["stage"] == "review"
        page = client.get(runs, params={"reviewable": True, "limit": 1}).json()
        assert [run["id"] for run in page["items"]] == [succeeded]
        assert client.get(runs, params={"cursor": page["next_cursor"]}).status_code == 400
        older = client.get(runs, params={"reviewable": True, "limit": 1, "cursor": page["next_cursor"]}).json()
        assert [run["id"] for run in older["items"]] == [skipped]
        assert older["items"][0]["strategy"] == "skipped"
        assert older["next_cursor"] is None

        review = f"{endpoint}/review"
        item = get_review(client, review, skipped)["items"][0]["item_id"]
        with client.app.state.review.database(write=True) as repository:
            legacy = repository.run(project, latest_failed)
            assert repository.save_review_text(legacy, item, "合成历史改写")

        change = {"run_id": latest_failed}
        failures = [
            client.get(review, params={"run_id": latest_failed}),
            patch_review(client, review, latest_failed, 1, [item], True, headers),
            client.patch(f"{review}/offset", headers=headers, json={
                **change, "item_id": item, "offset_ms": 200, "apply_to_following": True,
            }),
            client.patch(f"{review}/text", headers=headers, json={**change, "item_id": item, "text": "合成改写"}),
            client.post(f"{review}/reset", headers=headers, json=change),
            client.put(f"{endpoint}/workflow/review", headers=headers, json={"run_id": latest_failed}),
            client.get(f"{endpoint}/send-preview", params={"run_id": latest_failed}),
            client.post(f"{endpoint}/tasks", headers={**headers, "Idempotency-Key": "synthetic-rejected-send"}, json={
                "kind": "send", "run_id": latest_failed,
                "confirmation": {"target_cid": "502", "account_id": "104"},
            }),
        ]
        for response in failures:
            assert response.status_code == 409, response.text
            assert response.json()["error"]["code"] == "analysis_required"
        with sqlite3.connect(tmp_path / "workbench.sqlite3") as connection:
            assert connection.execute(
                "SELECT text FROM review_texts WHERE run_id = ? AND item_id = ?", (latest_failed, item),
            ).fetchone() == ("合成历史改写",)
        assert client.get(f"{endpoint}/inputs").json()["workflow"]["review"] is None
        assert not client.get(f"{endpoint}/tasks", params={"kind": "send"}).json()["items"]

        for run in (skipped, succeeded):
            changed = patch_review(client, review, run, 0, [item], True, headers)
            assert changed.status_code == 200
            ready = client.put(f"{endpoint}/workflow/review", headers=headers,
                               json={"run_id": run})
            assert ready.status_code == 200
            assert client.get(f"{endpoint}/send-preview", params={"run_id": run}).status_code == 200


def test_skip_analysis_defaults_to_all_selected_and_persists_review(tmp_path):
    model = RecordingModel()
    samples = [source("合成弹幕", 1000, 0), source("合成小字号弹幕", 2000, 1).model_copy(update={"font_size": 18})]
    with app_with_inputs(tmp_path, samples, model=model) as client:
        headers = connect_session(client)
        project = create_project(client, headers)
        snapshot = download(client, project, headers).json()["id"]
        wait_task(client, snapshot, "succeeded")
        project_url = f"{API}/projects/{project}"
        endpoint = f"{project_url}/review"
        body = {"kind": "classify", "snapshot_id": snapshot, "skip_analysis": True}
        response = classify(client, project, body, headers)
        assert response.status_code == 202, response.text
        task = response.json()
        run = task["id"]
        assert task["state"] == "succeeded" and task["checkpoint"]["analysis_skipped"] is True
        assert classify(client, project, body, headers).json() == task
        assert classify(client, project, {"kind": "classify", "snapshot_id": snapshot, "llm_config_version": 0},
                        headers).status_code == 409
        assert client.get(f"{project_url}/inputs").json()["workflow"]["analysis_id"] == run
        analysis = client.get(f"{project_url}/runs/{run}").json()
        assert analysis["strategy"] == "skipped" and analysis["config"] is None
        assert results(client, project, run) == []

        page = get_review(client, endpoint, run, selected=True)
        assert page["selected_count"] == len(page["items"]) == 2
        assert page["has_needs_review"] is False
        assert [row["font_size"] for row in page["items"]] == [25, 18]
        assert all(row["selected"] and row["classification"] is None for row in page["items"])
        item = page["items"][1]["item_id"]
        assert patch_review(client, endpoint, run, 0, [item], False, headers).json() == {
            "changed_count": 1, "selected_count": 1,
        }
        assert client.put(f"{project_url}/workflow/review", json={"run_id": run},
                          headers=headers).status_code == 200
        preview = client.get(f"{project_url}/send-preview", params={"run_id": run})
        assert preview.status_code == 200 and preview.json()["selected_count"] == 1

    with app_with_inputs(tmp_path, samples, model=model) as client:
        headers = connect_session(client)
        page = get_review(client, endpoint, run, selected=False)
        assert [(row["item_id"], row["selection_source"]) for row in page["items"]] == [(item, "manual")]
        assert classify(client, project, body, headers).json() == task
        reset = client.post(f"{endpoint}/reset", json={"run_id": run}, headers=headers)
        assert reset.json() == {"changed_count": 1, "selected_count": 2}
        assert not get_review(client, endpoint, run, selected=False)["items"]
    assert not model.calls


def test_review_selection_keeps_only_current_row_across_toggles_and_reset(tmp_path):
    with app_with_inputs(tmp_path, [source("合成弹幕", 1000, 0)]) as client:
        headers = connect_session(client)
        project = create_project(client, headers)
        snapshot = download(client, project, headers).json()["id"]
        wait_task(client, snapshot, "succeeded")
        path = f"{API}/projects/{project}"
        endpoint = f"{path}/review"
        run = classify(client, project, {"kind": "classify", "snapshot_id": snapshot, "skip_analysis": True},
                       headers).json()["id"]
        item = get_review(client, endpoint, run)["items"][0]["item_id"]

        for selected in (False, True, False, False):
            response = patch_review(client, endpoint, run, 0, [item], selected, headers)
            assert response.status_code == 200
            with sqlite3.connect(tmp_path / "workbench.sqlite3") as connection:
                assert connection.execute(
                    "SELECT selected FROM review_selections WHERE run_id = ? AND item_id = ?", (run, item),
                ).fetchall() == [(int(selected),)]

        client.patch(f"{endpoint}/text", headers=headers, json={"run_id": run, "item_id": item, "text": "合成改写"})
        client.patch(f"{endpoint}/offset", headers=headers, json={
            "run_id": run, "item_id": item, "offset_ms": 250, "apply_to_following": False,
        })
        reset = client.post(f"{endpoint}/reset", json={"run_id": run}, headers=headers)
        assert reset.json() == {"changed_count": 1, "selected_count": 1}
        row = get_review(client, endpoint, run)["items"][0]
        assert (row["selected"], row["selection_source"], row["text"], row["offset_ms"]) == (
            True, "suggestion", "合成改写", 250,
        )
        with sqlite3.connect(tmp_path / "workbench.sqlite3") as connection:
            assert connection.execute("SELECT COUNT(*) FROM review_selections").fetchone() == (0,)


def test_v43_upgrade_keeps_only_latest_review_state(tmp_path):
    with app_with_inputs(tmp_path, [source("第一条", 1000, 0), source("第二条", 2000, 1)]) as client:
        headers = connect_session(client)
        project = create_project(client, headers)
        snapshot = download(client, project, headers).json()["id"]
        wait_task(client, snapshot, "succeeded")
        path = f"{API}/projects/{project}"
        endpoint = f"{path}/review"
        run = classify(client, project, {"kind": "classify", "snapshot_id": snapshot, "skip_analysis": True},
                       headers).json()["id"]
        items = [row["item_id"] for row in get_review(client, endpoint, run)["items"]]
        client.patch(f"{endpoint}/text", headers=headers, json={
            "run_id": run, "item_id": items[0], "text": "保留改写",
        })
        client.patch(f"{endpoint}/offset", headers=headers, json={
            "run_id": run, "item_id": items[0], "offset_ms": 125, "apply_to_following": False,
        })
        confirmation = client.put(f"{path}/workflow/review", headers=headers, json={"run_id": run}).json()
        derived = client.post(f"{path}/snapshots/from-review", headers=headers | {"Idempotency-Key": "derive"},
                              json={"run_id": run}).json()["id"]
        wait_task(client, derived, "succeeded")
        with client.app.state.tasks.database() as repository:
            run_row = repository.run(project, run)
            snapshot_id = run_row.snapshot_id

    database = tmp_path / "workbench.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute("DROP TABLE review_selections")
        connection.executescript("""
            CREATE TABLE review_decisions (
                project_id TEXT NOT NULL, revision INTEGER NOT NULL, item_id TEXT NOT NULL,
                run_id TEXT NOT NULL, snapshot_id TEXT NOT NULL, selected BOOLEAN NOT NULL,
                actor_id TEXT NOT NULL, changed_at TEXT NOT NULL,
                PRIMARY KEY (project_id, revision, item_id)
            );
            CREATE TABLE review_revisions (project_id TEXT PRIMARY KEY, revision INTEGER NOT NULL);
            CREATE TABLE review_resets (
                run_id TEXT NOT NULL, revision INTEGER NOT NULL, actor_id TEXT NOT NULL,
                changed_at TEXT NOT NULL, PRIMARY KEY (run_id, revision)
            );
        """)
        connection.executemany(
            "INSERT INTO review_decisions VALUES (?, ?, ?, ?, ?, ?, 'local-owner', '2026-01-01T00:00:00+00:00')", [
                (project, 1, items[0], run, snapshot_id, 0),
                (project, 3, items[0], run, snapshot_id, 1),
                (project, 1, items[1], run, snapshot_id, 0),
            ],
        )
        connection.execute(
            "INSERT INTO review_resets VALUES (?, 2, 'local-owner', '2026-01-01T00:00:00+00:00')", (run,),
        )
        connection.execute("INSERT INTO review_revisions VALUES (?, 3)", (project,))
        workflow = json.loads(connection.execute(
            "SELECT data FROM project_workflows WHERE project_id = ?", (project,),
        ).fetchone()[0])
        workflow["review"] = {**confirmation["review"], "revision": 3}
        connection.execute("UPDATE project_workflows SET data = ? WHERE project_id = ?", (json.dumps(workflow), project))
        summary = json.loads(connection.execute(
            "SELECT summary FROM source_snapshots WHERE id = ?", (derived,),
        ).fetchone()[0])
        summary["part"]["title"] = "审核另存 · P1 · 修订 3"
        summary["part"]["revision"] = 3
        connection.execute("UPDATE source_snapshots SET summary = ? WHERE id = ?", (json.dumps(summary), derived))
        connection.execute("UPDATE tasks SET inputs = json_set(inputs, '$.title', ?) WHERE id = ?", (
            "审核另存 · P1 · 修订 3", derived,
        ))
        connection.execute("UPDATE schema_version SET version = 43")

    with open_client(tmp_path) as client:
        headers = connect_session(client)
        page = get_review(client, f"{path}/review", run)
        assert [(row["item_id"], row["selected"], row["selection_source"]) for row in page["items"]] == [
            (items[0], True, "manual"), (items[1], True, "suggestion"),
        ]
        assert (page["items"][0]["text"], page["items"][0]["offset_ms"]) == ("保留改写", 125)
        restored = client.get(f"{path}/inputs").json()["workflow"]["review"]
        assert restored == {"run_id": run, "token": confirmation["review"]["token"]}
        derived_row = client.get(f"{path}/snapshots/{derived}/items").json()["items"][0]
        assert derived_row["text"] == "保留改写" and derived_row["time_ms"] == 1125

    with sqlite3.connect(database) as connection:
        for table in ("review_decisions", "review_revisions", "review_resets"):
            assert connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,),
            ).fetchone() is None
        assert connection.execute("SELECT COUNT(*) FROM review_selections").fetchone() == (1,)
        summary = json.loads(connection.execute(
            "SELECT summary FROM source_snapshots WHERE id = ?", (derived,),
        ).fetchone()[0])
        assert summary["part"]["title"] == "审核另存 · P1" and "revision" not in summary["part"]
        task_inputs = json.loads(connection.execute("SELECT inputs FROM tasks WHERE id = ?", (derived,)).fetchone()[0])
        assert task_inputs["title"] == "审核另存 · P1"
        assert Path(str(database) + ".v43.bak").is_file()


def test_review_text_persists_and_is_used_for_search_and_preview(tmp_path):
    samples = [source("合成原文", 1000, 0)]
    with app_with_inputs(tmp_path, samples) as client:
        headers = connect_session(client)
        project = create_project(client, headers)
        snapshot = download(client, project, headers).json()["id"]
        wait_task(client, snapshot, "succeeded")
        project_url = f"{API}/projects/{project}"
        endpoint = f"{project_url}/review"
        run = classify(client, project, {"kind": "classify", "snapshot_id": snapshot, "skip_analysis": True},
                       headers).json()["id"]
        item = get_review(client, endpoint, run)["items"][0]
        command = {"run_id": run, "item_id": item["item_id"], "text": "合成改写"}
        assert client.patch(f"{endpoint}/text", json={**command, "text": "  "}, headers=headers).status_code == 422
        response = client.patch(f"{endpoint}/text", json=command, headers=headers)
        assert response.json() == {"changed_count": 1, "selected_count": 1}
        assert client.patch(f"{endpoint}/text", json=command, headers=headers).json()["changed_count"] == 0

    with app_with_inputs(tmp_path, samples) as client:
        headers = connect_session(client)
        page = get_review(client, endpoint, run, q="合成改写")
        assert page["items"] == [{**item, "text": "合成改写", "text_edited": True}]
        assert not get_review(client, endpoint, run, q="合成原文")["items"]
        preview = client.get(f"{project_url}/send-preview", params={"run_id": run})
        assert preview.status_code == 200, preview.text
        assert preview.json()["items"][0]["text"] == "合成改写"
        bulk = {"run_id": run, "filters": {"q": "改写"}, "action": "replace",
                "find": "改写", "replacement": "原文"}
        url = endpoint + "/bulk-text/preview"
        protected = client.post(url, headers=headers, json=bulk).json()
        assert protected["conflicts"] == 1 and protected["changed"] == 0
        override = client.post(url, headers=headers, json=bulk | {"include_edited": True}).json()
        assert override["sample"][0]["after"] == "合成原文"
        assert client.patch(f"{endpoint}/text", json=command, headers=headers).json()["changed_count"] == 0
        command["text"] = None
        assert client.patch(f"{endpoint}/text", json=command, headers=headers).json()["changed_count"] == 1
        assert get_review(client, endpoint, run)["items"] == [item]


@pytest.mark.parametrize("format, ass_content, legacy", [
    ("ass", True, False),
    ("txt", True, False),
    ("srt", False, False),
    ("txt", False, False),
    ("srt", False, True),
])
def test_nearby_subtitles_deduplicate_by_track_exact_range_and_plaintext(tmp_path, format, ass_content, legacy):
    same = "合成台词"
    styled = r"{\i1}合成台词{\i0}" if ass_content else "<i>合成台词</i>"
    dialogues = [
        (1000, 3000, same),
        (1000, 3000, "另一行"),
        *[(1000, 3000, styled)] * 12,
        (1000, 3010, same),
        (1010, 3000, same),
        (1000, 3000, "合成台词！"),
        (3000, 4000, same),
        (7000, 8000, "窗口边界"),
        (7010, 8000, "窗口之外"),
    ]
    if ass_content:
        subtitle = "[Events]\n" + "\n".join(
            f"Dialogue: {index % 2},0:00:{start // 1000:02}.{start % 1000 // 10:02},"
            f"0:00:{end // 1000:02}.{end % 1000 // 10:02},Style{index % 2},,0,0,0,,{value}"
            for index, (start, end, value) in enumerate(dialogues)
        )
    else:
        subtitle = "\r\n\r\n".join(
            f"{index}\r\n00:00:{start // 1000:02},{start % 1000:03} --> "
            f"00:00:{end // 1000:02},{end % 1000:03}\r\n{value}"
            for index, (start, end, value) in enumerate(dialogues, start=1)
        )

    with app_with_inputs(tmp_path, [source(same, 2000, 0)]) as client:
        headers = connect_session(client)
        project = create_project(client, headers)
        project_url = f"{API}/projects/{project}"
        snapshot = download(client, project, headers).json()["id"]
        wait_task(client, snapshot, "succeeded")
        upload = client.post(
            f"{project_url}/subtitles", params={"format": format},
            content=subtitle.encode(), headers={**headers, "Content-Type": "application/octet-stream"},
        )
        assert upload.status_code == 201, upload.text
        assert upload.json()["cue_count"] == len(dialogues)
        body = {"kind": "classify", "snapshot_id": snapshot,
                "subtitle_version_id": upload.json()["subtitle_version_id"], "llm_config_version": 0}
        if not legacy:
            body["foreign_subtitle_version_id"] = upload_subtitle(
                client, project, headers, [(1, 3, same), (1, 3, f"<i>{same}</i>")], "foreign.srt",
            )
        run = classify(client, project, body, headers).json()["id"]
        wait_task(client, run, "succeeded")

        prefix = "" if legacy else "zh:"
        citation = f"{prefix}c3"
        with client.app.state.review.database(write=True) as repository:
            if legacy:
                stored_run = repository.session.get(AnalysisRunRow, run)
                stored_run.inputs = {**stored_run.inputs, "strategy": "full"}
            [item] = repository.analysis_source_items(snapshot)
            stored = repository.session.get(ClassificationRow, (run, item.source_key))
            stored.result = {**stored.result, "cue_ids": [citation]}

        [row] = get_review(client, f"{project_url}/review", run)["items"]
        nearby = row["nearby_cues"]
        assert [cue["id"] for cue in nearby] == [
            f"{prefix}c1", *([] if legacy else ["ja:c1"]), f"{prefix}c2",
            f"{prefix}c15", f"{prefix}c17", f"{prefix}c16", f"{prefix}c18", f"{prefix}c19",
        ]
        assert [(cue["start_ms"], cue["end_ms"], cue["plaintext"]) for cue in nearby if cue["id"].startswith(prefix)
                and not cue["id"].startswith("ja:")] == [
            (1000, 3000, same), (1000, 3000, "另一行"), (1000, 3010, same), (1000, 3000, "合成台词！"),
            (1010, 3000, same), (3000, 4000, same), (7000, 8000, "窗口边界"),
        ]
        assert row["classification"]["cue_ids"] == [citation]
        assert [(cue["id"], cue["plaintext"]) for cue in row["evidence_cues"]] == [(citation, same)]


def test_review_filters_evidence_and_run_isolation(tmp_path):
    samples = [source(text, 2000, index) for index, (text, _) in enumerate(LABELED)]
    samples[5] = samples[5].model_copy(update={"font_size": 18})
    client = app_with_inputs(tmp_path, samples)
    with client:
        headers = connect_session(client)
        project, body = prepare(client, headers)
        endpoint = f"{API}/projects/{project}/review"
        run = classify(client, project, body, headers).json()["id"]
        wait_task(client, run, "succeeded")

        repository_factory = client.app.state.review.database
        with repository_factory(write=True) as repository:
            inputs = repository.analysis_input(run)
            keys = [item.source_key for item in repository.analysis_source_items(inputs.snapshot_id)]
            cue = repository.cues(inputs.subtitle_version_id)[0]
            cases = [
                Classification(id=keys[0], category="translation", reason="合成理由", cue_ids=[f"zh:{cue.id}", "ja:c1"]),
                Classification(id=keys[1], category="other"),
                Classification(id=keys[2], category="other", diagnostic="needs_review"),
                Classification(id=keys[3], category="other", diagnostic="needs_review"),
                Classification(id=keys[4], category="translation", diagnostic="needs_review"),
                Classification(id=keys[5], category="other"),
                Classification(id=keys[6], diagnostic="invalid_response"),
            ]
            for case in cases:
                repository.session.get(ClassificationRow, (inputs.id, case.id)).result = case.model_dump()

        page = get_review(client, endpoint, run)
        assert page["selected_count"] == 2
        first_page = get_review(client, endpoint, run, limit=1)
        assert first_page["has_needs_review"] is True
        assert [row["item_id"] for row in first_page["items"]] == [keys[0]]
        assert get_review(client, endpoint, run, q="无匹配")["has_needs_review"] is True
        for category, expected in (("other", [keys[1], keys[5]]), ("translation", [keys[0]]),
                                   ("needs_review", keys[2:5])):
            assert [row["item_id"] for row in get_review(client, endpoint, run, category=category)["items"]] == expected
        assert [row["selected"] for row in page["items"]] == [False, True, False, False, False, True, False]
        assert page["items"][5]["font_size"] == 18
        first = page["items"][0]
        assert first["classification"]["reason"] == "合成理由"
        assert [item["id"] for item in first["evidence_cues"]] == [f"zh:{cue.id}", "ja:c1"]
        assert {item["id"][:2] for item in first["nearby_cues"]} == {"ja", "zh"}
        assert first["evidence_cues"][0]["plaintext"] == cue.plaintext
        filtered = get_review(client, endpoint, run, category="needs_review",
                              selected=False, q=LABELED[3][0][:4])
        assert [row["item_id"] for row in filtered["items"]] == [keys[3]]
        assert filtered["selected_count"] == 2
        assert [row["item_id"] for row in get_review(client, endpoint, run, selected=True)["items"]] == [keys[1], keys[5]]
        assert not get_review(client, endpoint, run, q="%")["items"]
        assert client.get(endpoint, params={"run_id": run, "q": "x" * 201}).status_code == 422
        assert patch_review(client, endpoint, run, 0, [keys[0]], True, {}).status_code == 403
        assert patch_review(client, endpoint, run, 0, [keys[0]], True, headers).json() == {
            "changed_count": 1, "selected_count": 3,
        }
        assert patch_review(client, endpoint, run, 1, [keys[0], keys[0]], True, headers).json() == {
            "changed_count": 0, "selected_count": 3,
        }
        assert patch_review(client, endpoint, run, 1, [keys[1], "missing"], False, headers).status_code == 404

        rerun = classify(client, project, body, headers, key="alternate").json()["id"]
        wait_task(client, rerun, "succeeded")
        new = get_review(client, endpoint, rerun)
        assert all(row["selection_source"] == "suggestion" for row in new["items"])
        old = get_review(client, endpoint, run)
        assert old["items"][0]["selected"] and old["items"][0]["selection_source"] == "manual"
        assert old["items"][0]["classification"] == first["classification"]
        assert old["items"][1]["selected"]
        assert old["items"][5]["selected"] and old["items"][5]["selection_source"] == "suggestion"

        other_project = create_project(client, headers, name="另一个合成项目")
        other_endpoint = f"{API}/projects/{other_project}/review"
        assert client.get(other_endpoint, params={"run_id": run}).status_code == 404
        assert patch_review(client, other_endpoint, run, 1, [keys[0]], False, headers).status_code == 404

        reset = client.post(f"{endpoint}/reset", json={"run_id": run}, headers=headers)
        assert reset.status_code == 200, reset.text
        assert reset.json() == {"changed_count": 1, "selected_count": 2}
        small = get_review(client, endpoint, run)["items"][5]
        assert small["selected"] and small["selection_source"] == "suggestion"
        assert patch_review(client, endpoint, run, 2, [keys[5]], False, headers).json() == {
            "changed_count": 1, "selected_count": 1,
        }
        manual = get_review(client, endpoint, run)["items"][5]
        assert not manual["selected"] and manual["selection_source"] == "manual"


def populate_large_run(client, headers, extra_count=9999, diagnostic=None):
    project, body = prepare(client, headers)
    run = classify(client, project, body, headers).json()["id"]
    wait_task(client, run, "succeeded")
    with client.app.state.review.database(write=True) as repository:
        inputs = repository.analysis_input(run)
        original = repository.analysis_source_items(inputs.snapshot_id)[0]
        extra = [
            original.model_copy(update={"source_key": f"id:{index:05}", "time_ms": 2000 + index // 100})
            for index in range(extra_count)
        ]
        repository.add_source_items(inputs.snapshot_id, [
            (SourceItem(text=item.text, time_ms=item.time_ms, color=item.color_rgb, font_size=item.font_size,
                        mode=item.mode), item)
            for item in extra
        ])
        repository.save_classifications(inputs, [
            Classification(id=item.source_key, category="other", diagnostic=diagnostic) for item in extra
        ])
    return project, run


def test_bulk_review_selection_matches_all_filters_across_pages(tmp_path):
    with app_with_inputs(tmp_path, [source("你已经知道了？", 2000, 0)]) as client:
        headers = connect_session(client)
        project, run = populate_large_run(client, headers, extra_count=599)
        endpoint = f"{API}/projects/{project}/review"
        first = get_review(client, endpoint, run, category="other", selected=True, limit=500)
        unselected, edited = [row["item_id"] for row in first["items"][:2]]
        assert patch_review(client, endpoint, run, 0, [unselected], False, headers).status_code == 200
        edit = client.patch(f"{endpoint}/text", headers=headers, json={
            "run_id": run, "item_id": edited, "text": "合成改写",
        })
        assert edit.status_code == 200
        query = "已经知道"

        def bulk(revision, prior_selected, selected, q=query):
            return client.patch(f"{endpoint}/selection", headers=headers, json={
                "run_id": run,
                "filters": {"category": "other", "selected": prior_selected, "q": q}, "selected": selected,
            })

        assert bulk(1, True, False, "无匹配").json() == {"changed_count": 0, "selected_count": 598}
        assert bulk(1, True, False).json() == {"changed_count": 597, "selected_count": 1}
        assert bulk(1, True, False).json() == {"changed_count": 0, "selected_count": 1}
        assert bulk(1, False, True).json() == {"changed_count": 598, "selected_count": 599}

        first = get_review(client, endpoint, run, category="other", selected=True, q=query, limit=500)
        assert len(first["items"]) == 500 and first["next_cursor"]
        second = get_review(client, endpoint, run, category="other", selected=True, q=query,
                            limit=500, cursor=first["next_cursor"])
        assert len(second["items"]) == 98
        assert all(row["selected"] and row["selection_source"] == "manual" for row in second["items"])
        outside = get_review(client, endpoint, run, category="translation")["items"]
        assert len(outside) == 1 and not outside[0]["selected"] and outside[0]["selection_source"] == "suggestion"
        assert bulk(1, True, False, "合成改写").json() == {"changed_count": 1, "selected_count": 598}


def test_bulk_needs_review_selection_across_pages(tmp_path):
    with app_with_inputs(tmp_path, [source("你已经知道了？", 2000, 0)]) as client:
        headers = connect_session(client)
        project, run = populate_large_run(client, headers, extra_count=501, diagnostic="needs_review")
        endpoint = f"{API}/projects/{project}/review"
        response = client.patch(f"{endpoint}/selection", headers=headers, json={
            "run_id": run, "selected": True,
            "filters": {"category": "needs_review", "selected": False, "q": "已经知道"},
        })
        assert response.status_code == 200, response.text
        assert response.json() == {"changed_count": 501, "selected_count": 501}
        remaining = get_review(client, endpoint, run, category="needs_review", selected=False)
        assert remaining["items"] == [] and remaining["has_needs_review"] is True


def test_review_10000_items_concurrent_changes_and_restart(tmp_path):
    client = app_with_inputs(tmp_path, [source("你已经知道了？", 2000, 0)])
    with client:
        headers = connect_session(client)
        project, run = populate_large_run(client, headers)
        endpoint = f"{API}/projects/{project}/review"
        positions = []
        tokens = []
        first_ids = []
        while True:
            page = get_review(client, endpoint, run, limit=100, **({"cursor": tokens[-1]} if tokens else {}))
            assert page["selected_count"] == 9999 and len(page["items"]) == 100
            positions.extend((row["time_ms"], row["item_id"]) for row in page["items"])
            if len(tokens) < 2:
                first_ids.append([row["item_id"] for row in page["items"]])
            if page["next_cursor"] is None:
                break
            tokens.append(page["next_cursor"])
        assert len(positions) == 10_000
        assert positions == sorted(set(positions))
        assert client.get(endpoint, params={"run_id": run, "cursor": tokens[0], "selected": True}).status_code == 400

        barrier = Barrier(2)

        def apply(ids):
            barrier.wait(timeout=5)
            return patch_review(client, endpoint, run, 0, ids, False, headers)

        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(apply, first_ids))
        for index, response in enumerate(responses):
            if response.status_code == 503:
                assert response.json()["error"]["code"] == "database_busy"
                assert response.json()["error"]["retryable"]
                responses[index] = patch_review(client, endpoint, run, 0, first_ids[index], False, headers)
        assert [response.status_code for response in responses] == [200, 200]
        assert [response.json()["changed_count"] for response in responses] == [100, 100]

    client = open_client(tmp_path)
    with client:
        connect_session(client)
        for index, params in enumerate([{}, {"cursor": tokens[0]}]):
            page = get_review(client, endpoint, run, limit=100, **params)
            assert sum(row["selection_source"] == "manual" for row in page["items"]) == 100
            assert all(not row["selected"] for row in page["items"] if row["selection_source"] == "manual")
        with sqlite3.connect(tmp_path / "workbench.sqlite3") as connection:
            assert connection.execute("SELECT COUNT(*) FROM review_selections").fetchone() == (200,)


@pytest.mark.parametrize("version", [3, 19, 20, 25])
def test_upgrade_preserves_run_and_creates_backup(tmp_path, monkeypatch, version):
    client = app_with_inputs(tmp_path, [source("你已经知道了？", 2000, 0)])
    with monkeypatch.context() as patch:
        if version < 20:
            patch.setattr(AnalysisRunRow.__table__.c.subtitle_version_id, "nullable", False)
        with client:
            headers = connect_session(client)
            project, body = prepare(client, headers)
            run = classify(client, project, body, headers).json()["id"]
            wait_task(client, run, "succeeded")
            endpoint = f"{API}/projects/{project}/review"
            if version == 19:
                item = get_review(client, endpoint, run)["items"][0]["item_id"]
                assert patch_review(client, endpoint, run, 0, [item], True, headers).status_code == 200
                assert client.post(f"{endpoint}/reset", json={"run_id": run},
                                   headers=headers).status_code == 200
    path = tmp_path / "workbench.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute("DROP TABLE review_offsets")
        connection.execute("DROP TABLE review_texts")
        connection.execute("UPDATE schema_version SET version = ?", (version,))

    client = open_client(tmp_path)
    with client:
        headers = connect_session(client)
        page = get_review(client, endpoint, run)
        row = page["items"][0]
        assert row["offset_ms"] == 0
        assert row["classification"]["category"] == "translation" and not row["selected"]
        skipped = classify(client, project, {"kind": "classify", "snapshot_id": body["snapshot_id"],
                                              "skip_analysis": True}, headers, key="skip")
        assert skipped.status_code == 202, skipped.text
    with sqlite3.connect(Path(str(path) + f".v{version}.bak")) as backup:
        assert backup.execute("SELECT version FROM schema_version").fetchone() == (version,)
        columns = backup.execute("PRAGMA table_info(analysis_runs)").fetchall()
        assert next(column[3] for column in columns if column[1] == "subtitle_version_id") == (version < 20)


def test_generic_filter_review_defaults_filtering_bulk_selection_export_and_send_preview(tmp_path):
    items = [
        source("正常讨论", 1000, 1),
        source("加群广告", 2000, 2),
        source("不确定含义", 3000, 3),
    ]
    with app_with_inputs(tmp_path, items) as client:
        headers = connect_session(client)
        project, base = prepare(client, headers)
        preset = client.post(f"{API}/presets", headers=headers, json={
            "format_version": 1, "name": "广告过滤", "operations": ["filter"],
            "subtitle_policy": "none", "instructions": "过滤广告",
        }).json()
        run = classify(client, project, {
            "kind": "classify", "snapshot_id": base["snapshot_id"], "llm_config_version": 0,
            "preset_id": preset["id"],
        }, headers, key="generic-rev").json()["id"]
        wait_task(client, run, "succeeded")

        endpoint = f"{API}/projects/{project}/review"
        page = get_review(client, endpoint, run)
        assert page["selected_count"] == 1
        assert page["has_needs_review"] is True
        assert [(row["text"], row["classification"]["decision"], row["selected"]) for row in page["items"]] == [
            ("正常讨论", "keep", True),
            ("加群广告", "exclude", False),
            ("不确定含义", "review", False),
        ]

        # Filter by decision and needs_review.
        assert [r["text"] for r in get_review(client, endpoint, run, decision="exclude")["items"]] == ["加群广告"]
        assert [r["text"] for r in get_review(client, endpoint, run, decision="review")["items"]] == ["不确定含义"]
        assert [r["text"] for r in get_review(client, endpoint, run, category="needs_review")["items"]] == ["不确定含义"]

        # Bulk select decision=review across pages.
        bulk = client.patch(f"{endpoint}/selection", headers=headers, json={
            "run_id": run,
            "filters": {"decision": "review"}, "selected": True,
        })
        assert bulk.status_code == 200 and bulk.json()["selected_count"] == 2

        # Export & send preview agree on selected items.
        preview_export = client.post(f"{API}/projects/{project}/exports/preview", headers=headers, json={
            "run_id": run, "format": "json",
            "original_text": False, "original_time": False, "selected_only": True, "compatible_only": False,
        }).json()
        assert preview_export["count"] == 2

        send_preview = client.get(f"{API}/projects/{project}/send-preview", params={"run_id": run}).json()
        assert send_preview["selected_count"] == 2
        assert [item["text"] for item in send_preview["items"]] == ["正常讨论", "不确定含义"]
