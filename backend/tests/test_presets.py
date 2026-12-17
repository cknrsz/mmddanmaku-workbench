from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import sqlite3
from threading import Event

import httpx
import pytest

from danmaku.adapters.credentials import MemoryCredentialStore
from danmaku.adapters.llm import SyntheticModel
from danmaku.application.sessions import LocalSession, LocalSessions
from danmaku.domain.analysis import ModelConfig
from danmaku.domain.presets import BUILTIN_TRANSLATION_PRESET_ID
from danmaku.domain.workbench import Principal
from danmaku.persistence.database import Database, SCHEMA_VERSION
from test_analysis import ENDPOINT, SYNTHETIC_KEY, app_with_inputs, classify, prepare, source, upload_subtitle
from test_imports import material
from test_workbench import API, ORIGIN, PROJECT, connect_session, open_client, wait_task


def _create_mock_project(client, headers):
    response = client.post(f"{API}/projects?source=mock", json=PROJECT, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["id"]


class MultiOwnerSessions(LocalSessions):
    def __init__(self):
        super().__init__()
        self.next_owner = "owner-a"

    def open(self, existing: str | None):
        if existing and existing in self.sessions:
            return existing, self.sessions[existing]
        token = f"tok-{self.next_owner}"
        session = LocalSession(Principal(id=self.next_owner), f"csrf-{self.next_owner}", 10**12)
        self.sessions[token] = session
        return token, session


def _create_preset(client, headers, **overrides):
    body = {
        "format_version": 1,
        "name": "筛选广告",
        "description": "排除广告和引流信息",
        "operations": ["filter"],
        "subtitle_policy": "none",
        "instructions": "排除明确的广告和引流信息。正常讨论保留。",
        **overrides,
    }
    response = client.post(f"{API}/presets", headers=headers, json=body)
    assert response.status_code == 201, response.text
    return response.json()


def test_builtin_preset_readonly_duplicate_versioning_and_concurrency(tmp_path):
    with open_client(tmp_path) as client:
        headers = connect_session(client)
        listed = client.get(f"{API}/presets").json()
        assert [item["id"] for item in listed] == [BUILTIN_TRANSLATION_PRESET_ID]
        builtin = listed[0]
        assert builtin["builtin"] is True and builtin["name"] == "过滤翻译弹幕" and builtin["subtitle_policy"] == "required"

        put_builtin = client.put(f"{API}/presets/{BUILTIN_TRANSLATION_PRESET_ID}", headers=headers, json={
            "name": "改名", "operations": ["filter"], "subtitle_policy": "none", "instructions": "x", "expected_version": 1,
        })
        assert put_builtin.status_code == 409 and put_builtin.json()["error"]["code"] == "preset_readonly"
        assert "只读" not in put_builtin.json()["error"]["message"]
        deact_builtin = client.post(
            f"{API}/presets/{BUILTIN_TRANSLATION_PRESET_ID}/deactivate", headers=headers, json={"expected_version": 1},
        )
        assert deact_builtin.status_code == 409 and deact_builtin.json()["error"]["code"] == "preset_readonly"
        del_builtin = client.delete(f"{API}/presets/{BUILTIN_TRANSLATION_PRESET_ID}", headers=headers)
        assert del_builtin.status_code == 409 and del_builtin.json()["error"]["code"] == "preset_readonly"

        copy = client.post(f"{API}/presets/{BUILTIN_TRANSLATION_PRESET_ID}/duplicate", headers=headers).json()
        assert copy["builtin"] is False and copy["current_version"] == 1 and copy["engine"] == "generic"
        assert copy["subtitle_policy"] == "required"

        # Concurrent updates with the same expected_version: only one wins, the other gets 409.
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(client.put, f"{API}/presets/{copy['id']}", headers=headers, json={
                "name": "并发 A", "description": "A", "operations": ["filter"],
                "subtitle_policy": "optional", "instructions": "规则 A", "expected_version": 1,
            })
            f2 = pool.submit(client.put, f"{API}/presets/{copy['id']}", headers=headers, json={
                "name": "并发 B", "description": "B", "operations": ["filter"],
                "subtitle_policy": "optional", "instructions": "规则 B", "expected_version": 1,
            })
            r1, r2 = f1.result(timeout=5), f2.result(timeout=5)
        statuses = sorted((r1.status_code, r2.status_code))
        assert statuses == [200, 409]
        winner = r1.json() if r1.status_code == 200 else r2.json()
        loser = r2.json() if r1.status_code == 200 else r1.json()
        assert winner["current_version"] == 2
        assert loser["error"]["code"] == "version_conflict"

        versions = client.get(f"{API}/presets/{copy['id']}/versions").json()
        assert [v["version"] for v in versions] == [2, 1]

        deactivated = client.post(
            f"{API}/presets/{copy['id']}/deactivate", headers=headers, json={"expected_version": 2},
        )
        assert deactivated.status_code == 200 and deactivated.json()["active"] is False
        assert [p["id"] for p in client.get(f"{API}/presets").json()] == [BUILTIN_TRANSLATION_PRESET_ID]
        all_presets = client.get(f"{API}/presets", params={"include_inactive": "true"}).json()
        assert copy["id"] in {p["id"] for p in all_presets}

        # Permanent delete removes the preset completely.
        temp = _create_preset(client, headers, name="待永久删除")
        assert client.delete(f"{API}/presets/{temp['id']}", headers=headers).status_code == 204
        assert client.get(f"{API}/presets/{temp['id']}").status_code == 404
        assert client.delete(f"{API}/presets/{temp['id']}", headers=headers).status_code == 404
        assert temp["id"] not in {
            p["id"] for p in client.get(f"{API}/presets", params={"include_inactive": "true"}).json()
        }


def test_unchanged_preset_update_keeps_current_version(tmp_path):
    with open_client(tmp_path) as client:
        headers = connect_session(client)
        created = _create_preset(client, headers)
        unchanged = client.put(f"{API}/presets/{created['id']}", headers=headers, json={
            "name": f" {created['name']} ", "description": f" {created['description']} ", "operations": ["filter"],
            "subtitle_policy": created["subtitle_policy"], "instructions": f" {created['instructions']} ",
            "expected_version": created["current_version"],
        })
        assert unchanged.status_code == 200
        assert unchanged.json()["current_version"] == 1
        assert [version["version"] for version in client.get(
            f"{API}/presets/{created['id']}/versions", headers=headers,
        ).json()] == [1]

        changed = client.put(f"{API}/presets/{created['id']}", headers=headers, json={
            "name": created["name"], "description": created["description"], "operations": ["filter"],
            "subtitle_policy": created["subtitle_policy"], "instructions": "排除明确的广告和引流信息。",
            "expected_version": 1,
        })
        assert changed.status_code == 200
        assert changed.json()["current_version"] == 2
        assert [version["version"] for version in client.get(
            f"{API}/presets/{created['id']}/versions", headers=headers,
        ).json()] == [2, 1]


def test_preset_export_and_import_validation_boundaries(tmp_path):
    with open_client(tmp_path) as client:
        headers = connect_session(client)
        created = _create_preset(client, headers)
        exported = client.get(f"{API}/presets/{created['id']}/export")
        assert exported.status_code == 200
        spec = exported.json()
        assert set(spec) == {"format_version", "name", "description", "operations", "subtitle_policy", "instructions"}

        for bad_payload, expected_field in [
            ("{not-json", "content"),
            ("[]", "root"),
            (json.dumps({**spec, "format_version": 2}), "format_version"),
            (json.dumps({**spec, "operations": ["rewrite"]}), "operations"),
            (json.dumps({**spec, "api_key": "secret-should-reject"}), "api_key"),
            (json.dumps({**spec, "base_url": "https://evil.invalid"}), "base_url"),
            (json.dumps({**spec, "tools": ["shell"]}), "tools"),
        ]:
            preview = client.post(f"{API}/presets/import/preview", headers=headers, json={"content": bad_payload})
            assert preview.status_code == 200
            body = preview.json()
            assert body["valid"] is False and body["token"] is None
            assert any(expected_field in issue["field"] for issue in body["errors"])
            assert "secret-should-reject" not in preview.text

        raw_good = json.dumps(spec, ensure_ascii=False)
        good_preview = client.post(f"{API}/presets/import/preview", headers=headers, json={"content": raw_good}).json()
        assert good_preview["valid"] is True and good_preview["token"]

        tampered = client.post(
            f"{API}/presets/import",
            headers={**headers, "Preview-Token": "wrong-token"},
            json={"content": raw_good},
        )
        assert tampered.status_code == 409 and tampered.json()["error"]["code"] == "preview_changed"

        confirmed = client.post(
            f"{API}/presets/import",
            headers={**headers, "Preview-Token": good_preview["token"]},
            json={"content": raw_good},
        )
        assert confirmed.status_code == 201 and confirmed.json()["name"] == created["name"]
        assert confirmed.json()["id"] != created["id"]


def test_preset_cross_user_isolation(tmp_path):
    sessions = MultiOwnerSessions()
    with open_client(tmp_path, sessions=sessions) as client:
        sessions.next_owner = "owner-a"
        client.cookies.clear()
        h_a = connect_session(client)
        preset = _create_preset(client, h_a, name="A 的预设")
        pid = preset["id"]

        sessions.next_owner = "owner-b"
        client.cookies.clear()
        h_b = connect_session(client)
        assert [p["id"] for p in client.get(f"{API}/presets", params={"include_inactive": "true"}).json()] == [
            BUILTIN_TRANSLATION_PRESET_ID,
        ]
        assert client.get(f"{API}/presets/{pid}").status_code == 404
        assert client.get(f"{API}/presets/{pid}/versions").status_code == 404
        assert client.get(f"{API}/presets/{pid}/export").status_code == 404
        assert client.put(f"{API}/presets/{pid}", headers=h_b, json={
            "name": "偷改", "operations": ["filter"], "subtitle_policy": "none", "instructions": "x", "expected_version": 1,
        }).status_code == 404
        assert client.post(f"{API}/presets/{pid}/duplicate", headers=h_b).status_code == 404
        assert client.post(f"{API}/presets/{pid}/deactivate", headers=h_b, json={"expected_version": 1}).status_code == 404
        assert client.delete(f"{API}/presets/{pid}", headers=h_b).status_code == 404

        proj_b = _create_mock_project(client, h_b)
        imp = material(client, f"{API}/projects/{proj_b}", h_b, b"00:01 \xe6\xad\xa3\xe5\xb8\xb8\xe5\xbc\xb9\xe5\xb9\x95", key="imp-b")
        wait_task(client, imp["task"]["id"], "succeeded")
        run_b = classify(client, proj_b, {
            "kind": "classify", "snapshot_id": imp["task"]["id"], "llm_config_version": 0, "preset_id": pid,
        }, h_b, key="cross-run")
        assert run_b.status_code == 404 and run_b.json()["error"]["code"] == "preset_not_found"


def test_subtitle_policy_enforcement_and_no_leak_when_none(tmp_path):
    captured = []

    class CapturingModel(SyntheticModel):
        async def generate(self, config, secret, operation, instructions, data):
            captured.append((operation, instructions, data))
            return await super().generate(config, secret, operation, instructions, data)

    with open_client(tmp_path, model_providers={"mock": CapturingModel()}) as client:
        headers = connect_session(client)
        project = _create_mock_project(client, headers)
        imported = material(
            client, f"{API}/projects/{project}", headers,
            b"00:01 \xe6\xad\xa3\xe5\xb8\xb8\xe8\xae\xa8\xe8\xae\xba\n00:02 \xe5\x8a\xa0\xe7\xbe\xa4\xe5\xb9\xbf\xe5\x91\x8a\xe9\x93\xbe\xe6\x8e\xa5\n00:03 \xe4\xb8\x8d\xe7\xa1\xae\xe5\xae\x9a\xe7\x9a\x84\xe5\x86\x85\xe5\xae\xb9",
            key="local-import",
        )
        sid = imported["task"]["id"]
        wait_task(client, sid, "succeeded")
        zh = upload_subtitle(client, project, headers, [(0, 4, "秘密台词不要外发")], "zh.srt")

        ad_preset = _create_preset(client, headers, subtitle_policy="none")
        req_preset = _create_preset(client, headers, name="需字幕筛选", subtitle_policy="required")

        # Switching to required preset without subtitles is rejected by backend.
        missing_sub = classify(client, project, {
            "kind": "classify", "snapshot_id": sid, "llm_config_version": 0, "preset_id": req_preset["id"],
        }, headers, key="missing-sub")
        assert missing_sub.status_code == 422 and missing_sub.json()["error"]["code"] == "subtitle_required"

        # Running subtitle_policy="none" succeeds even without subtitles, AND even when project has subtitles
        # and client passes subtitle_version_id, subtitles are stripped and never sent to the model.
        run_id = classify(client, project, {
            "kind": "classify", "snapshot_id": sid, "subtitle_version_id": zh,
            "llm_config_version": 0, "preset_id": ad_preset["id"],
        }, headers, key="ad-run").json()["id"]
        wait_task(client, run_id, "succeeded")

        assert len(captured) == 1
        op, instructions, payload = captured[0]
        assert op == "process"
        assert "chinese_subtitles" not in payload and "japanese_subtitles" not in payload
        assert "秘密台词不要外发" not in instructions

        # Uploaded subtitle is NOT locked by a subtitle_policy="none" run.
        assert client.delete(f"{API}/projects/{project}/subtitles/{zh}", headers=headers).status_code == 204


def test_paused_run_keeps_v1_after_preset_update_deactivation_and_restart(tmp_path):
    seen_instructions = []
    started = Event()
    release = Event()

    class BlockingModel(SyntheticModel):
        async def generate(self, config, secret, operation, instructions, data):
            seen_instructions.append(instructions)
            if len(seen_instructions) == 1:
                started.set()
                while not release.is_set():
                    await pytest.importorskip("asyncio").sleep(0.01)
                from danmaku.application.classification.model import ModelFailure
                raise ModelFailure("llm_credential_rejected")
            return await super().generate(config, secret, operation, instructions, data)

    def http_handler(_req):
        return httpx.Response(401, json={"error": {"message": "bad"}})

    store = MemoryCredentialStore()
    with open_client(tmp_path, credential_store=store, model_providers={"openai_compatible": BlockingModel()}) as client:
        headers = connect_session(client)
        saved = client.put(f"{API}/settings/llm", headers=headers, json={
            "provider": "openai_compatible", "base_url": ENDPOINT, "model": "synthetic-v1", "api_key": SYNTHETIC_KEY,
        }).json()
        preset = _create_preset(client, headers, name="版本测试", instructions="第一版规则_V1_MARKER", subtitle_policy="none")
        project = _create_mock_project(client, headers)
        imp = material(client, f"{API}/projects/{project}", headers, b"00:01 \xe6\x99\xae\xe9\x80\x9a", key="imp")
        wait_task(client, imp["task"]["id"], "succeeded")

        run_id = classify(client, project, {
            "kind": "classify", "snapshot_id": imp["task"]["id"],
            "llm_config_version": saved["version"], "preset_id": preset["id"], "preset_version": 1,
        }, headers, key="v1-run").json()["id"]
        assert started.wait(5)
        release.set()
        paused = wait_task(client, run_id, "paused")
        assert paused["error"]["code"] == "llm_credential_rejected"

        # Update preset to v2 and deactivate it while v1 task is paused.
        v2 = client.put(f"{API}/presets/{preset['id']}", headers=headers, json={
            "name": "版本测试", "description": "", "operations": ["filter"],
            "subtitle_policy": "none", "instructions": "第二版规则_V2_MARKER", "expected_version": 1,
        }).json()
        assert v2["current_version"] == 2
        assert client.delete(f"{API}/presets/{preset['id']}", headers=headers).status_code == 204
        assert client.get(f"{API}/presets/{preset['id']}").status_code == 404

        # Cannot create a new task after the preset is deleted.
        rejected = classify(client, project, {
            "kind": "classify", "snapshot_id": imp["task"]["id"],
            "llm_config_version": saved["version"], "preset_id": preset["id"],
        }, headers, key="after-del")
        assert rejected.status_code == 404 and rejected.json()["error"]["code"] == "preset_not_found"

    # Restart app with fresh client & MemoryCredentialStore re-populated (same store instance).
    class RecordingRestartModel(SyntheticModel):
        async def generate(self, config, secret, operation, instructions, data):
            seen_instructions.append(instructions)
            return await super().generate(config, secret, operation, instructions, data)

    with open_client(tmp_path, credential_store=store, model_providers={"openai_compatible": RecordingRestartModel()}) as client:
        headers = connect_session(client)
        task = client.get(f"{API}/tasks/{run_id}").json()
        resumed = client.post(f"{API}/tasks/{run_id}/resume", headers=headers, json={"expected_version": task["version"]})
        assert resumed.status_code == 202
        wait_task(client, run_id, "succeeded")
        run = client.get(f"{API}/projects/{project}/runs/{run_id}").json()
        assert run["preset"]["version"] == 1
        assert "第一版规则_V1_MARKER" in seen_instructions[-1]
        assert "第二版规则_V2_MARKER" not in seen_instructions[-1]


def test_trial_runs_sampling_and_strict_isolation(tmp_path):
    sent_batches = []

    class RecordingModel(SyntheticModel):
        async def generate(self, config, secret, operation, instructions, data):
            sent_batches.append((operation, [item["text"] for item in data["items"]]))
            return await super().generate(config, secret, operation, instructions, data)

    with open_client(tmp_path, model_providers={"mock": RecordingModel()}) as client:
        headers = connect_session(client)
        project = _create_mock_project(client, headers)
        lines = "\n".join(
            f"00:{sec:02d} " + ("加群广告" if sec == 2 else "不确定" if sec == 4 else f"条目{sec}")
            for sec in range(1, 11)
        ).encode()
        imp = material(client, f"{API}/projects/{project}", headers, lines, key="imp-10")
        sid = imp["task"]["id"]
        wait_task(client, sid, "succeeded")
        zh = upload_subtitle(client, project, headers, [(0, 10, "同步字幕")], "zh.srt")

        # Formal skip-analysis run + confirm review so we can verify trial does NOT disturb formal state.
        formal_id = classify(client, project, {
            "kind": "classify", "snapshot_id": sid, "skip_analysis": True,
        }, headers, key="formal-skip").json()["id"]
        wait_task(client, formal_id, "succeeded")
        confirm_res = client.put(
            f"{API}/projects/{project}/workflow/review",
            headers=headers,
            json={"run_id": formal_id},
        )
        assert confirm_res.status_code == 200
        before_workflow = client.get(f"{API}/projects/{project}/inputs").json()["workflow"]
        assert before_workflow["review"]["token"]

        preset = _create_preset(client, headers, name="试运行广告筛选", subtitle_policy="optional")

        # 1) First N sampling
        t_first = classify(client, project, {
            "kind": "classify", "snapshot_id": sid, "llm_config_version": 0,
            "preset_id": preset["id"], "trial": True, "sample": {"mode": "first", "count": 4},
        }, headers, key="trial-first").json()["id"]
        done_first = wait_task(client, t_first, "succeeded")
        assert done_first["checkpoint"]["trial"] is True and done_first["progress"]["done"] == 4
        assert sent_batches[-1] == ("process", ["条目1", "加群广告", "条目3", "不确定"])

        trial_detail = client.get(f"{API}/projects/{project}/runs/{t_first}/trial-items").json()
        assert trial_detail["counts"]["keep"] == 2
        assert trial_detail["counts"]["exclude"] == 1
        assert trial_detail["counts"]["review"] == 1

        # 2) Reproducible random sampling with fixed seed
        for key in ("trial-rand-1", "trial-rand-2"):
            tid = classify(client, project, {
                "kind": "classify", "snapshot_id": sid, "llm_config_version": 0,
                "preset_id": preset["id"], "trial": True, "sample": {"mode": "random", "count": 3, "seed": 12345},
            }, headers, key=key).json()["id"]
            wait_task(client, tid, "succeeded")
        assert sent_batches[-1] == sent_batches[-2] and len(sent_batches[-1][1]) == 3

        # 3) Time range sampling and empty sample error
        t_range = classify(client, project, {
            "kind": "classify", "snapshot_id": sid, "llm_config_version": 0,
            "preset_id": preset["id"], "trial": True,
            "sample": {"mode": "time_range", "start_ms": 2000, "end_ms": 5000, "max_count": 10},
        }, headers, key="trial-range").json()["id"]
        wait_task(client, t_range, "succeeded")
        assert sent_batches[-1] == ("process", ["加群广告", "条目3", "不确定", "条目5"])

        empty_range = classify(client, project, {
            "kind": "classify", "snapshot_id": sid, "llm_config_version": 0,
            "preset_id": preset["id"], "trial": True,
            "sample": {"mode": "time_range", "start_ms": 99000, "end_ms": 100000, "max_count": 10},
        }, headers, key="trial-empty")
        assert empty_range.status_code == 422 and empty_range.json()["error"]["code"] == "sample_empty"

        # Verify strict isolation: workflow, formal review, reviewable runs, and rejection of trial in review/send.
        after_workflow = client.get(f"{API}/projects/{project}/inputs").json()["workflow"]
        assert after_workflow == before_workflow
        reviewable = client.get(f"{API}/projects/{project}/runs", params={"reviewable": "true"}).json()["items"]
        assert [r["id"] for r in reviewable] == [formal_id]
        assert client.get(f"{API}/projects/{project}/review", params={"run_id": t_first}).status_code == 409
        assert client.put(
            f"{API}/projects/{project}/workflow/review",
            headers=headers,
            json={"run_id": t_first},
        ).status_code == 409
        assert client.get(f"{API}/projects/{project}/runs/{formal_id}/trial-items").status_code == 409


@pytest.mark.parametrize("old_version", [34, 37, 39])
def test_schema_v40_upgrade_and_failure_backup_restore(tmp_path, monkeypatch, old_version):
    db_path = tmp_path / "workbench.sqlite3"
    with open_client(tmp_path) as client:
        headers = connect_session(client)
        _create_preset(client, headers, name="升级前预设")

    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("DROP TABLE processing_preset_versions")
        conn.execute("DROP TABLE processing_presets")
        conn.execute("UPDATE schema_version SET version = ?", (old_version,))

    # Simulate an upgrade failure and verify backup restores cleanly before retry.
    if old_version == 39:
        with monkeypatch.context() as patch:
            original = Database._add_project_repost_notice_text

            def fail_once(connection):
                original(connection)
                raise RuntimeError("synthetic upgrade crash")

            patch.setattr(Database, "_add_project_repost_notice_text", staticmethod(fail_once))
            with pytest.raises(RuntimeError, match="synthetic upgrade crash"):
                db = Database(db_path)
                db.initialize()
        backup = db_path.with_name(f"{db_path.name}.v{old_version}.bak")
        assert backup.is_file()
        with closing(sqlite3.connect(backup)) as conn:
            assert conn.execute("SELECT version FROM schema_version").fetchone() == (old_version,)

    with open_client(tmp_path) as client:
        headers = connect_session(client)
        presets = client.get(f"{API}/presets").json()
        assert [p["id"] for p in presets] == [BUILTIN_TRANSLATION_PRESET_ID]
        created = _create_preset(client, headers, name="升级后新建")
        assert created["current_version"] == 1
        with closing(sqlite3.connect(db_path)) as conn:
            assert conn.execute("SELECT version FROM schema_version").fetchone() == (SCHEMA_VERSION,)
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
