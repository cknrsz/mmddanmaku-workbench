import csv
from io import StringIO

import pytest

from danmaku.adapters.import_parser import parse_import
from danmaku.application.tasks.service import Tasks
from danmaku.domain.imports import ImportOptions
from danmaku.persistence.review_repository import ReviewRepository
from test_imports import material
from test_inputs import skipped_run
from test_workbench import API, PROJECT, connect_session, open_client, wait_task


def prepare(client, raw):
    headers = connect_session(client)
    project = client.post(API + "/projects?source=mock", json=PROJECT, headers=headers).json()["id"]
    path = f"{API}/projects/{project}"
    sid = material(client, path, headers, raw, key="original")["task"]["id"]
    wait_task(client, sid, "succeeded")
    run = skipped_run(client, path, headers, sid, "skip")
    page = client.get(path + "/review", params={"run_id": run}).json()
    return headers, path, dict(run_id=run), page["items"]


def export(client, headers, path, body):
    preview = client.post(path + "/exports/preview", headers=headers, json=body)
    assert preview.is_success, preview.text
    result = client.post(path + "/exports", headers=headers | {"Preview-Token": preview.json()["token"]}, json=body)
    assert result.is_success, result.text
    return result


def test_round_trip_and_derive(tmp_path):
    with open_client(tmp_path) as c:
        h, path, cmd, rows = prepare(c, b"00:02 one\n00:03 two\n00:04 three")
        for endpoint, change in [
            ("", dict(item_ids=[rows[0]["item_id"]], selected=False)),
            ("/text", dict(item_id=rows[1]["item_id"], text='=中文,"表格"\t😀')),
            ("/offset", dict(item_id=rows[1]["item_id"], offset_ms=500, apply_to_following=False)),
        ]:
            r = c.patch(path + "/review" + endpoint, headers=h, json=cmd | change)
            assert r.status_code == 200
        before = c.get(path + "/tasks").json()
        data = export(c, h, path, cmd)
        document = data.json()
        assert set(document) == {"items"}
        assert list(document["items"][0]) == ["time_ms", "text", "color", "font_size", "mode"]
        items = parse_import(data.content, ImportOptions(filename="test.json")).items
        assert [(i.time_ms, i.text, i.color, i.font_size, i.mode) for i in items] == [
            (3500, '=中文,"表格"\t😀', 0xFFFFFF, 25, 1), (4000, "three", 0xFFFFFF, 25, 1)]
        assert "delivery_key" not in data.text
        for fmt, delimiter in [("csv", ","), ("tsv", "\t")]:
            raw = export(c, h, path, cmd | {"format": fmt}).content
            reader = csv.DictReader(StringIO(raw.decode("utf-8-sig")), delimiter=delimiter)
            assert reader.fieldnames == ["time_ms", "text", "color", "font_size", "mode"]
            assert next(reader)["text"] == items[0].text
        original = export(c, h, path, cmd | dict(original_time=True, original_text=True, selected_only=False, format="txt"))
        assert original.text.splitlines() == ["00:00:02.000 one", "00:00:03.000 two", "00:00:04.000 three"]
        report = export(c, h, path, cmd | {"format": "report"}).json()["review_report"]
        assert report[0]["original_text"] == "two" and report[0]["offset_ms"] == 500
        assert c.get(path + "/tasks").json() == before
        parent = cmd.copy()
        for index in range(2):
            headers = h | {"Idempotency-Key": f"derive{index}"}
            task = c.post(path + "/snapshots/from-review", headers=headers, json=cmd)
            assert task.status_code == 202, task.text
            sid = task.json()["id"]
            assert c.post(path + "/snapshots/from-review", headers=headers, json=cmd).json()["id"] == sid
            wait_task(c, sid, "succeeded")
            run = skipped_run(c, path, h, sid, f"next{index}")
            page = c.get(path + "/review", params={"run_id": run}).json()
            cmd = dict(run_id=run)
            assert page["items"][0]["offset_ms"] == 0
            assert export(c, h, path, cmd).content == data.content
        assert export(c, h, path, parent).content == data.content


def test_cross_page_and_recovery(tmp_path, monkeypatch):
    with open_client(tmp_path) as c:
        h, path, cmd, rows = prepare(c, b"00:02 same\n" * 501)
        filters = dict(sources=[rows[0]["source_name"]], start_ms=2000, end_ms=2000, mode=1, font_size=25, color_rgb=0xffffff)
        assert len(c.get(path + "/review", params={"run_id": cmd["run_id"], **filters}).json()["items"]) == 100
        assert len(c.post(path + "/review/duplicates", headers=h, json=cmd | dict(filters=filters)).json()) == 500
        url = path + "/review/bulk-text"
        body = cmd | dict(filters=filters, action="replace", find="same", replacement="changed")
        preview = c.post(url + "/preview", headers=h, json=body).json()
        assert preview["changed"] == 501
        headers = h | {"Preview-Token": preview["token"], "Idempotency-Key": "bulk"}
        assert c.patch(url, headers=headers, json=body | {"replacement": "new"}).status_code == 409
        commit = ReviewRepository.commit_bulk_text

        def fail(*args):
            commit(*args)
            raise RuntimeError("interrupt")

        with monkeypatch.context() as patch:
            patch.setattr(ReviewRepository, "commit_bulk_text", fail)
            with pytest.raises(RuntimeError, match="interrupt"):
                c.patch(url, headers=headers, json=body)
        result = c.patch(url, headers=headers, json=body).json()
        assert result["changed_count"] == 501
        assert c.patch(url, headers=headers, json=body).json() == result
        assert c.patch(url, headers=headers | {"Idempotency-Key": "stale"}, json=body).status_code == 409
        body.update(cmd, find="changed", replacement="new")
        assert c.post(url + "/preview", headers=h, json=body).json()["conflicts"] == 501
        assert c.post(url + "/preview", headers=h, json=body).json()["changed"] == 0
        assert c.post(url + "/preview", headers=h, json=body | dict(include_edited=True)).json()["changed"] == 501
        with monkeypatch.context() as patch:
            claim = Tasks.claim
            patch.setattr(Tasks, "claim", lambda *args: None)
            sid = c.post(path + "/snapshots/from-review", headers=h | {"Idempotency-Key": "copy"}, json=cmd).json()["id"]
            tasks = c.app.state.tasks
            assert tasks.settle(claim(tasks, "import"), None).progress.done == 500
    with open_client(tmp_path) as c:
        h = connect_session(c)
        task = wait_task(c, sid, "paused")
        assert c.post(f"{API}/tasks/{sid}/resume", headers=h, json={"expected_version": task["version"]}).is_success
        assert wait_task(c, sid, "succeeded")["progress"]["done"] == 501
        assert c.delete(path, headers=h).status_code == 204


def test_export_guards_and_spaces(tmp_path):
    with open_client(tmp_path) as c:
        h, path, cmd, rows = prepare(c, b"00:02   a   b  \n00:03 c")
        body = cmd | dict(filters={}, action="spaces")
        preview = c.post(path + "/review/bulk-text/preview", headers=h, json=body).json()
        assert preview["sample"][0]["after"] == "a b"
        body.update(action="replace", find="c")
        assert c.post(path + "/review/bulk-text/preview", headers=h, json=body).json()["skipped"]["空白或无效正文"] == 1
        url = path + "/exports"
        assert c.post(url + "/preview", json=cmd).status_code == 403
        token = c.post(url + "/preview", headers=h, json=cmd).json()["token"]
        assert c.post(url, headers=h | {"Preview-Token": token}, json=cmd | dict(format="csv")).status_code == 409
        r = c.patch(path + "/review/offset", headers=h, json=cmd | dict(
            item_id=rows[0]["item_id"], offset_ms=-2001, apply_to_following=False))
        assert c.post(url, headers=h | {"Preview-Token": token}, json=cmd).status_code == 409
        assert r.status_code == 200
        preview = c.post(url + "/preview", headers=h, json=cmd).json()
        assert preview["blocked"]
        assert c.post(url, headers=h | {"Preview-Token": preview["token"]}, json=cmd).status_code == 422
        assert c.post(path + "/snapshots/from-review", headers=h | {"Idempotency-Key": "negative"}, json=cmd).status_code == 422
        assert export(c, h, path, cmd | {"original_time": True}).json()["items"][0]["time_ms"] == 2000


def test_unsupported_appearance_and_compatible_subset(tmp_path):
    from test_live_sending import FakeSource, sample

    source = FakeSource([sample(0, color="special", font_size=42), sample(1, color=0xff1122, font_size=36)])
    with open_client(tmp_path, live_source=source) as c:
        h = connect_session(c)
        project = c.post(API + "/projects?source=bilibili", json=PROJECT, headers=h).json()["id"]
        path = f"{API}/projects/{project}"
        sid = c.post(path + "/tasks", headers=h | {"Idempotency-Key": "video"},
                     json={"kind": "download", "mode": "bilibili"}).json()["id"]
        wait_task(c, sid, "succeeded")
        run = skipped_run(c, path, h, sid, "skip")
        page = c.get(path + "/review", params={"run_id": run, "color_rgb": -1}).json()
        assert len(page["items"]) == 1
        filters = {"colors": [-1, 0xff1122], "modes": [1, 5]}
        matched = c.get(path + "/review", params={"run_id": run, **filters}).json()["items"]
        assert {row["color_rgb"] for row in matched} == {None, 0xff1122}
        assert not c.get(path + "/review", params={"run_id": run, **filters, "modes": [1]}).json()["items"]
        cmd = dict(run_id=run)
        full = export(c, h, path, cmd).json()["items"]
        assert len(full) == 3 and full[1]["color"] == "special" and full[1]["font_size"] == 42
        assert full[0]["text"] == next(r["text"] for r in c.get(path + "/review", params={"run_id": run}).json()["items"]
                                      if r["checkbox_type"])
        compatible = export(c, h, path, cmd | {"compatible_only": True})
        parsed = parse_import(compatible.content, ImportOptions(filename="test.json"))
        assert not parsed.errors
        _, item = parsed.items
        assert (item.color, item.font_size, item.mode) == (0xff1122, 36, 5)


def test_concurrent_bulk_after_v38_upgrade(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing
    import sqlite3

    with open_client(tmp_path) as c:
        _, path, cmd, _ = prepare(c, b"00:02 same")
    db = tmp_path / "workbench.sqlite3"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("DROP TABLE review_bulk_receipts")
        conn.execute("UPDATE schema_version SET version=38")
    with open_client(tmp_path) as c:
        h = connect_session(c)
        url = path + "/review/bulk-text"
        with closing(sqlite3.connect(f"{db}.v38.bak")) as backup:
            assert backup.execute("SELECT COUNT(*) FROM import_requests").fetchone() == (1,)
        bodies = [cmd | dict(action="replace", filters={}, find="same", replacement=word)
                  for word in ("first", "second")]
        tokens = [c.post(url + "/preview", headers=h, json=body).json()["token"] for body in bodies]

        def apply(index):
            headers = h | {"Idempotency-Key": f"tab{index}", "Preview-Token": tokens[index]}
            return c.patch(url, headers=headers, json=bodies[index]).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(pool.map(apply, range(2)))
        assert sorted(statuses) == [200, 409]
        page = c.get(path + "/review", params={"run_id": cmd["run_id"]}).json()
        assert page["items"][0]["text"] == bodies[statuses.index(200)]["replacement"]


def test_export_size_warnings_and_preview_values():
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import Mock

    from danmaku.adapters.export_writer import output_text, serialize
    from danmaku.application.review.exports import prepare_export
    from danmaku.domain.inputs import NormalizedItem
    from danmaku.domain.processing import ExportOptions
    from danmaku.domain.review import ReviewedItem

    repo = Mock()
    repo.run.return_value = SimpleNamespace(state="succeeded", snapshot_id="sample", trial=False)
    repo.video_parts.return_value = None
    item = NormalizedItem(source_key="test", time_ms=0, text="x", color_rgb=0, font_size=25, mode=1)

    def preview(count, text, fmt="json"):
        repo.reviewed_items.return_value = [ReviewedItem(original=item, selected=True, source="A",
                                                       offset_ms=0, text=text)] * count
        cmd = ExportOptions(run_id="sample", format=fmt)
        return prepare_export(lambda: nullcontext(repo), SimpleNamespace(id="user"), "p", cmd, output_text, serialize)

    assert not preview(50000, "x").warnings
    assert preview(50001, "x").warnings
    assert preview(1, "x" * (10 * 1024 * 1024)).warnings
    assert preview(1, "=1+1", "csv").sample[0].text == "=1+1"
    assert preview(1, "a\nb", "txt").sample[0].text == "a b"
    assert preview(1, "x" * 200000, "tsv").issues


def test_direct_export_and_dedup(tmp_path):
    with open_client(tmp_path) as c:
        h, path, cmd, _ = prepare(c, b"00:02 same\n00:04 same\n00:08 same")
        body = cmd | dict(filters={}, window_ms=5000)
        url = path + "/review/deduplicate"
        preview = c.post(url + "/preview", headers=h, json=body).json()
        assert [p["time_ms"] for p in preview["pairs"]] == [4000]
        headers = h | {"Preview-Token": preview["token"], "Idempotency-Key": "dedup"}
        assert c.patch(url, headers=headers, json=body | dict(window_ms=9000)).status_code == 409
        result = c.patch(url, headers=headers, json=body).json()
        assert result["selected_count"] == 2
        assert c.patch(url, headers=headers, json=body).json() == result
        assert len(c.post(path + "/exports", headers=h, json=cmd).json()["items"]) == 2
        assert len(c.post(path + "/exports", headers=h, json=cmd | dict(selected_only=False)).json()["items"]) == 3
        assert not c.get(path + "/review", params=dict(run_id=cmd["run_id"], match_none=True)).json()["items"]
