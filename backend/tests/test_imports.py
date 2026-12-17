import json
import re
from contextlib import closing
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from danmaku.adapters.import_parser import parse_import
from danmaku.domain.imports import ImportOptions
from danmaku.domain.workbench import WorkbenchError
from danmaku.persistence.database import Database, SCHEMA_VERSION
from danmaku.application.tasks.service import Tasks
from test_inputs import BINARY, skipped_run
from test_workbench import API, PROJECT, connect_session, open_client, wait_task


def timed_items(raw):
    items = []
    for line in raw.decode("utf-8").splitlines():
        if not line.strip():
            continue
        stamp, text = re.split(r"\s", line.strip(), maxsplit=1)
        match = re.fullmatch(r"(?:(\d+):)?(\d+):(\d{2})(?:\.(\d{1,3}))?", stamp)
        assert match, stamp
        hours, minutes, seconds, fraction = match.groups()
        time_ms = (((int(hours or 0) * 60 + int(minutes)) * 60 + int(seconds)) * 1000
                   + int((fraction or "").ljust(3, "0")))
        items.append({"time_ms": time_ms, "text": text, "color": "#FFFFFF", "font_size": 25, "mode": 1})
    return items


def material(client, path, headers, raw, fmt=None, key=None, filename=None, **extra):
    if fmt in (None, "txt"):
        raw = json.dumps({"items": timed_items(raw)}, ensure_ascii=False).encode()
        fmt = "json"
    params = {"filename": filename or "test." + fmt}
    args = dict(headers=headers | BINARY, params=params, content=raw)
    preview = client.post(path + "/imports/preview", **args)
    assert preview.status_code == 200, preview.text
    if key is None:
        return preview.json()
    args["headers"].update({"Idempotency-Key": key, "Preview-Token": preview.json()["token"], **extra})
    response = client.post(path + "/imports", **args)
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize("fmt,raw,field", [
    (None, b"\xff", "encoding"),
    ("csv", b"time_ms,text,color,font_size,mode\n999999999999,x,#FFFFFF,25,1", "time_ms"),
    ("csv", b"time_ms,text,color,font_size,mode\n1, ,#FFFFFF,25,1", "text"),
    ("tsv", b"time_ms\ttext\tdelivery_key", "header"),
    ("json", b'{"format_version":2}', "format_version"),
    ("json", b'{"items":[{"time_ms":0,"text":"x","color":"#FFFFFF","font_size":25,"mode":1,"checkbox_type":4}]}', "items"),
])
def test_bad_input(fmt, raw, field):
    options = ImportOptions(filename=f"test.{fmt}") if fmt else ImportOptions()
    assert parse_import(raw, options).errors[0].field == field


def test_table_and_limits():
    parsed = parse_import(b'time_ms,text,color,font_size,mode\n\n3723400,"a,b\nc",#FF0000,36,5',
                          ImportOptions(filename="test.csv"))
    assert parsed.blank_count == 1
    row, = parsed.items
    assert (row.time_ms, row.text, row.color, row.font_size, row.mode) == (3723400, "a,b\nc", 0xff0000, 36, 5)
    for raw in (b"a" * (10 * 1024 * 1024 + 1), b'{"items":[' + b'1,' * 50001 + b'1]}'):
        with pytest.raises(WorkbenchError):
            parse_import(raw, ImportOptions(filename="test.json"))


@pytest.mark.parametrize("fmt,delimiter", [("csv", ","), ("tsv", "\t")])
@pytest.mark.parametrize("field", ["color", "font_size", "mode"])
def test_required_table_cells_cannot_be_empty(fmt, delimiter, field):
    row = {"time_ms": "3500", "text": "正文", "color": "#FFFFFF", "font_size": "25", "mode": "1"}
    row[field] = ""
    data = delimiter.join(["time_ms", "text", "color", "font_size", "mode"]) + "\n" + delimiter.join(row.values())
    parsed = parse_import(data.encode(), ImportOptions(filename=f"test.{fmt}"))
    assert not parsed.items
    assert [(issue.line, issue.field) for issue in parsed.errors] == [(2, field)]


def test_json_object_shape_and_legacy_version():
    row = {"time_ms": 1000, "text": "正文", "color": "#FFFFFF", "font_size": 25, "mode": 1}
    for document in ({"items": [row]}, {"format_version": 1, "items": [row]}):
        parsed = parse_import(json.dumps(document, ensure_ascii=False).encode(), ImportOptions(filename="test.json"))
        assert not parsed.errors and len(parsed.items) == 1
    top_level = parse_import(json.dumps([row], ensure_ascii=False).encode(), ImportOptions(filename="test.json"))
    assert top_level.errors[0].field == "items" and "顶层数组" in top_level.errors[0].message


def test_encoding_and_format_detection_order():
    examples = [
        ("utf-8", "中文", "utf-8"),
        ("utf-16", "中文", "utf-16"),
        ("gb18030", "中文", "gb18030"),
        ("shift_jis", "ｱ", "shift_jis"),
    ]
    for codec, text, expected in examples:
        row = {"time_ms": 1000, "text": text, "color": "#FFFFFF", "font_size": 25, "mode": 1}
        raw = json.dumps({"items": [row]}, ensure_ascii=False).encode(codec)
        parsed = parse_import(raw, ImportOptions())
        assert not parsed.errors
        assert parsed.encoding == expected and parsed.items[0].text == text
    csv_row = b"time_ms,text,color,font_size,mode\n1000,text,#FFFFFF,25,1"
    detected = parse_import(csv_row, ImportOptions(filename="misnamed.json"))
    assert not detected.errors and detected.format == "csv" and detected.encoding == "utf-8"


def test_special_values_round_trip_through_import():
    row = {"time_ms": 1000, "text": "高级弹幕", "color": "special", "font_size": 42, "mode": 7}
    parsed = parse_import(json.dumps({"items": [row]}, ensure_ascii=False).encode(), ImportOptions(filename="test.json"))
    assert not parsed.errors
    item, = parsed.items
    assert (item.color, item.font_size, item.mode) == ("special", 42, 7)


@pytest.mark.parametrize("version", [34, 37, 38])
def test_import_migration_and_restorable_backup(tmp_path, version, monkeypatch):
    path = tmp_path / "workbench.sqlite3"
    database = Database(path)
    try:
        database.initialize()
        with database.engine.begin() as conn:
            conn.exec_driver_sql("DROP TABLE review_bulk_receipts")
            if version < 38:
                conn.exec_driver_sql("DROP TABLE import_requests")
                conn.exec_driver_sql("DROP TABLE import_chunks")
            conn.exec_driver_sql("UPDATE schema_version SET version=?", (version,))
        upgrade = database._upgrade_schema

        def fail(connection, previous):
            upgrade(connection, previous)
            raise RuntimeError("interrupted")

        with monkeypatch.context() as patch:
            patch.setattr(database, "_upgrade_schema", fail)
            with pytest.raises(RuntimeError, match="interrupted"):
                database.initialize()
        with database.engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT version FROM schema_version").scalar_one() == version
        restored = tmp_path / "copy.sqlite3"
        with closing(sqlite3.connect(f"{path}.v{version}.bak")) as backup, closing(sqlite3.connect(restored)) as copy:
            backup.backup(copy)
            assert copy.execute("SELECT version FROM schema_version").fetchone() == (version,)
        database.initialize()
        with database.engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT version FROM schema_version").scalar_one() == SCHEMA_VERSION
            assert not conn.exec_driver_sql("PRAGMA foreign_key_check").all()
            for name in ("import_requests", "import_chunks", "review_bulk_receipts"):
                assert not conn.exec_driver_sql("SELECT * FROM " + name).all()
    finally:
        database.close()


def test_import_checkpoint_and_restart(tmp_path, monkeypatch):
    claim = Tasks.claim
    with monkeypatch.context() as patch:
        patch.setattr(Tasks, "claim", lambda *args: None)
        with open_client(tmp_path) as client:
            headers = connect_session(client)
            project = client.post(API + "/projects?source=mock", json=PROJECT, headers=headers).json()["id"]
            path = f"{API}/projects/{project}"
            raw = b"00:02 same\n" * 501
            sid = material(client, path, headers, raw, key="start")["task"]["id"]
            tasks = client.app.state.tasks
            record = claim(tasks, "import")
            updated = tasks.settle(record, None)
            assert updated.progress.done == 500
            assert client.put(path + "/workflow/snapshot", headers=headers, json={"snapshot_id": sid}).status_code == 409
    with open_client(tmp_path) as client:
        headers = connect_session(client)
        task = wait_task(client, sid, "paused")
        assert task["progress"]["done"] == 500
        assert client.post(f"{API}/tasks/{sid}/resume", headers=headers,
                           json={"expected_version": task["version"]}).is_success
        assert wait_task(client, sid, "succeeded")["progress"]["done"] == 501
        url = path + "/snapshots/" + sid + "/items"
        first = client.get(url, params={"limit": 500}).json()
        rest = client.get(url, params={"cursor": first["next_cursor"]}).json()
        assert len({i["id"] for i in first["items"] + rest["items"]}) == 501
        assert client.delete(path, headers=headers).status_code == 204


def test_import_analysis_reorder_and_selection(tmp_path):
    from test_analysis import RecordingModel, app_with_inputs, classify, results, upload_subtitle

    model = RecordingModel()
    with app_with_inputs(tmp_path, [], model=model) as client:
        headers = connect_session(client)
        project = client.post(API + "/projects?source=mock", json=PROJECT, headers=headers).json()["id"]
        path = f"{API}/projects/{project}"
        raw = b"00:02 alpha\n00:03 bravo"
        sid = material(client, path, headers, raw, key="original")["task"]["id"]
        wait_task(client, sid, "succeeded")
        sub = upload_subtitle(client, project, headers, [(0, 3, "测试")], "chinese.srt")
        task = classify(client, project, {"kind": "classify", "snapshot_id": sid, "subtitle_version_id": sub,
                                          "llm_config_version": 0}, headers)
        run = wait_task(client, task.json()["id"], "succeeded")["id"]
        assert model.calls and len(results(client, project, run)) == 2
        assert client.put(path + "/workflow/review", headers=headers, json={"run_id": run}).is_success
        assert client.delete(f"{API}/tasks/{sid}", headers=headers).status_code == 409
        changed = b"00:03 bravo\n00:02 alpha"
        preview = material(client, path, headers, changed)
        assert not preview["duplicate"] and preview["possible"]
        args = headers | BINARY | {"Preview-Token": preview["token"], "Idempotency-Key": "reorder"}
        changed_json = json.dumps({"items": timed_items(changed)}, ensure_ascii=False).encode()
        assert client.post(path + "/imports?filename=changed.json", content=changed_json, headers=args).status_code == 409
        assert client.post(path + "/imports?filename=changed.json", content=changed_json,
                           headers=args | {"Accept-Possible": "true"}).status_code == 409
        assert client.post(path + "/imports/preview?filename=test.json", content=raw, headers=BINARY).status_code == 403
        new = material(client, path, headers, changed, key="reorder", **{"Accept-Possible": "true"})["task"]["id"]
        wait_task(client, new, "succeeded")
        workflow = client.get(path + "/inputs").json()["workflow"]
        assert workflow["snapshot_id"] == new and not workflow["analysis_id"] and not workflow["review"]
        assert len(results(client, project, run)) == 2


def test_cross_format_reuse_and_merge(tmp_path):
    raw = "00:10 哈哈哈\n00:10 哈哈哈".encode()
    with open_client(tmp_path) as client:
        headers = connect_session(client)
        project = client.post(API + "/projects?source=mock", json=PROJECT, headers=headers).json()["id"]
        path = f"{API}/projects/{project}"
        preview = material(client, path, headers, raw)
        assert not client.get(path + "/inputs").json()["snapshots"]
        with ThreadPoolExecutor(2) as pool:
            jobs = list(pool.map(lambda key: material(client, path, headers, raw, key=key), ["a", "b"]))
        sid = jobs[0]["task"]["id"]
        assert (jobs[1]["task"] or jobs[1]["snapshot"])["id"] == sid
        wait_task(client, sid, "succeeded")
        row = {"time_ms": 10000, "text": "哈哈哈", "color": "#FFFFFF", "font_size": 25, "mode": 1}
        for fmt, data in [("csv", "time_ms,text,color,font_size,mode\n10000,哈哈哈,#FFFFFF,25,1\n10000,哈哈哈,#FFFFFF,25,1"),
                          ("tsv", "time_ms\ttext\tcolor\tfont_size\tmode\n10000\t哈哈哈\t#FFFFFF\t25\t1\n10000\t哈哈哈\t#FFFFFF\t25\t1"),
                          ("json", json.dumps({"format_version": 1, "items": [row]*2}, ensure_ascii=False))]:
            assert material(client, path, headers, data.encode(), fmt, fmt)["snapshot"]["id"] == sid
        assert material(client, path, headers, raw, key="a")["task"]["id"] == sid
        conflict = client.post(path + "/imports?filename=test.json", content=b'{"items":[]}',
                               headers=headers | BINARY | {"Preview-Token": preview["token"], "Idempotency-Key": "a"})
        assert conflict.status_code == 409
        assert material(client, path, headers, raw+b"x")["possible"]
        other = material(client, path, headers, raw, key="new", Independent="true")["task"]["id"]
        wait_task(client, other, "succeeded")
        assert client.get(path + "/inputs").json()["workflow"]["snapshot_id"] == other
        merged = client.post(path + "/snapshots/merge", headers=headers,
                             json={"selection": "selected", "snapshot_ids": [sid, other]}).json()
        assert merged["item_count"] == 4 and merged["mode"] == "local"
        assert client.delete(f"{API}/tasks/{sid}", headers=headers).status_code == 204
        run = skipped_run(client, path, headers, merged["id"], "skip")
        assert run
    with open_client(tmp_path) as client:
        connect_session(client)
        items = client.get(path + "/snapshots/" + merged["id"] + "/items").json()["items"]
        assert len({i["id"] for i in items}) == 4
        assert len({i["source_name"] for i in items}) == 2


def test_manual_snapshot_is_atomic_idempotent_and_exported_by_selection(tmp_path):
    with open_client(tmp_path) as client:
        headers = connect_session(client)
        project = client.post(API + "/projects?source=mock", json=PROJECT, headers=headers).json()["id"]
        path = f"{API}/projects/{project}"
        first_body = {"items": [
            {"time_ms": 2000, "text": "手动二", "color": "#FFFFFF", "font_size": 25, "mode": 1},
            {"time_ms": 1000, "text": "手动一", "color": "#FF0000", "font_size": 18, "mode": 5},
        ]}
        request_headers = headers | {"Idempotency-Key": "manual-one"}
        created = client.post(path + "/snapshots/manual", headers=request_headers, json=first_body)
        assert created.status_code == 201, created.text
        snapshot = created.json()
        assert snapshot["part"]["kind"] == "manual" and snapshot["mode"] == "local"
        assert snapshot["item_count"] == 2 and snapshot["state"] == "complete"
        assert client.get(path + "/inputs").json()["workflow"]["snapshot_id"] == snapshot["id"]
        assert client.post(path + "/snapshots/manual", headers=request_headers, json=first_body).json()["id"] == snapshot["id"]
        assert client.post(path + "/snapshots/manual", headers=request_headers,
                           json={"items": [first_body["items"][0]]}).status_code == 409
        assert client.post(path + "/snapshots/manual", headers=headers | {"Idempotency-Key": "too-long"},
                           json={"items": [first_body["items"][0] | {"text": "字" * 101}]}).status_code == 422
        assert client.post(path + "/snapshots/manual", headers=headers | {"Idempotency-Key": "newline"},
                           json={"items": [first_body["items"][0] | {"text": "第一行\n第二行"}]}).status_code == 422
        assert client.get(path + "/inputs").json()["snapshots"][0]["item_count"] == 2

        second = client.post(path + "/snapshots/manual", headers=headers | {"Idempotency-Key": "manual-two"},
                             json={"items": [
                                 first_body["items"][0] | {"time_ms": 500, "text": "后加"},
                                 first_body["items"][0],
                             ]})
        assert second.status_code == 201, second.text
        ids = [snapshot["id"], second.json()["id"]]
        exported = client.post(path + "/snapshots/export", headers=headers,
                               json={"snapshot_ids": ids, "format": "json"})
        assert exported.is_success and 'filename="snapshot-danmaku.json"' in exported.headers["content-disposition"]
        document = exported.json()
        assert set(document) == {"items"}
        assert [(row["time_ms"], row["text"]) for row in document["items"]] == [
            (500, "后加"), (1000, "手动一"), (2000, "手动二"), (2000, "手动二"),
        ]
        for fmt in ("csv", "tsv"):
            raw = client.post(path + "/snapshots/export", headers=headers,
                              json={"snapshot_ids": ids, "format": fmt}).content
            parsed = parse_import(raw, ImportOptions(filename="snapshot." + fmt))
            assert not parsed.errors and len(parsed.items) == 4
        run = skipped_run(client, path, headers, snapshot["id"], "manual-run")
        review = client.get(path + "/review", params={"run_id": run}).json()
        assert review["items"][0]["text"] == "手动一" and review["items"][0]["item_id"].startswith("manual:")
        merged = client.post(path + "/snapshots/merge", headers=headers,
                             json={"selection": "selected", "snapshot_ids": ids}).json()
        assert merged["item_count"] == 4 and merged["part"]["kind"] == "manual"


def test_snapshot_export_preserves_special_values_for_reimport(tmp_path):
    row = {"time_ms": 1000, "text": "=引用,\"换行\n高级", "color": "special", "font_size": 42, "mode": 7}
    raw = json.dumps({"items": [row]}, ensure_ascii=False).encode()
    with open_client(tmp_path) as client:
        headers = connect_session(client)
        project = client.post(API + "/projects?source=mock", json=PROJECT, headers=headers).json()["id"]
        path = f"{API}/projects/{project}"
        sid = material(client, path, headers, raw, "json", "special")["task"]["id"]
        wait_task(client, sid, "succeeded")
        exported = client.post(path + "/snapshots/export", headers=headers,
                               json={"snapshot_ids": [sid], "format": "json"}).content
        parsed = parse_import(exported, ImportOptions(filename="snapshot.json"))
        assert not parsed.errors
        item, = parsed.items
        assert (item.text, item.color, item.font_size, item.mode) == (row["text"], "special", 42, 7)
        for fmt in ("csv", "tsv"):
            exported = client.post(path + "/snapshots/export", headers=headers,
                                   json={"snapshot_ids": [sid], "format": fmt}).content
            parsed = parse_import(exported, ImportOptions(filename="snapshot." + fmt))
            assert not parsed.errors
            assert (parsed.items[0].text, parsed.items[0].color, parsed.items[0].font_size, parsed.items[0].mode) == (
                row["text"], "special", 42, 7,
            )
