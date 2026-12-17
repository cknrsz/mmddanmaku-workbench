import sqlite3
from contextlib import closing

import httpx
import pytest
from pydantic import SecretStr

from danmaku.adapters.credentials import MemoryCredentialStore
from danmaku.application.credential_changes import credential_changes
from danmaku.domain.analysis import MOCK_CONFIG, ModelConfig
from danmaku.domain.bilibili_login import BilibiliLoginSecret, BilibiliProfile
from danmaku.domain.inputs import REPOST_NOTICE
from danmaku.domain.workbench import WorkbenchError
from test_workbench import API, connect_session, create_project, open_client


def test_global_settings_commit_and_rollback_as_one_change(tmp_path):
    class Store(MemoryCredentialStore):
        references = []

        def put(self, secret):
            reference = super().put(secret)
            self.references.append(reference)
            return reference

    def verify(request):
        if "synthetic-rejected" in request.headers["cookie"]:
            return httpx.Response(200, json={"code": -101})
        return httpx.Response(200, json={"code": 0, "data": {"isLogin": True, "mid": 17001}})

    store = Store()
    path = f"{API}/settings"
    credential = {"sessdata": "synthetic-session", "bili_jct": "synthetic-token"}
    llm = {
        "provider": "openai_compatible", "base_url": "https://api.deepseek.com", "model": "deepseek-flash",
        "api_key": "synthetic-key", "thinking_enabled": False, "extra_requirements": "合成要求",
    }
    with open_client(tmp_path, credential_store=store, bilibili_transport=httpx.MockTransport(verify)) as client:
        assert client.get(path).status_code == 401
        headers = connect_session(client)
        initial = client.get(path).json()
        assert not initial["bilibili"]["configured"]
        assert initial["llm"]["provider"] == "mock"
        assert initial["sending"]["repost_notice_enabled"] is True
        assert initial["sending"]["repost_notice_text"] == REPOST_NOTICE.text
        assert client.put(path, json={"sending": {"rate_limit_seconds": 42}}).status_code == 403
        response = client.put(path, headers=headers, json={
            "bilibili": credential, "llm": llm, "sending": {"rate_limit_seconds": 42},
        })
        assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
        saved = response.json()
        assert saved["bilibili"] == {"configured": True, "account_id": "17001", "version": 1}
        assert saved["llm"]["configured"] and saved["llm"]["extra_requirements"] == "合成要求"
        assert saved["sending"]["rate_limit_seconds"] == 42
        assert all(secret not in response.text for secret in [*credential.values(), llm["api_key"]])
        assert client.get(path).json() == saved
        for text in ("", " \t　"):
            assert client.put(path, headers=headers, json={"sending": {"repost_notice_text": text}}).status_code == 422
            assert client.get(path).json() == saved

        rejected = client.put(path, headers=headers, json={
            "bilibili": {**credential, "sessdata": "synthetic-rejected"}, "sending": {"rate_limit_seconds": 16},
        })
        assert rejected.status_code == 409
        assert len(store.references) == 2
        invalid = client.put(path, headers=headers, json={
            "bilibili": credential, "llm": {**llm, "remove_api_key": True}, "sending": {"rate_limit_seconds": 16},
        })
        assert invalid.status_code == 422 and client.get(path).json() == saved
        assert len(store.references) == 3 and store.get(store.references[-1]) is None
        assert all(store.get(reference) is not None for reference in store.references[:2])

        updated = client.put(path, headers=headers, json={"sending": {"rate_limit_seconds": 60}}).json()
        assert updated["bilibili"] == saved["bilibili"] and updated["llm"] == saved["llm"]
        assert updated["sending"]["rate_limit_seconds"] == 60
    with open_client(tmp_path, credential_store=store) as client:
        connect_session(client)
        assert client.get(path).json() == updated


def test_send_interval_minimum_applies_to_both_settings_endpoints(tmp_path):
    settings = f"{API}/settings"
    timing = {"item_min_seconds": 5, "item_max_seconds": 5, "rate_limit_seconds": 0}
    with open_client(tmp_path) as client:
        headers = connect_session(client)
        for path in (settings, f"{settings}/sending"):
            for field in ("item_min_seconds", "item_max_seconds"):
                invalid = {**timing, field: 4}
                body = {"sending": invalid} if path == settings else invalid
                assert client.put(path, headers=headers, json=body).status_code == 422
            body = {"sending": timing} if path == settings else timing
            assert client.put(path, headers=headers, json=body).status_code == 200
            assert client.get(f"{settings}/sending").json() == timing


def test_removed_review_settings_are_rejected_and_removed_on_upgrade(tmp_path):
    path = f"{API}/settings"
    db = tmp_path / "workbench.sqlite3"
    with open_client(tmp_path) as client:
        headers = connect_session(client)
        assert set(client.get(path).json()) == {"bilibili", "llm", "sending"}
        assert client.put(path, headers=headers, json={"review": {"uncheck_small_by_default": False}}).status_code == 422

    # Version 42 stored the removed small-font preference in this table.
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute(
            "CREATE TABLE review_settings (owner_id VARCHAR PRIMARY KEY, uncheck_small_by_default BOOLEAN NOT NULL)"
        )
        connection.execute("INSERT INTO review_settings VALUES ('owner', 1)")
        connection.execute("UPDATE schema_version SET version = 42")

    with open_client(tmp_path) as client:
        headers = connect_session(client)
        assert set(client.get(path).json()) == {"bilibili", "llm", "sending"}
        assert client.put(path, headers=headers, json={"review": {"uncheck_small_by_default": False}}).status_code == 422

    assert db.with_name("workbench.sqlite3.v42.bak").is_file()
    with closing(sqlite3.connect(db)) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = 'review_settings'"
        ).fetchone() == (0,)


def test_global_sending_settings_merge_explicit_values_and_validate_saved_interval(tmp_path):
    path = f"{API}/settings"
    with open_client(tmp_path) as client:
        headers = connect_session(client)

        def update(sending):
            response = client.put(path, headers=headers, json={"sending": sending})
            assert response.status_code == 200, response.text
            return response.json()["sending"]

        saved = update({
            "item_min_seconds": 17, "item_max_seconds": 25, "rate_limit_seconds": 42, "dual_account_enabled": True,
        })
        assert update({"rate_limit_seconds": 180}) == {**saved, "rate_limit_seconds": 180}
        assert update({"item_min_seconds": 20})["item_max_seconds"] == 25
        assert update({"item_min_seconds": 5})["item_min_seconds"] == 5
        assert update({"item_min_seconds": 20})["item_min_seconds"] == 20
        assert update({"dual_account_enabled": False}) == {
            **saved, "item_min_seconds": 20, "rate_limit_seconds": 180, "dual_account_enabled": False,
        }
        assert update({"dual_account_enabled": True})["dual_account_enabled"] is True
        before = client.get(path).json()
        assert update({}) == before["sending"]
        assert update({"dual_account_enabled": None}) == before["sending"]

        for sending in ({"item_min_seconds": 26}, {"item_max_seconds": 19}, {"item_max_seconds": None}):
            response = client.put(path, headers=headers, json={"sending": sending})
            assert response.status_code == 422
            assert response.json()["error"]["code"] == "invalid_fields"
            assert client.get(path).json() == before

        legacy = client.put(f"{path}/sending", headers=headers, json={"rate_limit_seconds": 41})
        assert legacy.status_code == 200
        assert legacy.json() == {"item_min_seconds": 5, "item_max_seconds": 7, "rate_limit_seconds": 41}
        assert client.get(path).json()["sending"] == {**before["sending"], **legacy.json()}
        assert client.put(f"{path}/sending", headers=headers, json={"item_min_seconds": 8}).status_code == 422

        notice = {"repost_notice_enabled": False, "repost_notice_text": " 自定义合成声明 "}
        assert update(notice) == {**before["sending"], **legacy.json(), **notice}
        assert update({"repost_notice_enabled": True})["repost_notice_text"] == notice["repost_notice_text"]
        assert client.put(f"{path}/sending", headers=headers, json={"rate_limit_seconds": 42}).status_code == 200
        assert client.get(path).json()["sending"]["repost_notice_text"] == notice["repost_notice_text"]


def test_repost_notice_length_limit_applies_to_new_text_only(tmp_path):
    path = f"{API}/settings"
    valid = "中😀" * 50
    overlong = valid + "字"
    with open_client(tmp_path) as client:
        headers = connect_session(client)

        def update(sending):
            return client.put(path, headers=headers, json={"sending": sending})

        assert update({"repost_notice_text": valid}).status_code == 200
        assert update({"repost_notice_text": overlong}).status_code == 422
        assert update({"repost_notice_enabled": False}).json()["sending"]["repost_notice_text"] == valid

        # Simulate settings saved before the length limit was introduced.
        with closing(sqlite3.connect(tmp_path / "workbench.sqlite3")) as connection, connection:
            connection.execute("UPDATE send_timing SET data = json_set(data, '$.repost_notice_text', ?)", (overlong,))

        assert client.get(path).json()["sending"]["repost_notice_text"] == overlong
        assert update({"dual_account_enabled": True}).status_code == 200
        assert create_project(client, headers)
        assert update({"repost_notice_text": valid}).json()["sending"]["repost_notice_text"] == valid


class RotatingCredentialStore(MemoryCredentialStore):
    def __init__(self):
        super().__init__()
        self.on_get = None
        self.reads = []

    def get(self, reference):
        self.reads.append(reference)
        if self.on_get is not None:
            action, self.on_get = self.on_get, None
            action()
        return super().get(reference)


@pytest.mark.parametrize("change", ["rotate", "rebind", "logout", "unchanged"])
def test_frozen_bilibili_account_rechecks_same_role_after_old_secret_disappears(tmp_path, change):
    store = RotatingCredentialStore()
    owner_id = "synthetic-owner"
    account_id = "17001"
    old = BilibiliLoginSecret(sessdata="synthetic-old-session", bili_jct="synthetic-token")
    new = BilibiliLoginSecret(sessdata="synthetic-new-session", bili_jct="synthetic-token")
    with open_client(tmp_path, credential_store=store) as client:
        settings = client.app.state.bilibili_settings
        settings.save_scanned(owner_id, old, BilibiliProfile(account_id="17003"), "primary")
        settings.save_scanned(owner_id, old, BilibiliProfile(account_id=account_id), "secondary")
        settings.save_scanned("another-owner", old, BilibiliProfile(account_id=account_id), "secondary")
        with settings.database() as repository:
            original = repository.bilibili_account(owner_id, "secondary").secret_ref

        def change_binding():
            if change in {"rotate", "rebind"}:
                uid = account_id if change == "rotate" else "17002"
                settings.save_scanned(owner_id, new, BilibiliProfile(account_id=uid), "secondary")
            elif change == "logout":
                with credential_changes() as changes, settings.database(write=True) as repository:
                    repository.delete_bilibili_account(owner_id, "secondary")
                    changes.remove(store, original)
            else:
                store.delete(original)

        store.on_get = change_binding
        if change == "rotate":
            assert settings.secret(owner_id, account_id, "secondary").sessdata == new.sessdata
            with settings.database() as repository:
                replacement = repository.bilibili_account(owner_id, "secondary").secret_ref
            assert store.reads == [original, replacement]
        else:
            with pytest.raises(WorkbenchError) as failed:
                settings.secret(owner_id, account_id, "secondary")
            expected = "bilibili_account_changed" if change == "rebind" else "bilibili_credential_missing"
            assert failed.value.info.code == expected
            assert store.reads == [original]


@pytest.mark.parametrize("change", ["rotate", "remove", "unchanged", "replacement_missing"])
def test_frozen_model_config_rechecks_only_same_owner_and_full_endpoint(tmp_path, change):
    store = RotatingCredentialStore()
    owner_id = "synthetic-owner"
    endpoint = "https://synthetic.invalid/v1"
    other_endpoint = "https://synthetic.invalid/v2"
    config = ModelConfig(provider="openai_compatible", base_url=endpoint, model="synthetic-v1", version=1)
    replacement = store.put(SecretStr("synthetic-new-key"))
    original = store.put(SecretStr("synthetic-old-key"))
    with open_client(tmp_path, credential_store=store) as client:
        settings = client.app.state.llm_settings
        with settings.database(write=True) as repository:
            repository.save_model_credential(owner_id, endpoint, original)
            repository.save_model_credential(owner_id, other_endpoint, store.put(SecretStr("path-scoped-key")))
            repository.save_model_credential("another-owner", endpoint, store.put(SecretStr("owner-scoped-key")))
            repository.save_model_config(owner_id, config.model_copy(update={"base_url": other_endpoint, "version": 2}))
        assert settings.secret(owner_id, MOCK_CONFIG) is None
        assert store.reads == []

        def change_reference():
            with credential_changes() as changes, settings.database(write=True) as repository:
                if change == "remove":
                    repository.remove_model_credential(owner_id, endpoint)
                elif change != "unchanged":
                    repository.save_model_credential(owner_id, endpoint, replacement)
                changes.remove(store, original)
                if change == "replacement_missing":
                    changes.remove(store, replacement)

        store.on_get = change_reference
        if change == "rotate":
            assert settings.secret(owner_id, config) == SecretStr("synthetic-new-key")
        else:
            with pytest.raises(WorkbenchError) as failed:
                settings.secret(owner_id, config)
            assert failed.value.info.code == "llm_credential_missing"
        expected = [original, replacement] if change in {"rotate", "replacement_missing"} else [original]
        assert store.reads == expected


def test_generic_process_ignores_global_extra_requirements_while_legacy_keeps_it(tmp_path):
    from test_analysis import app_with_inputs, classify, prepare, source
    from test_workbench import wait_task

    seen = []

    class RecordingModel:
        async def generate(self, config, secret, operation, instructions, data):
            seen.append((operation, instructions))
            if operation == "process":
                return {"items": [{"id": item["id"], "decision": "keep"} for item in data["items"]]}
            return {"items": [{"id": item["id"], "category": "other", "evidence": "sufficient"} for item in data["items"]]}

    with app_with_inputs(tmp_path, [source("测试弹幕", 1000, 1)], model=RecordingModel()) as client:
        headers = connect_session(client)
        saved = client.put(f"{API}/settings/llm", headers=headers, json={
            "provider": "openai_compatible", "base_url": "https://model.example.invalid/v1",
            "model": "synthetic-v1", "api_key": "synthetic-key", "extra_requirements": "GLOBAL_LEGACY_ONLY",
        }).json()
        project, base = prepare(client, headers)
        preset = client.post(f"{API}/presets", headers=headers, json={
            "format_version": 1, "name": "通用预设", "operations": ["filter"],
            "subtitle_policy": "none", "instructions": "PRESET_RULE",
        }).json()

        legacy_id = classify(client, project, {**base, "llm_config_version": saved["version"]}, headers, key="leg").json()["id"]
        wait_task(client, legacy_id, "succeeded")
        generic_id = classify(client, project, {
            "kind": "classify", "snapshot_id": base["snapshot_id"], "llm_config_version": saved["version"],
            "preset_id": preset["id"], "run_requirements": "RUN_ONLY_REQ",
        }, headers, key="gen").json()["id"]
        wait_task(client, generic_id, "succeeded")

        assert seen[0][0] == "classify" and "GLOBAL_LEGACY_ONLY" in seen[0][1]
        assert seen[1][0] == "process"
        assert "PRESET_RULE" in seen[1][1] and "RUN_ONLY_REQ" in seen[1][1]
        assert "GLOBAL_LEGACY_ONLY" not in seen[1][1]
