import asyncio
from codecs import BOM_UTF16_BE, BOM_UTF16_LE
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime
from functools import partial
from hashlib import sha256
import json
import sqlite3
from threading import Event
from types import SimpleNamespace

import pytest

from sqlalchemy import text

from danmaku.adapters.bilibili import BilibiliSource, platform_error
from danmaku.adapters.credentials import MemoryCredentialStore
from danmaku.application.sessions import LocalSession, LocalSessions
from danmaku.application.tasks.service import Tasks
from danmaku.domain.inputs import CidPart, SourceBatch, SourceItem, VideoPart, Workflow
from danmaku.domain.workbench import Principal, WorkbenchError
from danmaku.persistence.database import SCHEMA_VERSION, Database
from danmaku.persistence.repository import ProjectRow, TaskEventRow, TaskRow

from test_sending import seed_send
from test_workbench import API, ORIGIN, PROJECT, create_project, download, open_client, connect_session, wait_task

BINARY = {"Content-Type": "application/octet-stream"}
SRT = "1\n00:00:01,000 --> 00:00:04,500\n合成中文\n第二行\n"
ASS = r"""[Script Info]
ScriptType: v4.00+
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:03.10,0:00:05.20,Main,,0,0,0,,{\i1}虚构对白{\i0}\N下一行
Dialogue: 0,0:00:01.00,0:00:04.00,Alt,,0,0,0,,同一时间轴
Comment: 0,0:00:01.00,0:00:04.00,Alt,,0,0,0,,虚构注释
Dialogue: 0,0:00:02.00,0:00:03.00,Alt,,0,0,0,,{\p1}m 0 0 l 10 10{\p0}
"""


def upload(client, project, headers, blob, format="srt"):
    return client.post(f"{API}/projects/{project}/subtitles",
                       params={"format": format},
                       headers=headers | BINARY, content=blob)


def completed_snapshot(client, project, headers, key):
    response = download(client, project, headers, key)
    assert response.status_code == 202
    return wait_task(client, response.json()["id"], "succeeded")["id"]


def skipped_run(client, path, headers, snapshot_id, key):
    response = client.post(f"{path}/tasks", headers=headers | {"Idempotency-Key": key},
                           json={"kind": "classify", "snapshot_id": snapshot_id, "skip_analysis": True})
    assert response.status_code == 202
    return wait_task(client, response.json()["id"], "succeeded")["id"]


def stored_workflow(client, project):
    with client.app.state.projects.database() as repository:
        return repository.workflow(project).model_dump(mode="json")


@pytest.fixture
def workflow_client(tmp_path):
    async def execute(record):
        part = VideoPart(bvid=record.source_bvid, page=1, cid="42", title="合成分 P", duration_ms=12_000)
        item = SourceItem(platform_id="2001", text="合成弹幕", time_ms=1000, color=0xFFFFFF, font_size=25, mode=1)
        return SourceBatch(part=part, segment_count=1, segment=0, items=[item])

    with open_client(tmp_path, execute_batch=execute, credential_store=MemoryCredentialStore()) as client:
        yield client


def test_project_parts_and_subtitle_upload(tmp_path):
    client = open_client(tmp_path)
    with client:
        headers = connect_session(client)
        parts = client.get(f"{API}/videos/{PROJECT['source_bvid']}/parts").json()
        assert [part["page"] for part in parts] == [1, 2]
        invalid = client.post(f"{API}/projects?source=mock", headers=headers,
                              json={**PROJECT, "source_page": 3})
        assert invalid.status_code == 422 and invalid.json()["error"]["code"] == "video_part_required"
        response = client.post(f"{API}/projects?source=mock", headers=headers,
                               json={**PROJECT, "source_page": 2})
        assert response.status_code == 201
        project = response.json()["id"]
        path = f"{API}/projects/{project}"
        assert client.get(f"{path}/inputs").json()["parts"]["source"] == parts[1]

        original = SRT.replace("00:00:04,500", "01:00:00,001").encode("gb18030")
        srt = upload(client, project, headers, original)
        assert srt.status_code == 201
        assert srt.json()["encoding"] == "gb18030"
        assert srt.json()["sha256"] == sha256(original).hexdigest()
        assert upload(client, project, headers, original).json() == srt.json()
        ass = upload(client, project, headers, ASS.encode(), format="ass")
        assert ass.status_code == 201
        assert ass.json()["encoding"] == "utf-8"
        assert ass.json()["cue_count"] == 2
        assert ass.json()["warnings"] == [{"line": 7, "code": "non_text"}, {"line": 8, "code": "non_text"}]
        txt = upload(client, project, headers, ASS.encode(), format="txt")
        assert txt.status_code == 201
        assert txt.json()["format"] == "txt"
        assert txt.json()["cue_count"] == ass.json()["cue_count"]
        assert txt.json()["warnings"] == ass.json()["warnings"]
        invalid_txt = upload(client, project, headers, b"plain text", format="txt")
        assert invalid_txt.status_code == 422
        assert "TXT 文件不符合要求" in invalid_txt.json()["error"]["message"]
        detail = client.get(path).json()
        assert sorted(detail["subtitle_version_ids"]) == sorted(
            version.json()["subtitle_version_id"] for version in (srt, ass, txt)
        )

        for malformed in ("00:00:00,001", "00:99:00,001"):
            result = upload(client, project, headers, SRT.replace("00:00:04,500", malformed).encode())
            assert result.status_code == 422 and "第 2 行" in result.json()["error"]["message"]
        at_video_end = original.replace(b"00:00:01,000", b"01:00:00,000")
        result = upload(client, project, headers, at_video_end)
        assert result.status_code == 422 and "第 2 行" in result.json()["error"]["message"]
        bad_encoding = upload(client, project, headers, b"\xff")
        assert bad_encoding.status_code == 422
        error = bad_encoding.json()["error"]
        assert error["code"] == "subtitle_bad_encoding"
        assert error["message"] == "无法识别字幕文件编码，请检查文件或换一份文件重试"
        malformed_txt = upload(client, project, headers, SRT.replace("00:00:01,000", "00:99:01,000").encode(), "txt")
        assert malformed_txt.json()["error"]["code"] == "subtitle_invalid_cue"
        assert malformed_txt.status_code == 422 and "第 2 行" in malformed_txt.json()["error"]["message"]
        assert upload(client, project, headers, b"").json()["error"]["code"] == "subtitle_empty"
        assert upload(client, project, headers, b"x" * (2 * 1024 * 1024 + 1)).status_code == 413
        assert upload(client, project, {}, original).status_code == 403
        assert upload(client, "other-project", headers, original).status_code == 404
        assert client.get(f"{API}/projects/other-project/inputs").status_code == 404

    with sqlite3.connect(tmp_path / "workbench.sqlite3") as conn:
        cues = [json.loads(row[0]) for row in conn.execute("SELECT cue FROM subtitle_cues")]
        assert {cue["plaintext"] for cue in cues} == {"合成中文\n第二行", "虚构对白\n下一行", "同一时间轴"}
        assert {cue["style"] for cue in cues} == {"Default", "Main", "Alt"}
        assert next(cue["end_ms"] for cue in cues if cue["style"] == "Default") == 3_600_001
        assert conn.execute("SELECT count(*) FROM subtitle_versions").fetchone() == (3,)
        saved = conn.execute("SELECT original FROM subtitle_versions WHERE id=?",
                             (srt.json()["subtitle_version_id"],)).fetchone()
        assert saved == (original,)


@pytest.mark.parametrize("format", ["srt", "txt"])
@pytest.mark.parametrize("codec, bom, encoding", [
    ("utf-8-sig", b"", "utf-8"),
    ("utf-16-le", BOM_UTF16_LE, "utf-16"),
    ("utf-16-be", BOM_UTF16_BE, "utf-16"),
])
def test_upload_srt_content_with_bom_and_formatting(tmp_path, format, codec, bom, encoding):
    subtitle = (
        '1\r\n00:00:01,125 --> 00:00:04,750\r\n'
        '<font color="#ffffff"><i>合成台詞 &amp; 記号</i></font><br />次の行 &lt;b&gt;\r\n'
        'R&notebook\r\n'
    )
    original = bom + subtitle.encode(codec)
    with open_client(tmp_path) as client:
        headers = connect_session(client)
        project = create_project(client, headers)
        path = f"{API}/projects/{project}/subtitles"
        filename = f"synthetic.{format}"
        params = {"format": format, "filename": filename, "language": "foreign"}
        response = client.post(path, params=params, headers=headers | BINARY, content=original)
        assert response.status_code == 201
        version = response.json()
        assert (version["format"], version["filename"]) == ("srt", filename)
        assert version["encoding"] == encoding
        assert version["cue_count"] == 1
        assert client.post(path, params=params, headers=headers | BINARY, content=original).json() == version
        inputs = client.get(f"{API}/projects/{project}/inputs").json()
        assert inputs["workflow"]["foreign_subtitle_id"] == version["subtitle_version_id"]

    with sqlite3.connect(tmp_path / "workbench.sqlite3") as conn:
        assert conn.execute("SELECT original FROM subtitle_versions").fetchone() == (original,)
        cue = json.loads(conn.execute("SELECT cue FROM subtitle_cues").fetchone()[0])
        assert (cue["start_ms"], cue["end_ms"]) == (1125, 4750)
        assert cue["plaintext"] == "合成台詞 & 記号\n次の行 <b>\nR&notebook"


@pytest.mark.parametrize("codec,text,encoding", [
    ("utf-8", "Plain English", "utf-8"),
    ("utf-16", "合成中文", "utf-16"),
    ("gb18030", "合成中文", "gb18030"),
    ("shift_jis", "ｱ", "shift_jis"),
])
def test_upload_detects_subtitle_encoding(tmp_path, codec, text, encoding):
    original = SRT.replace("合成中文", text).encode(codec)
    with open_client(tmp_path) as client:
        headers = connect_session(client)
        project = create_project(client, headers)
        response = upload(client, project, headers, original)
        assert response.status_code == 201
        assert response.json()["encoding"] == encoding


def test_delete_unused_subtitle_is_owner_scoped_and_removes_original_and_cues(tmp_path):
    sessions = LocalSessions()
    with open_client(tmp_path, sessions=sessions) as client:
        headers = connect_session(client)
        project = create_project(client, headers)
        other_project = create_project(client, headers)
        path = f"{API}/projects/{project}"
        removed = upload(client, project, headers, SRT.encode()).json()["subtitle_version_id"]
        kept = upload(client, project, headers, ASS.encode(), format="ass").json()["subtitle_version_id"]
        endpoint = f"{path}/subtitles/{removed}"

        assert client.delete(endpoint).status_code == 403
        assert client.delete(f"{API}/projects/{other_project}/subtitles/{removed}", headers=headers).status_code == 404
        owner_cookie = client.cookies.get("danmaku_session")
        other = LocalSession(Principal(id="other-synthetic-owner"), "other-csrf", float("inf"))
        sessions.sessions["other-session"] = other
        client.cookies.clear()
        client.cookies.set("danmaku_session", "other-session")
        assert client.delete(endpoint, headers={"Origin": ORIGIN, "X-CSRF-Token": other.csrf_token}).status_code == 404
        client.cookies.clear()
        client.cookies.set("danmaku_session", owner_cookie)

        response = client.delete(endpoint, headers=headers)
        assert (response.status_code, response.content) == (204, b"")
        repeated = client.delete(endpoint, headers=headers)
        assert repeated.status_code == 404
        assert repeated.json()["error"]["code"] == "subtitle_not_found"
        assert client.get(path).json()["subtitle_version_ids"] == [kept]
        assert [row["subtitle_version_id"] for row in client.get(f"{path}/inputs").json()["subtitles"]] == [kept]

        with sqlite3.connect(tmp_path / "workbench.sqlite3") as conn:
            assert conn.execute("SELECT id FROM subtitle_versions").fetchall() == [(kept,)]
            assert conn.execute("SELECT DISTINCT version_id FROM subtitle_cues").fetchall() == [(kept,)]

        uploaded = upload(client, project, headers, SRT.encode())
        assert uploaded.status_code == 201 and uploaded.json()["subtitle_version_id"] == removed


def test_delete_rejects_both_subtitle_roles_used_in_analysis(tmp_path):
    async def execute(record):
        part = VideoPart(bvid=record.source_bvid, page=1, cid="42", title="合成分 P", duration_ms=12_000)
        return SourceBatch(part=part, segment_count=1, segment=0, items=[])

    with open_client(tmp_path, execute_batch=execute) as client:
        headers = connect_session(client)
        project = create_project(client, headers)
        path = f"{API}/projects/{project}"
        download = client.post(f"{path}/tasks", headers=headers | {"Idempotency-Key": "download"},
                               json={"kind": "download"})
        assert download.status_code == 202
        snapshot = download.json()["id"]
        wait_task(client, snapshot, "succeeded")
        chinese = upload(client, project, headers, SRT.encode()).json()["subtitle_version_id"]
        foreign = upload(client, project, headers, ASS.encode(), format="ass").json()["subtitle_version_id"]
        analysis = client.post(f"{path}/tasks", headers=headers | {"Idempotency-Key": "analysis"}, json={
            "kind": "classify", "snapshot_id": snapshot, "subtitle_version_id": chinese,
            "foreign_subtitle_version_id": foreign, "llm_config_version": 0,
        })
        assert analysis.status_code == 202
        for version in (chinese, foreign):
            rejected = client.delete(f"{path}/subtitles/{version}", headers=headers)
            assert rejected.status_code == 409
            assert rejected.json()["error"]["code"] == "subtitle_in_use"
        wait_task(client, analysis.json()["id"], "succeeded")
        assert set(client.get(path).json()["subtitle_version_ids"]) == {chinese, foreign}


@pytest.mark.parametrize("languages", [("foreign",), ("chinese",), ("foreign", "chinese")])
def test_deleting_selected_subtitle_clears_matching_languages_and_review(workflow_client, languages):
    client = workflow_client
    headers = connect_session(client)
    project = create_project(client, headers)
    path = f"{API}/projects/{project}"
    snapshot = completed_snapshot(client, project, headers, "download")
    run = skipped_run(client, path, headers, snapshot, "analysis")
    for language in ("foreign", "chinese"):
        subtitle = SRT if language in languages else SRT.replace("合成中文", "另一份字幕")
        result = client.post(f"{path}/subtitles", params={"format": "srt", "language": language},
                             headers=headers | BINARY, content=subtitle.encode())
        assert result.status_code == 201
        if language in languages:
            version = result.json()["subtitle_version_id"]
    unused = upload(client, project, headers, ASS.encode(), format="ass").json()["subtitle_version_id"]
    ready = {"run_id": run}
    review = client.put(f"{path}/workflow/review", headers=headers, json=ready).json()["review"]
    assert review == ready | {"token": review["token"]} and review["token"]
    with client.app.state.projects.database(write=True) as repository:
        workflow = repository.workflow(project)
        repository.save_workflow(project, workflow.model_copy(update={"analysis_id": run}))
    workflow = client.get(f"{path}/inputs").json()["workflow"]
    assert workflow["analysis_id"] == run
    assert all(workflow[f"{language}_subtitle_id"] == version for language in languages)
    assert client.delete(f"{path}/subtitles/{unused}", headers=headers).status_code == 204
    assert client.get(f"{path}/inputs").json()["workflow"] == workflow
    assert stored_workflow(client, project) == workflow

    assert client.delete(f"{path}/subtitles/{version}", headers=headers).status_code == 204
    for language in languages:
        workflow[f"{language}_subtitle_id"] = None
    workflow.update(analysis_id=None, review=None)
    assert client.get(f"{path}/inputs").json()["workflow"] == workflow
    assert stored_workflow(client, project) == workflow
    assert client.get(f"{path}/runs/{run}").status_code == 200


@pytest.mark.parametrize("deleted", ["both", "analysis", "review", "neither"])
def test_delete_analysis_clears_only_matching_workflow_references(workflow_client, deleted):
    client = workflow_client
    headers = connect_session(client)
    project = create_project(client, headers)
    path = f"{API}/projects/{project}"
    snapshot = completed_snapshot(client, project, headers, "download")
    first = skipped_run(client, path, headers, snapshot, "first-analysis")
    second = skipped_run(client, path, headers, snapshot, "second-analysis")
    ready = {"run_id": first if deleted in {"analysis", "review"} else second}
    workflow = client.put(f"{path}/workflow/review", headers=headers, json=ready).json()
    assert workflow["analysis_id"] == second and workflow["review"]["run_id"] == ready["run_id"]
    assert workflow["review"]["token"]
    assert client.get(f"{API}/projects").json()["items"][0]["activity"]["stage"] == "send"

    removed = first if deleted in {"review", "neither"} else second
    blocked = client.delete(f"{API}/tasks/{snapshot}", headers=headers)
    assert blocked.status_code == 409 and blocked.json()["error"]["code"] == "task_in_use"
    assert client.delete(f"{API}/tasks/{removed}", headers=headers).status_code == 204
    assert client.get(f"{path}/runs/{removed}").status_code == 404
    assert client.get(f"{path}/runs/{second if removed == first else first}").status_code == 200
    if removed == workflow["analysis_id"]:
        workflow["analysis_id"] = None
    if removed == ready["run_id"]:
        workflow["review"] = None
    assert client.get(f"{path}/inputs").json()["workflow"] == workflow
    assert stored_workflow(client, project) == workflow
    expected_stage = "review" if workflow["review"] is None else "send"
    assert client.get(f"{API}/projects").json()["items"][0]["activity"]["stage"] == expected_stage


def test_delete_analysis_referenced_by_send_preserves_workflow(workflow_client):
    client = workflow_client
    headers = connect_session(client)
    project = create_project(client, headers)
    path = f"{API}/projects/{project}"
    snapshot = completed_snapshot(client, project, headers, "download")
    run = skipped_run(client, path, headers, snapshot, "analysis")
    ready = {"run_id": run}
    workflow = client.put(f"{path}/workflow/review", headers=headers, json=ready).json()
    seed_send(client, project, run, 0)

    blocked = client.delete(f"{API}/tasks/{run}", headers=headers)
    assert blocked.status_code == 409 and blocked.json()["error"]["code"] == "task_in_use"
    assert client.get(f"{path}/runs/{run}").status_code == 200
    assert client.get(f"{path}/inputs").json()["workflow"] == workflow
    assert stored_workflow(client, project) == workflow


def test_deleting_selected_snapshot_invalidates_confirmation_for_historical_analysis(workflow_client):
    client = workflow_client
    headers = connect_session(client)
    project = create_project(client, headers)
    path = f"{API}/projects/{project}"
    previous = completed_snapshot(client, project, headers, "previous")
    run = skipped_run(client, path, headers, previous, "analysis")
    selected = completed_snapshot(client, project, headers, "selected")
    unselected = completed_snapshot(client, project, headers, "unselected")
    assert client.put(f"{path}/workflow/snapshot", headers=headers, json={"snapshot_id": selected}).status_code == 200
    ready = {"run_id": run}
    confirmed = client.put(f"{path}/workflow/review", headers=headers, json=ready)
    assert confirmed.status_code == 200
    with client.app.state.projects.database(write=True) as repository:
        workflow = repository.workflow(project)
        repository.save_workflow(project, workflow.model_copy(update={"analysis_id": run}))
    workflow = client.get(f"{path}/inputs").json()["workflow"]
    assert workflow["analysis_id"] == run
    assert workflow["snapshot_id"] == selected and workflow["review"] == confirmed.json()["review"]
    assert client.delete(f"{API}/tasks/{unselected}", headers=headers).status_code == 204
    assert stored_workflow(client, project) == workflow

    assert client.delete(f"{API}/tasks/{selected}", headers=headers).status_code == 204
    assert client.get(f"{path}/snapshots/{selected}/items").status_code == 404
    assert client.get(f"{path}/snapshots/{previous}/items").status_code == 200
    assert client.get(f"{path}/runs/{run}").status_code == 200
    workflow.update(snapshot_id=None, analysis_id=None, review=None)
    assert client.get(f"{path}/inputs").json()["workflow"] == workflow
    assert stored_workflow(client, project) == workflow
    assert client.get(f"{API}/projects").json()["items"][0]["activity"]["stage"] == "review"


def test_inputs_filter_dangling_workflow_fields_independently(workflow_client):
    client = workflow_client
    headers = connect_session(client)
    project = create_project(client, headers)
    other = create_project(client, headers)
    path = f"{API}/projects/{project}"
    snapshot = completed_snapshot(client, project, headers, "download")
    foreign_snapshot = completed_snapshot(client, other, headers, "other-download")
    local_run = skipped_run(client, path, headers, snapshot, "analysis")
    foreign_run = skipped_run(client, f"{API}/projects/{other}", headers, foreign_snapshot, "other-analysis")
    local_subtitle = upload(client, project, headers, SRT.encode()).json()["subtitle_version_id"]
    foreign_subtitle = upload(client, other, headers, SRT.encode()).json()["subtitle_version_id"]

    for invalid_run, invalid_snapshot, invalid_subtitle in (
        ("deleted-run", "deleted-snapshot", "deleted-subtitle"),
        (foreign_run, foreign_snapshot, foreign_subtitle),
    ):
        unfiltered = Workflow(snapshot_id=invalid_snapshot, foreign_subtitle_id=invalid_subtitle,
                              chinese_subtitle_id=local_subtitle, analysis_id=local_run,
                              review={"run_id": invalid_run})
        with client.app.state.projects.database(write=True) as repository:
            repository.save_workflow(project, unfiltered)
        inputs = client.get(f"{path}/inputs").json()
        assert inputs["workflow"] == unfiltered.model_copy(update={
            "snapshot_id": None, "foreign_subtitle_id": None, "review": None,
        }).model_dump(mode="json")
        assert stored_workflow(client, project) == unfiltered.model_dump(mode="json")
        cards = {item["id"]: item for item in client.get(f"{API}/projects").json()["items"]}
        assert cards[project]["activity"]["stage"] == "review"

        unfiltered.analysis_id = invalid_run
        unfiltered.review = unfiltered.review.model_copy(update={"run_id": local_run})
        with client.app.state.projects.database(write=True) as repository:
            repository.save_workflow(project, unfiltered)
        assert client.get(f"{path}/inputs").json()["workflow"] == unfiltered.model_copy(update={
            "snapshot_id": None, "foreign_subtitle_id": None, "analysis_id": None,
        }).model_dump(mode="json")
        assert client.get(path).json()["activity"]["stage"] == "send"


class MockLiveSource:
    def __init__(self, *, blocked=None, after_restart=False):
        self.blocked = blocked
        self.after_restart = after_restart
        self.requested = []

    async def parts(self, bvid):
        assert not self.after_restart
        return [VideoPart(bvid=bvid, page=2, cid="123456", title="合成分 P", duration_ms=400_000)]

    async def fetch(self, part, segment, count):
        self.requested.append((part.cid, segment))
        assert count == 2
        if segment == 1 and self.blocked is not None:
            self.blocked.set()
            await asyncio.Future()
        item = SourceItem(platform_id="same-id", text="合成弹幕", time_ms=1000,
                          color=0xAABBCC, font_size=25, mode=1)
        entries = [
            item.model_copy(update={"text": ""}),
            item.model_copy(update={"platform_id": "blank", "text": " \t\u3000"}),
            item,
            item,
        ] if segment == 0 else [
            item, item.model_copy(update={"platform_id": None, "time_ms": 370_000, "color": "special"}),
            item.model_copy(update={"platform_id": None, "time_ms": 400_001}),
        ]
        return SourceBatch(part=part, segment_count=count, segment=segment, items=entries)


def test_bilibili_download_preserves_old_snapshots_and_analysis_inputs(tmp_path):
    class Source(MockLiveSource):
        fail = False
        changed = False

        async def fetch(self, part, segment, count):
            if self.fail:
                raise WorkbenchError(403, "bilibili_access_denied", "合成错误")
            batch = await super().fetch(part, segment, count)
            if self.changed and segment == 0:
                batch.items[2].text = "合成修改"
            if self.changed and segment == 1:
                batch.items[-1] = batch.items[-1].model_copy(update={"platform_id": "new", "time_ms": 390_000})
            return batch

    source = Source()
    client = open_client(tmp_path, live_source=source)
    with client:
        headers = connect_session(client)
        project = create_project(client, headers, source_page=2)
        path = f"{API}/projects/{project}"

        def fetch(key, state="succeeded"):
            created = client.post(f"{path}/tasks", headers=headers | {"Idempotency-Key": key},
                                  json={"kind": "download", "mode": "bilibili"})
            assert created.status_code == 202
            task_id = created.json()["id"]
            wait_task(client, task_id, state)
            return task_id

        def snapshots():
            return {snapshot["id"]: snapshot["state"] for snapshot in client.get(f"{path}/inputs").json()["snapshots"]}

        analyzed = fetch("first")
        chinese = upload(client, project, headers, SRT.encode()).json()["subtitle_version_id"]
        foreign = upload(client, project, headers, ASS.encode(), format="ass").json()["subtitle_version_id"]
        analysis = client.post(f"{path}/tasks", headers=headers | {"Idempotency-Key": "analysis"}, json={
            "kind": "classify", "snapshot_id": analyzed, "subtitle_version_id": chinese,
            "foreign_subtitle_version_id": foreign, "llm_config_version": 0,
        })
        assert analysis.status_code == 202
        run_id = analysis.json()["id"]
        wait_task(client, run_id, "succeeded")

        unchanged = fetch("second")
        assert snapshots() == {analyzed: "complete"}
        first = client.get(f"{path}/inputs").json()["snapshots"][0]["last_pull"]
        assert first["task_id"] == unchanged and first["unchanged"] and first["previous_completed_at"]
        assert client.get(f"{API}/tasks/{unchanged}").json()["checkpoint"]["source_snapshot_id"] == analyzed
        repeated = fetch("third")
        assert snapshots() == {analyzed: "complete"}
        assert client.get(f"{path}/inputs").json()["snapshots"][0]["last_pull"]["previous_completed_at"] == first["completed_at"]
        assert client.delete(f"{API}/tasks/{analyzed}", headers=headers).status_code == 409

        source.fail = True
        failed = fetch("failed", "failed")
        assert snapshots() == {failed: "draft", analyzed: "complete"}

        source.fail = False
        source.changed = True
        latest = fetch("latest")
        expected = {latest: "complete", failed: "draft", analyzed: "complete"}
        assert snapshots() == expected
        assert client.get(path).json()["snapshot_ids"] == list(expected)
        assert client.get(f"{path}/runs/{run_id}").json()["snapshot_id"] == analyzed
        assert len(client.get(f"{path}/runs/{run_id}/classifications").json()["items"]) == 3
        assert fetch("second") == unchanged
        assert snapshots() == expected

    with sqlite3.connect(tmp_path / "workbench.sqlite3") as conn:
        assert set(conn.execute("SELECT id FROM source_snapshots")) == {(key,) for key in expected}
        assert set(conn.execute("SELECT DISTINCT snapshot_id FROM source_items")) == {(latest,), (analyzed,)}
        rows = conn.execute("SELECT task_id, snapshot_id, previous_task_id, unchanged, changes FROM source_pulls "
                            'ORDER BY "order"').fetchall()
        assert [row[:4] for row in rows] == [
            (analyzed, analyzed, None, 0), (unchanged, analyzed, analyzed, 1), (repeated, analyzed, unchanged, 1),
            (latest, latest, repeated, 0),
        ]
        assert json.loads(rows[-1][4]) == {"added": ["id:new"], "modified": ["id:same-id"], "removed": ["segment:1:2"]}
        assert conn.execute("SELECT count(*) FROM source_item_payloads").fetchone() == (6,)


@pytest.mark.parametrize("cid_segment_count", [1, 2])
def test_bv_and_cid_pulls_keep_distinct_coverage_and_merge_latest_parts(tmp_path, cid_segment_count):
    class Source:
        add_item = False

        async def parts(self, bvid):
            return [VideoPart(bvid=bvid, page=page, cid=str(40 + page), title="合成分 P", duration_ms=12_000)
                    for page in (1, 2)]

        async def plan_cid(self, cid):
            return SourceBatch(part=CidPart(cid=cid), segment_count=cid_segment_count)

        async def fetch(self, part, segment, count):
            if segment == 1:
                return SourceBatch(part=part, segment_count=count, segment=segment)
            item = SourceItem(text=f"合成弹幕 {part.cid}", time_ms=1_000, color=0xFFFFFF, font_size=25, mode=1)
            alternate = item.model_copy(update={"text": "第二条", "time_ms": 3_000})
            entries = [item, alternate, item] if isinstance(part, VideoPart) else [alternate, item, item]
            if self.add_item and part.cid == "41":
                entries.append(item.model_copy(update={"platform_id": "added", "text": "新增弹幕"}))
            return SourceBatch(part=part, segment_count=count, segment=segment, items=entries)

    source = Source()
    with open_client(tmp_path, live_source=source, credential_store=MemoryCredentialStore()) as client:
        headers = connect_session(client)
        project = create_project(client, headers)
        path = f"{API}/projects/{project}"

        def pull(key, **part):
            response = client.post(f"{path}/tasks", headers=headers | {"Idempotency-Key": key},
                                   json={"kind": "download", "mode": "bilibili", **part})
            assert response.status_code == 202
            return wait_task(client, response.json()["id"], "succeeded")

        first = pull("first", source_bvid=PROJECT["source_bvid"], source_page=1)["id"]
        cid_pull = pull("first-cid", source_cid="41")
        cid_snapshot = cid_pull["id"]
        checkpoint = {"completed_batches": cid_segment_count, "source_snapshot_id": cid_snapshot,
                      "source": {"source_cid": "41"}}
        assert cid_pull["checkpoint"] == checkpoint
        repeated = pull("repeat-cid", source_cid="41")
        assert repeated["checkpoint"] == checkpoint
        old, current = sorted(client.get(f"{path}/inputs").json()["snapshots"], key=lambda row: row["sequence"])
        assert (old["id"], old["segment_count"], old["completed_segments"], old["covered_until_ms"]) == (
            first, 1, 1, 12_000,
        )
        assert (current["id"], current["segment_count"], current["completed_segments"], current["covered_until_ms"]) == (
            cid_snapshot, cid_segment_count, cid_segment_count, 360_000 * cid_segment_count,
        )
        assert old["part"]["bvid"] == PROJECT["source_bvid"]
        assert current["part"] == {"cid": "41", "duration_ms": None}
        assert current["last_pull"]["task_id"] == repeated["id"]
        assert current["last_pull"]["unchanged"]
        with sqlite3.connect(tmp_path / "workbench.sqlite3") as connection:
            assert connection.execute("SELECT count(*) FROM source_item_payloads").fetchone() == (3,)
            assert connection.execute("SELECT count(*) FROM source_items").fetchone() == (8,)
        second = pull("second", source_bvid=PROJECT["source_bvid"], source_page=2)["id"]
        source.add_item = True
        updated = pull("updated", source_bvid=PROJECT["source_bvid"], source_page=1)["id"]
        inputs = client.get(f"{path}/inputs").json()
        assert {row["id"] for row in inputs["snapshots"]} == {first, cid_snapshot, second, updated}
        assert inputs["merge_snapshot_ids"] == [second, updated]
        endpoint = f"{path}/snapshots/merge"
        assert client.post(endpoint, headers=headers, json={"snapshot_ids": [first, second]}).status_code == 409
        merged = client.post(endpoint, headers=headers, json={"snapshot_ids": [second, updated]})
        assert merged.status_code == 200
        assert merged.json()["item_count"] == 7
        workflow = client.put(f"{path}/workflow/snapshot", headers=headers,
                              json={"snapshot_id": repeated["id"]}).json()
        assert workflow["snapshot_id"] == cid_snapshot
        assert client.delete(f"{API}/tasks/{cid_snapshot}", headers=headers).json()["error"]["code"] == "task_in_use"
        assert client.delete(f"{API}/tasks/{repeated['id']}", headers=headers).status_code == 204
        assert client.get(f"{path}/inputs").json()["workflow"] == workflow
        assert stored_workflow(client, project) == workflow
        assert client.delete(f"{API}/tasks/{cid_snapshot}", headers=headers).status_code == 204
        assert stored_workflow(client, project)["snapshot_id"] is None
        items = client.get(f"{path}/snapshots/{merged.json()['id']}/items").json()["items"]
        assert sum(item["text"] == "合成弹幕 41" for item in items) == 2
        assert sum(item["text"] == "新增弹幕" for item in items) == 1

    with sqlite3.connect(tmp_path / "workbench.sqlite3") as connection:
        change_list, = connection.execute("SELECT changes FROM source_pulls WHERE task_id = ?", (updated,)).fetchone()
        assert json.loads(change_list) == {"added": ["id:added"], "modified": [], "removed": []}
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()


@pytest.mark.parametrize(("difference", "legacy_summary"), [(1000, False), (1001, True)])
def test_target_only_project_merges_numbered_sources_and_persists_workflow(tmp_path, difference, legacy_summary):
    second_bvid = "BV0000000003"

    class Source:
        async def parts(self, bvid):
            duration = 12_000 + (difference if bvid == second_bvid else 0)
            return [VideoPart(bvid=bvid, page=1, cid="43" if bvid == second_bvid else "42", title="合成分 P",
                              video_title="合成视频", duration_ms=duration)]

        async def fetch(self, part, segment, count):
            items = [SourceItem(platform_id="1000", text="合成弹幕", time_ms=1000, color=0x12AB34,
                                font_size=25, mode=5)]
            return SourceBatch(part=part, segment_count=count, segment=segment, items=items)

    with open_client(tmp_path, live_source=Source()) as client:
        headers = connect_session(client)
        target = {"target_bvid": PROJECT["target_bvid"], "target_page": 1}
        created = client.post(f"{API}/projects?source=bilibili", headers=headers, json=target)
        assert created.status_code == 201
        project = created.json()
        assert project["name"] == "合成视频" and project["source_bvid"] is None
        path = f"{API}/projects/{project['id']}"
        assert client.get(f"{path}/inputs").json()["parts"]["source"] is None
        assert client.post(f"{path}/tasks", headers=headers | {"Idempotency-Key": "no-source"},
                           json={"kind": "download"}).json()["error"]["code"] == "source_required"

        source_ids = []
        for index, bvid in enumerate((PROJECT["source_bvid"], second_bvid), 1):
            submitted = client.post(f"{path}/tasks", headers=headers | {"Idempotency-Key": f"source-{index}"},
                                    json={"kind": "download", "mode": "bilibili", "source_bvid": bvid, "source_page": 1})
            source_id = submitted.json()["id"]
            source_ids.append(source_id)
            wait_task(client, source_id, "succeeded")
            newest = client.get(f"{path}/inputs").json()["snapshots"][0]
            assert newest["name"] == f"{index:02} 合成视频 P1 {bvid}"
            assert newest["part"]["bvid"] == bvid

        request = {"snapshot_ids": source_ids}
        preview_endpoint = f"{path}/snapshots/preview"
        preview_pages = []
        for page_number in (1, 2, 99):
            preview = client.get(preview_endpoint, params=[
                *(("snapshot_ids", snapshot_id) for snapshot_id in reversed(source_ids)),
                ("limit", "1"), ("page", str(page_number)),
            ])
            assert preview.status_code == 200
            assert preview.json()["total_count"] == 2
            preview_pages.append(preview.json())
        assert preview_pages[2] == preview_pages[1]
        preview_items = preview_pages[0]["items"] + preview_pages[1]["items"]
        assert {item["snapshot_id"] for item in preview_items} == set(source_ids)
        assert {item["snapshot_name"] for item in preview_items} == {
            f"{index:02} 合成视频 P1 {bvid}" for index, bvid in enumerate(
                (PROJECT["source_bvid"], second_bvid), 1,
            )
        }
        assert len(client.get(f"{path}/inputs").json()["snapshots"]) == 2
        merge_endpoint = f"{path}/snapshots/merge"
        result = client.post(merge_endpoint, headers=headers, json=request)
        if difference > 1000:
            assert result.status_code == 409 and result.json()["error"]["code"] == "snapshot_duration_mismatch"
            assert len(client.get(f"{path}/inputs").json()["snapshots"]) == 2
            request["confirm_duration_mismatch"] = True
            result = client.post(merge_endpoint, headers=headers, json=request)
        assert result.status_code == 200
        merged = result.json()
        assert merged["name"] == "合并01+02" and merged["item_count"] == 2
        assert merged["part"]["duration_ms"] == 12_000 + difference
        assert client.post(merge_endpoint, headers=headers, json=request).json()["id"] == merged["id"]
        assert len(client.get(f"{path}/inputs").json()["snapshots"]) == 3
        assert "member_parts" not in merged

        items_endpoint = f"{path}/snapshots/{merged['id']}/items"
        first = client.get(items_endpoint, params={"limit": 1}).json()
        second = client.get(items_endpoint, params={"limit": 1, "cursor": first["next_cursor"]}).json()
        items = first["items"] + second["items"]
        assert [(item["id"], item["time_ms"], item["text"]) for item in preview_items] == [
            (item["id"], item["time_ms"], item["text"]) for item in items
        ]
        mixed = client.get(preview_endpoint, params=[
            ("snapshot_ids", merged["id"]), ("snapshot_ids", source_ids[1]),
        ])
        assert mixed.status_code == 200 and mixed.json()["total_count"] == 3
        assert {item["snapshot_name"] for item in mixed.json()["items"]} == {merged["name"], "02 合成视频 P1 " + second_bvid}
        assert len(client.get(f"{path}/inputs").json()["snapshots"]) == 3
        assert len({item["id"] for item in items}) == 2
        assert [(item["text"], item["mode"], item["font_size"], item["color_rgb"]) for item in items] == [
            ("合成弹幕", 5, 25, 0x12AB34),
        ] * 2
        assert second["next_cursor"] is None
        assert first["total_count"] == second["total_count"] == 2
        for page_number, expected in ((1, first), (2, second), (999, second)):
            response = client.get(items_endpoint, params={"limit": 1, "page": page_number})
            assert response.status_code == 200 and response.json() == expected
        conflict = client.get(items_endpoint, params={"page": 1, "cursor": first["next_cursor"]})
        assert conflict.status_code == 422 and conflict.json()["error"]["code"] == "invalid_pagination"
        assert client.get(f"{path}/snapshots/{source_ids[0]}/items",
                          params={"cursor": first["next_cursor"]}).status_code == 400

        selected = client.put(f"{path}/workflow/snapshot", headers=headers, json={"snapshot_id": merged["id"]})
        assert selected.json()["snapshot_id"] == merged["id"]
        uploaded = client.post(f"{path}/subtitles", headers=headers | BINARY,
                               params={"format": "srt", "language": "chinese"}, content=SRT.encode())
        assert uploaded.status_code == 201
        subtitle_id = uploaded.json()["subtitle_version_id"]
        assert client.get(f"{path}/inputs").json()["workflow"]["chinese_subtitle_id"] == subtitle_id
        analysis = client.post(f"{path}/tasks", headers=headers | {"Idempotency-Key": "analysis"}, json={
            "kind": "classify", "snapshot_id": merged["id"], "subtitle_version_id": subtitle_id,
            "llm_config_version": 0,
        }).json()["id"]
        wait_task(client, analysis, "succeeded")
        classifications = f"{path}/runs/{analysis}/classifications"
        first_classification = client.get(classifications, params={"limit": 1}).json()
        next_classification = client.get(classifications, params={
            "limit": 1, "cursor": first_classification["next_cursor"],
        })
        assert next_classification.status_code == 200
        assert next_classification.json()["next_cursor"] is None
        assert [row["id"] for row in first_classification["items"] + next_classification.json()["items"]] == sorted(
            item["id"] for item in items
        )
        assert client.get(f"{path}/runs/{analysis}").json()["name"] == "合并01+02分析"
        assert client.get(path).json()["activity"] == {"stage": "review", "running": False, "active": False}
        preview = client.get(f"{path}/send-preview", params={"run_id": analysis}).json()
        assert preview["duplicate_count"] == 0 and preview["unstable_count"] == 0
        assert [part["bvid"] for part in preview["source_parts"]] == [PROJECT["source_bvid"], second_bvid]
        assert [part["duration_ms"] for part in preview["source_parts"]] == [12_000, 12_000 + difference]
        ready = {"run_id": analysis}
        endpoint = f"{path}/workflow/review"
        assert client.get(path).json()["activity"]["stage"] == "review"
        confirmed = client.put(endpoint, headers=headers, json=ready).json()["review"]
        assert confirmed == ready | {"token": confirmed["token"]} and confirmed["token"]
        assert client.get(path).json()["activity"] == {"stage": "send", "running": False, "active": False}

    with open_client(tmp_path) as client:
        headers = connect_session(client)
        inputs = client.get(f"{path}/inputs").json()
        assert inputs["workflow"]["review"] == confirmed
        card, = client.get(f"{API}/projects").json()["items"]
        assert card["activity"]["stage"] == "send"
        assert inputs["snapshots"][0]["name"] == merged["name"]
        rows = client.get(f"{path}/review", params={"run_id": analysis}).json()["items"]
        item = rows[0]
        changed = client.patch(f"{path}/review", headers=headers, json={
            "run_id": analysis,
            "item_ids": [item["item_id"]], "selected": not item["selected"],
        })
        assert changed.json()["changed_count"] == 1
        assert client.get(path).json()["activity"]["stage"] == "review"
        assert client.put(endpoint, headers=headers, json=ready).status_code == 200
        assert client.get(path).json()["activity"]["stage"] == "send"
        replacement = client.post(f"{path}/subtitles", headers=headers | BINARY,
                                  params={"format": "srt", "language": "chinese"}, content=SRT.encode())
        assert replacement.status_code == 201
        reset = client.get(f"{path}/inputs").json()["workflow"]
        assert reset["snapshot_id"] == merged["id"] and reset["review"] is None and reset["analysis_id"] is None
        assert client.get(path).json()["activity"]["stage"] == "review"
        switched = client.put(f"{path}/workflow/snapshot", headers=headers, json={"snapshot_id": source_ids[0]}).json()
        assert switched["analysis_id"] is None and switched["review"] is None
        assert switched["chinese_subtitle_id"] == subtitle_id
        cleared = client.delete(f"{path}/workflow/subtitles/chinese", headers=headers).json()
        assert cleared["chinese_subtitle_id"] is None
        assert subtitle_id in client.get(path).json()["subtitle_version_ids"]
        assert client.get(f"{path}/runs/{analysis}").status_code == 200
        other_run = skipped_run(client, path, headers, merged["id"], "other-classification")
        cross_run = client.get(f"{path}/runs/{other_run}/classifications",
                               params={"cursor": first_classification["next_cursor"]})
        assert cross_run.status_code == 400 and cross_run.json()["error"]["code"] == "invalid_cursor"

        if legacy_summary:
            with closing(sqlite3.connect(tmp_path / "workbench.sqlite3")) as connection, connection:
                connection.execute("UPDATE source_snapshots SET summary = json_remove(summary, '$.member_parts') WHERE id = ?",
                                   (merged["id"],))
        for source_id in source_ids:
            assert client.delete(f"{API}/tasks/{source_id}", headers=headers).status_code == 204
            assert client.get(f"{path}/snapshots/{source_id}/items").status_code == 404
            remaining_preview = client.get(f"{path}/send-preview", params={"run_id": analysis}).json()
            assert remaining_preview["source_parts"] == preview["source_parts"]

    with open_client(tmp_path) as client:
        connect_session(client)
        restarted_preview = client.get(f"{path}/send-preview", params={"run_id": analysis}).json()
        assert restarted_preview["source_parts"] == preview["source_parts"]
        assert restarted_preview["source"] == preview["source"]
        assert client.get(items_endpoint).json()["items"] == items


def test_live_checkpoint_restart_and_whitelist(tmp_path):
    blocked = Event()
    source = MockLiveSource(blocked=blocked)
    key = {"Idempotency-Key": "synthetic-download"}
    mode = {"kind": "download", "mode": "bilibili"}
    client = open_client(tmp_path, live_source=source)
    with client:
        headers = connect_session(client)
        project = create_project(client, headers, source_page=2)
        path = f"{API}/projects/{project}"
        created = client.post(f"{path}/tasks", headers=headers | key, json=mode)
        assert created.status_code == 202
        task = created.json()["id"]
        assert blocked.wait(5)
        snapshot = client.get(f"{path}/inputs").json()["snapshots"][0]
        assert snapshot["state"] == "draft"
        assert (snapshot["item_count"], snapshot["completed_segments"], snapshot["covered_until_ms"]) == (
            1, 1, 360_000,
        )
        assert client.post(f"{path}/tasks", headers=headers | key, json=mode).json()["id"] == task
        assert client.post(f"{path}/tasks", headers=headers | key, json={"kind": "download"}).status_code == 409

    resumed = MockLiveSource(after_restart=True)
    client = open_client(tmp_path, live_source=resumed)
    with client:
        headers = connect_session(client)
        paused = wait_task(client, task, "paused")
        assert client.post(f"{API}/tasks/{task}/resume", headers=headers,
                           json={"expected_version": paused["version"]}).status_code == 202
        succeeded = wait_task(client, task, "succeeded")
        assert succeeded["progress"]["done"] == succeeded["progress"]["total"] == 3
        snapshot = client.get(f"{path}/inputs").json()["snapshots"][0]
        assert (snapshot["id"], snapshot["state"], snapshot["covered_until_ms"]) == (task, "complete", 400_000)
        assert client.get(path).json()["snapshot_ids"] == [task]

    assert source.requested == [("123456", 0), ("123456", 1)]
    assert resumed.requested == [("123456", 1)]
    with sqlite3.connect(tmp_path / "workbench.sqlite3") as conn:
        rows = conn.execute(
            "SELECT p.raw, json_set(p.normalized, '$.source_key', i.source_key, '$.delivery_key', i.delivery_key) "
            "FROM source_items i JOIN source_item_payloads p ON p.id = i.payload_id "
            "WHERE i.source_key != ? ORDER BY i.time_ms",
            ("notice:repost",),
        ).fetchall()
        raw, normalized = map(json.loads, rows[0])
        assert set(raw) == {"platform_id", "text", "time_ms", "color", "font_size", "mode"}
        assert normalized["color_rgb"] == 0xAABBCC
        assert [json.loads(row[1])["diagnostic"] for row in rows] == [
            None, "unsupported_color", "outside_video",
        ]


@pytest.mark.parametrize("changed_on_resume", [False, True])
def test_resumed_bilibili_download_does_not_replace_newer_snapshot(tmp_path, changed_on_resume):
    class Source(MockLiveSource):
        changed = False

        async def fetch(self, part, segment, count):
            batch = await super().fetch(part, segment, count)
            if self.changed and segment == 1:
                batch.items[-1].text = "旧任务恢复后取到的新内容"
            return batch

    blocked = Event()
    mode = {"kind": "download", "mode": "bilibili"}
    client = open_client(tmp_path, live_source=MockLiveSource(blocked=blocked))
    with client:
        headers = connect_session(client)
        project = create_project(client, headers, source_page=2)
        path = f"{API}/projects/{project}"
        old = client.post(f"{path}/tasks", headers=headers | {"Idempotency-Key": "old"}, json=mode).json()["id"]
        assert blocked.wait(5)

    source = Source()
    client = open_client(tmp_path, live_source=source)
    with client:
        headers = connect_session(client)
        paused = wait_task(client, old, "paused")
        latest = client.post(f"{path}/tasks", headers=headers | {"Idempotency-Key": "new"}, json=mode).json()["id"]
        wait_task(client, latest, "succeeded")
        assert client.get(path).json()["snapshot_ids"] == [latest, old]
        attention = client.get(f"{path}/tasks", params={"kind": "download", "view": "attention"}).json()
        assert attention["items"] == [paused]
        assert paused["checkpoint"]["source"] == {"source_bvid": PROJECT["source_bvid"], "source_page": 2}
        assert paused["checkpoint"]["completed_batches"] == 1
        source.changed = changed_on_resume
        assert client.post(f"{API}/tasks/{old}/resume", headers=headers,
                           json={"expected_version": paused["version"]}).status_code == 202
        resumed = wait_task(client, old, "succeeded")
        resolved = old if changed_on_resume else latest
        expected = [latest, old] if changed_on_resume else [latest]
        assert resumed["progress"]["done"] == 3 and resumed["checkpoint"]["source_snapshot_id"] == resolved
        assert client.get(path).json()["snapshot_ids"] == expected
        assert client.get(f"{path}/inputs").json()["merge_snapshot_ids"] == [latest]

    with sqlite3.connect(tmp_path / "workbench.sqlite3") as conn:
        assert set(conn.execute("SELECT id FROM source_snapshots")) == {(item,) for item in expected}
        assert set(conn.execute("SELECT task_id, snapshot_id FROM source_pulls")) == {(latest, latest), (old, resolved)}


def test_existing_schema_migrates_without_losing_projects(tmp_path):
    database = Database(tmp_path / "workbench.sqlite3")
    with database.engine.begin() as connection:
        for table in (ProjectRow.__table__, TaskRow.__table__, TaskEventRow.__table__):
            table.create(connection)
        connection.execute(text("CREATE TABLE schema_version (id INTEGER PRIMARY KEY, version INTEGER)"))
        connection.execute(text("INSERT INTO schema_version VALUES (1, 1)"))
        connection.execute(ProjectRow.__table__.insert(), {
            **PROJECT, "id": "old-project", "owner_id": "old-owner",
        })
    database.initialize()
    database.initialize()
    with sqlite3.connect(tmp_path / "workbench.sqlite3.v1.bak") as backup:
        assert backup.execute("SELECT version FROM schema_version").fetchone() == (1,)
        assert backup.execute("SELECT name FROM projects").fetchone() == (PROJECT["name"],)
    with database() as repository:
        assert repository.project("old-owner", "old-project").name == PROJECT["name"]
        assert repository.snapshots("old-project") == []
        assert repository.subtitles("old-project") == []
    database.close()


def test_upgrade_prunes_backups_only_after_a_successful_migration(tmp_path, monkeypatch):
    database = Database(tmp_path / "workbench.sqlite3")

    def backup_path(version):
        return tmp_path / f"workbench.sqlite3.v{version}.bak"

    preserved_files = [
        tmp_path / "other.sqlite3.v2.bak",
        backup_path("old"),
        backup_path("02"),
        backup_path(SCHEMA_VERSION),
    ]
    pruned_files = [
        backup_path(2),
        backup_path(9),
        tmp_path / "workbench.sqlite3.v9.bak-wal",
        tmp_path / "workbench.sqlite3.v9.bak-shm",
    ]
    retained_backups = [backup_path(10), backup_path(30)]
    previous_files = preserved_files + pruned_files + retained_backups
    for path in previous_files:
        path.touch()

    try:
        database.initialize()
        assert all(path.is_file() for path in previous_files)
        with database.engine.begin() as connection:
            connection.exec_driver_sql("UPDATE schema_version SET version = 8")
            connection.execute(ProjectRow.__table__.insert(), {
                **PROJECT, "id": "old-project", "owner_id": "old-owner",
            })

        upgrade_schema = database._upgrade_schema

        def fail_before_commit(connection, version):
            upgrade_schema(connection, version)
            raise RuntimeError("migration failed")

        with monkeypatch.context() as patch:
            patch.setattr(database, "_upgrade_schema", fail_before_commit)
            with pytest.raises(RuntimeError, match="migration failed"):
                database.initialize()

        assert all(path.is_file() for path in previous_files)
        source_backup = backup_path(8)
        assert source_backup.is_file()
        with database.engine.connect() as connection:
            assert connection.exec_driver_sql("SELECT version FROM schema_version").scalar_one() == 8

        database.initialize()
        database.initialize()

        assert all(path.is_file() for path in preserved_files + retained_backups)
        assert not any(path.exists() for path in pruned_files)
        with closing(sqlite3.connect(f"{source_backup.as_uri()}?mode=ro", uri=True)) as backup:
            assert backup.execute("SELECT version FROM schema_version").fetchone() == (8,)
            assert backup.execute("SELECT id, name FROM projects").fetchone() == ("old-project", PROJECT["name"])
        with database.engine.connect() as connection:
            assert connection.exec_driver_sql("SELECT version FROM schema_version").scalar_one() == SCHEMA_VERSION
    finally:
        database.close()


def test_bilibili_sdk_parts_use_playback_duration():
    calls = []
    sdk_video = SimpleNamespace()

    async def get_info():
        return {"title": "合成视频", "pages": [
            {"page": 2, "cid": 9007199254740993, "duration": 120, "part": "合成分 P",
             "owner": "synthetic-never-stored"},
        ]}

    async def get_download_url(**arguments):
        calls.append(arguments)
        return {"timelength": 120_375}

    sdk_video.get_info = get_info
    sdk_video.get_download_url = get_download_url

    class TestSource(BilibiliSource):
        @asynccontextmanager
        async def _video(self, bvid):
            assert bvid == PROJECT["source_bvid"]
            yield sdk_video

    async def run():
        source = TestSource()
        part, = await source.parts(PROJECT["source_bvid"])
        assert part.cid == "9007199254740993"
        assert part.duration_ms == 120_375

    asyncio.run(run())
    assert calls == [{"cid": 9007199254740993}]


@pytest.mark.parametrize("ending", ["complete", "exhausted", "closed", "access_denied"])
def test_bilibili_bv_segment_429_retries_before_advancing_coverage(tmp_path, monkeypatch, ending):
    import httpx

    video_module = pytest.importorskip("bilibili_api.video")
    network = pytest.importorskip("bilibili_api.utils.network")

    async def mixin(_credential):
        return "synthetic-wbi-mixin"

    async def buvid():
        return "synthetic-buvid3", "synthetic-buvid4"

    monkeypatch.setattr(network, "get_wbi_mixin_key", mixin)
    monkeypatch.setattr(network, "get_buvid", buvid)
    aid = 2**51 - 1
    bvid = video_module.Video(aid=aid).get_bvid()
    part_cid = 9007199254740993
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr("danmaku.main.Tasks", partial(Tasks, clock=lambda: now))

    async def get_info(video):
        assert video.get_bvid() == bvid
        return {"title": "合成视频", "pages": [{"page": 1, "cid": part_cid, "part": "合成分 P"}]}

    async def get_download_url(video, *, cid: int):
        assert video.get_bvid() == bvid and cid == part_cid
        return {"timelength": 750_000}

    monkeypatch.setattr(video_module.Video, "get_info", get_info)
    monkeypatch.setattr(video_module.Video, "get_download_url", get_download_url)
    calls = []

    async def request(request):
        assert request.method == "GET"
        assert request.url.host == "api.bilibili.com"
        assert request.url.path == "/x/v2/dm/wbi/web/seg.so"
        params = dict(request.url.params)
        index = params.pop("segment_index")
        assert len(params.pop("w_rid")) == 32
        assert int(params.pop("wts")) > 0
        assert params.pop("web_location") == "1550101"
        assert params == {"type": "1", "oid": str(part_cid), "pid": str(aid)}
        calls.append(index)
        if index == "1":
            # One entry with ID 42, 1250 ms, 25 px, RGB 0x12, text "Synthetic".
            return httpx.Response(
                200, content=b"\x0a\x16\x08\x2a\x10\xe2\x09\x18\x01\x20\x19\x28\x12\x3a\x09Synthetic",
            )
        if index == "2":
            if calls.count("2") == 1 or ending == "exhausted":
                return httpx.Response(429, content=b"")
            if ending == "closed":
                return httpx.Response(200, content=b"\x10\x01")
            if ending == "access_denied":
                return httpx.Response(403, content=b"")
            assert not {"if-modified-since", "if-none-match"}.intersection(request.headers.keys())
            return httpx.Response(304, content=b"")
        assert index == "3"
        return httpx.Response(200, content=b"")

    with open_client(tmp_path, credential_store=MemoryCredentialStore(),
                     bilibili_download_transport=httpx.MockTransport(request)) as client:
        headers = connect_session(client)
        project = create_project(client, headers)
        path = f"{API}/projects/{project}"
        submitted = client.post(f"{path}/tasks", headers=headers | {"Idempotency-Key": "rate-limited"}, json={
            "kind": "download", "mode": "bilibili", "source_bvid": bvid, "source_page": 1,
        })
        assert submitted.status_code == 202
        task_id = submitted.json()["id"]
        backoff = wait_task(client, task_id, "backoff")
        assert backoff["error"]["code"] == "bilibili_rate_limited"
        assert backoff["error"]["retryable"]
        expected_source = {"source_bvid": bvid, "source_page": 1}
        checkpoint = {"completed_batches": 1, "source": expected_source}
        assert backoff["checkpoint"] == checkpoint
        assert calls == ["1", "2"]
        draft, = client.get(f"{path}/inputs").json()["snapshots"]
        assert (draft["state"], draft["completed_segments"], draft["covered_until_ms"], draft["item_count"]) == (
            "draft", 1, 360_000, 1,
        )

        now = datetime.fromisoformat(backoff["next_attempt_at"])
        if ending == "exhausted":
            for _ in range(2):
                backoff = wait_task(client, task_id, "backoff", after_version=backoff["version"])
                now = datetime.fromisoformat(backoff["next_attempt_at"])
        if ending != "complete":
            failed = wait_task(client, task_id, "failed")
            assert failed["error"]["code"] == {
                "exhausted": "bilibili_rate_limited", "closed": "bilibili_danmaku_closed",
                "access_denied": "bilibili_access_denied",
            }[ending]
            assert failed["error"]["retryable"] is False
            assert failed["checkpoint"] == checkpoint
            assert client.get(f"{path}/inputs").json()["snapshots"] == [draft]
            assert calls == (["1", "2", "2", "2", "2"] if ending == "exhausted" else ["1", "2", "2"])
            return
        complete = wait_task(client, task_id, "succeeded")
        assert complete["checkpoint"] == {
            "completed_batches": 3, "source_snapshot_id": task_id, "source": expected_source,
        }
        assert calls == ["1", "2", "2", "3"]
        snapshot, = client.get(f"{path}/inputs").json()["snapshots"]
        assert (snapshot["state"], snapshot["completed_segments"], snapshot["covered_until_ms"], snapshot["item_count"]) == (
            "complete", 3, 750_000, 1,
        )
        assert client.get(f"{path}/snapshots/{task_id}/items").json()["items"] == [
            {"source_name": snapshot["name"], "id": "id:42", "time_ms": 1250, "text": "Synthetic", "font_size": 25, "color_rgb": 0x12, "mode": 1},
        ]


def test_cid_download_uses_sdk_client_and_persists_snapshot(tmp_path):
    import httpx

    pytest.importorskip("bilibili_api.utils.network")
    cid = "9007199254740993"
    calls = []

    async def request(request):
        url = request.url.path
        params = {key: int(value) if key in {"type", "segment_index"} else value
                  for key, value in request.url.params.items()}
        calls.append((url.rsplit("/", 1)[-1], params))
        code = 200
        if url.endswith("/view"):
            raw = b"\x22\x02\x10\x04"
        elif params["segment_index"] == 1:
            # One entry with ID 42, 1250 ms, 25 px, RGB 0x12, text "Synthetic".
            raw = b"\x0a\x16\x08\x2a\x10\xe2\x09\x18\x01\x20\x19\x28\x12\x3a\x09Synthetic"
        elif params["segment_index"] == 2:
            code, raw = 304, b""
            assert not {"if-modified-since", "if-none-match"}.intersection(
                name.lower() for name in request.headers
            )
        elif params["segment_index"] == 3:
            raw = b"\x0a\x10\x08\x2b\x10\xa0\xf9\x2b\x18\x01\x20\x19\x28\x12\x3a\x02Hi"
        else:
            raw = b""
        return httpx.Response(code, content=raw)

    with open_client(tmp_path, credential_store=MemoryCredentialStore(),
                     bilibili_download_transport=httpx.MockTransport(request)) as client:
        headers = connect_session(client)
        target = {"target_bvid": PROJECT["target_bvid"], "target_page": 1}
        response = client.post(f"{API}/projects?source=mock", headers=headers, json=target)
        assert response.status_code == 201
        path = f"{API}/projects/{response.json()['id']}"
        task_headers = headers | {"Idempotency-Key": "same-cid"}
        command = {"kind": "download", "mode": "bilibili", "source_cid": cid}
        for invalid in ({"source_cid": "0"}, {"source_bvid": PROJECT["source_bvid"], "source_page": 1}):
            assert client.post(f"{path}/tasks", headers=task_headers, json=command | invalid).status_code == 422
        submitted = client.post(f"{path}/tasks", headers=task_headers, json=command)
        assert submitted.status_code == 202
        task_id = submitted.json()["id"]
        wait_task(client, task_id, "succeeded")
        assert client.post(f"{path}/tasks", headers=task_headers, json=command).json()["id"] == task_id
        snapshot, = client.get(f"{path}/inputs").json()["snapshots"]
        assert snapshot["part"] == {"cid": cid, "duration_ms": None}
        assert snapshot["name"] == f"01 CID {cid}"
        assert (snapshot["completed_segments"], snapshot["covered_until_ms"], snapshot["item_count"]) == (4, 1_440_000, 2)
        assert client.get(f"{path}/snapshots/{task_id}/items").json()["items"] == [
            {"source_name": snapshot["name"], "id": "id:42", "time_ms": 1250, "text": "Synthetic", "font_size": 25, "color_rgb": 0x12, "mode": 1},
            {"source_name": snapshot["name"], "id": "id:43", "time_ms": 720032, "text": "Hi", "font_size": 25, "color_rgb": 0x12, "mode": 1},
        ]

    assert calls == [
        ("view", {"type": 1, "oid": cid}),
        ("seg.so", {"type": 1, "oid": cid, "segment_index": 1}),
        ("seg.so", {"type": 1, "oid": cid, "segment_index": 2}),
        ("seg.so", {"type": 1, "oid": cid, "segment_index": 3}),
        ("seg.so", {"type": 1, "oid": cid, "segment_index": 4}),
    ]


@pytest.mark.parametrize(("code", "error", "retryable"), [
    (429, "bilibili_rate_limited", True),
    (412, "bilibili_access_denied", False),
    (-101, "bilibili_access_denied", False),
    (-404, "bilibili_video_unavailable", False),
    (None, "bilibili_unavailable", True),
])
def test_bilibili_error_classes(code, error, retryable):
    result = platform_error(code)
    assert (result.info.code, result.info.retryable) == (error, retryable)

def test_default_mock_download_builds_complete_snapshot(tmp_path):
    client = open_client(tmp_path)
    with client:
        headers = connect_session(client)
        project = create_project(client, headers)
        path = f"{API}/projects/{project}"
        response = client.post(f"{path}/tasks", headers=headers | {"Idempotency-Key": "synthetic-key"},
                               json={"kind": "download"})
        assert response.status_code == 202
        task = response.json()
        events = client.get(f"{API}/tasks/{task['id']}/events")
        assert events.status_code == 200 and '"state":"succeeded"' in events.text
        snapshot, = client.get(f"{path}/inputs").json()["snapshots"]
        assert snapshot["range_kind"] == "synthetic" and snapshot["state"] == "complete"
        assert (snapshot["segment_count"], snapshot["item_count"], snapshot["covered_until_ms"]) == (
            10, 50, 3_600_000,
        )
        endpoint = f"{path}/snapshots/{snapshot['id']}/items"
        first = client.get(endpoint, params={"limit": 20}).json()
        last = client.get(endpoint, params={"limit": 20, "page": 3}).json()
        assert len(first["items"]) == 20 and first["total_count"] == last["total_count"] == 50
        assert len(last["items"]) == 10 and last["next_cursor"] is None
        assert client.get(endpoint, params={"limit": 20, "page": 30}).json() == last
        assert client.get(endpoint, params={"page": 0}).status_code == 422


def test_empty_snapshot_numbered_page(tmp_path):
    async def execute(record):
        part = VideoPart(bvid=record.source_bvid, page=1, cid="42", title="合成分 P", duration_ms=12_000)
        return SourceBatch(part=part, segment_count=1, segment=0, items=[])

    with open_client(tmp_path, execute_batch=execute) as client:
        headers = connect_session(client)
        project = create_project(client, headers)
        snapshot = completed_snapshot(client, project, headers, "empty")
        response = client.get(f"{API}/projects/{project}/snapshots/{snapshot}/items", params={"page": 5})
        assert response.status_code == 200
        assert response.json() == {"items": [], "next_cursor": None, "total_count": 0}


def test_derived_merge_preserves_original_source_filters(tmp_path):
    from test_imports import material
    with open_client(tmp_path) as c:
        h = connect_session(c)
        project = c.post(API + "/projects?source=mock", json=PROJECT, headers=h).json()["id"]
        path = f"{API}/projects/{project}"
        ids = []
        for i in range(3):
            sid = material(c, path, h, f"00:02 row{i}".encode(), key=f"original{i}",
                           filename=f"row{i}.json")["task"]["id"]
            wait_task(c, sid, "succeeded")
            ids.append(sid)
        for index in range(2):
            merged = c.post(path + "/snapshots/merge", headers=h,
                            json=dict(selection="selected", snapshot_ids=ids[:2])).json()
            run = skipped_run(c, path, h, merged["id"], f"skip{index}")
            page = c.get(path + "/review", params={"run_id": run}).json()
            sources = page["sources"]
            assert len(sources) == 2 + index
            filtered = c.get(path + "/review", params={"run_id": run, "sources": sources[:2]}).json()
            assert {i["source_name"] for i in filtered["items"]} == set(sources[:2])
            if index == 0:
                derived = c.post(path + "/snapshots/from-review", headers=h | {"Idempotency-Key": "derive"},
                                 json=dict(run_id=run)).json()["id"]
                wait_task(c, derived, "succeeded")
                ids = [derived, ids[2]]
