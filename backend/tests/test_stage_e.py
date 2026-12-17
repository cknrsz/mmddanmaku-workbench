import asyncio
import json
import sqlite3
from threading import Event, Lock
from time import monotonic, sleep

import httpx
import pytest
from pydantic import SecretStr

from danmaku.adapters.credentials import MemoryCredentialStore
from danmaku.adapters.llm import ChatCompletions, SyntheticModel
from danmaku.application.classification.model import ModelFailure, ModelLimits
from danmaku.domain.analysis import ModelConfig
from danmaku.persistence.database import SCHEMA_VERSION
from test_analysis import (
    ENDPOINT, SYNTHETIC_KEY, app_with_inputs, classify, prepare, results, source, upload_subtitle,
)
from test_google_ai import CATALOG, KEY, NEON, SETTINGS, frame as google_frame, google_config, model as google_model, sse as google_sse
from test_workbench import API, connect_session, create_project, download, open_client, wait_task


def _usage_events(response):
    return [
        json.loads(part.split("\ndata: ", 1)[1])
        for part in response.text.split("\n\n")
        if part.startswith("event: analysis.usage\n")
    ]


def _wait_task(client, task_id, expected_state, timeout=25):
    deadline = monotonic() + timeout
    last = None
    while monotonic() < deadline:
        last = client.get(f"{API}/tasks/{task_id}").json()
        if last["state"] == expected_state:
            return last
        sleep(0.02)
    raise AssertionError(f"Task {task_id} did not reach {expected_state!r} within {timeout}s: {last}")


def test_google_preflight_count_tokens_catalog_limits_and_fallback(tmp_path):
    count_calls = []
    fail_count = False

    def respond(request):
        if request.url.path == "/v1beta/models":
            entry = google_model(NEON)
            entry["inputTokenLimit"] = 1_000_000
            entry["outputTokenLimit"] = 1_200
            return httpx.Response(200, json={"models": [entry]})
        if request.url.path.endswith(":countTokens"):
            body = json.loads(request.content)
            count_calls.append(body)
            if fail_count:
                return httpx.Response(429, json={"error": {"message": "rate limit"}})
            text = body["generateContentRequest"]["contents"][0]["parts"][0]["text"]
            parsed = json.loads(text)
            if "japanese_subtitles" in parsed or len(parsed.get("items", [])) > 15:
                return httpx.Response(200, json={"totalTokens": 2500})
            if len(parsed.get("items", [])) == 10:
                return httpx.Response(200, json={"totalTokens": 400})
            return httpx.Response(200, json={"totalTokens": 4})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    items = [source(f"合成弹幕 {i}", 1000 + i * 10, i) for i in range(60)]
    with app_with_inputs(tmp_path, items, google_ai_transport=httpx.MockTransport(respond)) as client:
        headers = connect_session(client)
        assert client.put(f"{API}/settings", headers=headers, json={
            "llm": google_config(NEON, "high", api_key=KEY),
        }).status_code == 200
        project, body = prepare(client, headers)
        llm_version = client.get(SETTINGS).json()["version"]

        preflight = client.post(
            f"{API}/projects/{project}/analysis/preflight",
            headers=headers,
            json={
                "snapshot_id": body["snapshot_id"],
                "subtitle_version_id": body["subtitle_version_id"],
                "foreign_subtitle_version_id": body["foreign_subtitle_version_id"],
                "llm_config_version": llm_version,
            },
        )
        assert preflight.status_code == 200
        data = preflight.json()
        assert data["input_tokens"] == 2500
        assert data["input_source"] == "provider_api"
        assert data["output_limit"] == 1200
        assert data["context_limit"] == 1_000_000
        assert data["limit_source"] == "provider_catalog"
        assert data["exceeds_output_limit"] is True
        assert data["would_exceed"] is True
        assert data["recommended_batch_count"] > 1
        assert len(count_calls) >= 2
        assert "generateContentRequest" in count_calls[0]

        fail_count = True
        fallback = client.post(
            f"{API}/projects/{project}/analysis/preflight",
            headers=headers,
            json={
                "snapshot_id": body["snapshot_id"],
                "subtitle_version_id": body["subtitle_version_id"],
                "foreign_subtitle_version_id": body["foreign_subtitle_version_id"],
                "llm_config_version": llm_version,
            },
        )
        assert fallback.status_code == 200
        assert fallback.json()["input_source"] == "local_estimate"
        assert any("本地校准估算" in w for w in fallback.json()["warnings"])


def test_deepseek_preflight_limits_and_stream_usage_sse(tmp_path):
    items = [source("合成弹幕", 1000, 1)]
    with app_with_inputs(tmp_path, items) as client:
        headers = connect_session(client)
        project, body = prepare(client, headers)

        disabled = client.put(f"{API}/settings/llm", headers=headers, json={
            "provider": "openai_compatible",
            "base_url": "https://api.deepseek.com",
            "model": "deepseek-flash",
            "thinking_enabled": False,
            "api_key": SYNTHETIC_KEY,
        }).json()
        p1 = client.post(
            f"{API}/projects/{project}/analysis/preflight",
            headers=headers,
            json={
                "snapshot_id": body["snapshot_id"],
                "subtitle_version_id": body["subtitle_version_id"],
                "llm_config_version": disabled["version"],
            },
        ).json()
        assert p1["context_limit"] == 1_000_000
        assert p1["output_limit"] == 8_192
        assert p1["estimated_thinking_tokens"] == 0

        enabled_max = client.put(f"{API}/settings/llm", headers=headers, json={
            "provider": "openai_compatible",
            "base_url": "https://api.deepseek.com",
            "model": "deepseek-flash",
            "thinking_enabled": True,
            "reasoning_effort": "max",
        }).json()
        p2 = client.post(
            f"{API}/projects/{project}/analysis/preflight",
            headers=headers,
            json={
                "snapshot_id": body["snapshot_id"],
                "subtitle_version_id": body["subtitle_version_id"],
                "llm_config_version": enabled_max["version"],
            },
        ).json()
        assert p2["output_limit"] == 128_000
        assert p2["estimated_thinking_tokens"] > 0

    # Verify ChatCompletions streaming sends include_usage and captures trailing usage chunk
    frames = [
        {"choices": [{"index": 0, "delta": {"reasoning_content": "思考"}, "finish_reason": None}]},
        {"choices": [{"index": 0, "delta": {"content": '{"items":[]}'}, "finish_reason": None}]},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {
            "prompt_tokens": 321, "completion_tokens": 45, "total_tokens": 366,
            "completion_tokens_details": {"reasoning_tokens": 20},
        }},
    ]
    raw_sse = "".join(f"data: {json.dumps(f, ensure_ascii=False)}\n\n" for f in frames) + "data: [DONE]\n\n"
    captured_bodies = []
    seen_usages = []

    def ds_transport(request):
        captured_bodies.append(json.loads(request.content))
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=raw_sse.encode())

    async def run_ds():
        async with httpx.AsyncClient(transport=httpx.MockTransport(ds_transport)) as http:
            provider = ChatCompletions(http)
            cfg = ModelConfig(
                provider="openai_compatible", base_url="https://api.deepseek.com",
                model="deepseek-flash", version=1,
            )
            res = await provider.generate_tracked(
                cfg, SecretStr(SYNTHETIC_KEY), "classify", "inst", {"items": []},
                lambda *_: None, lambda *_: None, seen_usages.append,
            )
            assert res == {"items": []}

    asyncio.run(run_ds())
    assert captured_bodies[0]["stream_options"] == {"include_usage": True}
    assert "max_tokens" not in captured_bodies[0]
    exact = [u for u in seen_usages if not u.estimated]
    assert exact and exact[-1].input_tokens == 321 and exact[-1].output_tokens == 45
    assert exact[-1].reasoning_tokens == 20 and exact[-1].context_tokens == 366


def test_google_stream_usage_metadata_emits_sse_and_persists(tmp_path):
    def respond(request):
        if request.url.path == "/v1beta/models":
            entry = google_model(NEON)
            entry["inputTokenLimit"] = 1_048_576
            entry["outputTokenLimit"] = 65_536
            return httpx.Response(200, json={"models": [entry]})
        assert request.url.path.endswith(":streamGenerateContent")
        payload = json.loads(request.content)
        entries = json.loads(payload["contents"][0]["parts"][0]["text"])["items"]
        reply = json.dumps({
            "items": [{"id": row["id"], "category": "other", "evidence": "sufficient"} for row in entries]
        })
        frames = [
            {
                **google_frame({"text": "思考摘要", "thought": True}),
                "usageMetadata": {"promptTokenCount": 500, "thoughtsTokenCount": 40, "totalTokenCount": 540},
            },
            {
                **google_frame({"text": reply}, finish="STOP"),
                "usageMetadata": {
                    "promptTokenCount": 500, "candidatesTokenCount": 80,
                    "thoughtsTokenCount": 40, "totalTokenCount": 620,
                },
            },
            {
                "candidates": [],
                "usageMetadata": {
                    "promptTokenCount": 500, "candidatesTokenCount": 85,
                    "thoughtsTokenCount": 45, "totalTokenCount": 630,
                },
            },
        ]
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=google_sse(*frames))

    items = [source("合成弹幕", 1000, 1)]
    with app_with_inputs(tmp_path, items, google_ai_transport=httpx.MockTransport(respond)) as client:
        headers = connect_session(client)
        assert client.put(f"{API}/settings", headers=headers, json={
            "llm": google_config(NEON, "high", api_key=KEY),
        }).status_code == 200
        llm_version = client.get(SETTINGS).json()["version"]
        project, body = prepare(client, headers)
        task = classify(client, project, {**body, "llm_config_version": llm_version}, headers).json()["id"]
        final = wait_task(client, task, "succeeded")
        assert final["checkpoint"]["token_usage"]["input_tokens"] == 500
        assert final["checkpoint"]["token_usage"]["output_tokens"] == 130
        assert final["checkpoint"]["token_usage"]["reasoning_tokens"] == 45
        assert final["checkpoint"]["token_usage"]["context_tokens"] == 630

        events = client.get(f"{API}/tasks/{task}/events", params={"analysis_console": "true"})
        usages = _usage_events(events)
        assert len(usages) == 1
        assert usages[0]["input_tokens"] == 500 and usages[0]["output_tokens"] == 130
        assert usages[0]["context_tokens"] == 630 and usages[0]["estimated"] is False


def _prepare(client, headers, cues=None):
    project = create_project(client, headers)
    snapshot = download(client, project, headers).json()["id"]
    _wait_task(client, snapshot, "succeeded", timeout=30)
    if cues is None:
        cues = [(0, 3, "你已经知道了？"), (3, 5, "また後でね。")]
    chinese = upload_subtitle(client, project, headers, cues, "chinese.srt")
    foreign = upload_subtitle(
        client, project, headers, [(0, 3, "もう知っていたの？"), (3, 5, "また後でね。")], "foreign.srt"
    )
    return project, {
        "kind": "classify",
        "snapshot_id": snapshot,
        "subtitle_version_id": chinese,
        "foreign_subtitle_version_id": foreign,
        "llm_config_version": 0,
    }


def test_batched_2000_items_resumes_from_committed_batch_without_replaying_prior_batches(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "danmaku.application.tasks.service.resolve_model_limits",
        lambda _config: ModelLimits(input_token_limit=128_000, output_token_limit=10_800, source="known_model"),
    )

    class FlakyBatchModel(SyntheticModel):
        def __init__(self):
            self.batch_calls: list[list[str]] = []
            self.fail_on_call: int | None = 5

        async def generate(self, config, secret, operation, instructions, data):
            call_num = len(self.batch_calls) + 1
            self.batch_calls.append([entry["text"] for entry in data["items"]])
            if self.fail_on_call is not None and call_num == self.fail_on_call:
                raise ModelFailure("llm_timeout")
            return await super().generate(config, secret, operation, instructions, data)

    model = FlakyBatchModel()
    items = [source(f"合成弹幕 {i:04d}", 1000 + i * 20, i) for i in range(2000)]
    with app_with_inputs(tmp_path, items, duration_ms=100_000, model=model) as client:
        headers = connect_session(client)
        project, body = _prepare(client, headers)
        created = classify(client, project, {**body, "batch_mode": "auto"}, headers).json()
        task_id = created["id"]

        paused = _wait_task(client, task_id, "paused")
        total_batches = paused["checkpoint"]["total_batches"]
        assert total_batches >= 5
        assert paused["checkpoint"]["completed_batches"] == 4
        assert paused["checkpoint"]["in_flight_batch"] == 4
        first_round_calls = [list(c) for c in model.batch_calls]
        assert len(first_round_calls) == 5
        committed_count = sum(len(c) for c in first_round_calls[:4])
        assert paused["progress"]["done"] == committed_count

        # Unfinished batched run cannot be reviewed yet
        review_resp = client.get(f"{API}/projects/{project}/review", params={"run_id": task_id})
        assert review_resp.status_code == 409

        # Resume without failing: prior 4 batches must NOT be re-called
        model.fail_on_call = None
        resumed = client.post(
            f"{API}/tasks/{task_id}/resume",
            headers=headers,
            json={"expected_version": paused["version"]},
        )
        assert resumed.status_code == 202
        succeeded = _wait_task(client, task_id, "succeeded")
        assert succeeded["progress"]["done"] == 2000
        assert succeeded["checkpoint"]["completed_batches"] == total_batches
        assert succeeded["checkpoint"]["in_flight_batch"] is None

        all_called_texts = [t for batch in model.batch_calls[:4] + model.batch_calls[5:] for t in batch]
        assert len(all_called_texts) == 2000
        assert len(set(all_called_texts)) == 2000

        stored = results(client, project, task_id, limit=500)
        assert len(stored) == 2000
        assert len({row["id"] for row in stored}) == 2000


def test_batched_crash_recovery_in_flight_warning_and_stop_after_partial_batches(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "danmaku.application.tasks.service.resolve_model_limits",
        lambda _config: ModelLimits(input_token_limit=128_000, output_token_limit=4_000, source="known_model"),
    )
    batch1_done = Event()
    batch2_started = Event()
    release_batch2 = Event()

    class BlockingBatchModel(SyntheticModel):
        def __init__(self):
            self.calls = 0

        async def generate(self, config, secret, operation, instructions, data):
            self.calls += 1
            if self.calls == 2:
                batch2_started.set()
                await asyncio.to_thread(release_batch2.wait, 5)
            result = await super().generate(config, secret, operation, instructions, data)
            if self.calls == 1:
                batch1_done.set()
            return result

    model = BlockingBatchModel()
    items = [source(f"合成弹幕 {i:04d}", 1000 + i * 20, i) for i in range(400)]
    with app_with_inputs(tmp_path, items, duration_ms=100_000, model=model) as client:
        headers = connect_session(client)
        project, body = _prepare(client, headers)
        task_id = classify(client, project, {**body, "batch_mode": "auto"}, headers).json()["id"]
        assert batch2_started.wait(5)
        stopped = client.post(f"{API}/tasks/{task_id}/stop", headers=headers)
        assert stopped.status_code == 202
        release_batch2.set()
        final = wait_task(client, task_id, "failed")
        assert final["error"]["code"] == "analysis_stopped"
        assert client.get(f"{API}/projects/{project}/review", params={"run_id": task_id}).status_code == 409

    # Now test crash recovery when in_flight_batch is set in DB on startup
    with sqlite3.connect(tmp_path / "workbench.sqlite3") as db:
        task_row = db.execute("SELECT state, checkpoint FROM tasks WHERE id = ?", (task_id,)).fetchone()
        cp = json.loads(task_row[1])
        cp["completed_batches"] = 1
        cp["total_batches"] = 4
        cp["in_flight_batch"] = 1
        db.execute(
            "UPDATE tasks SET state = 'running', error = NULL, checkpoint = ? WHERE id = ?",
            (json.dumps(cp), task_id),
        )
    with app_with_inputs(tmp_path, items) as client:
        connect_session(client)
        recovered = client.get(f"{API}/tasks/{task_id}").json()
        assert recovered["state"] == "paused"
        assert "可能产生额外用量" in recovered["error"]["message"]
        assert "第 2/4 批" in recovered["error"]["message"]


def test_batched_subtitle_window_and_provider_concurrency_semaphore(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "danmaku.application.tasks.service.resolve_model_limits",
        lambda _config: ModelLimits(input_token_limit=128_000, output_token_limit=3_500, source="known_model"),
    )
    monkeypatch.setattr("danmaku.application.classification.token_budget.FULL_SUBTITLE_CUE_THRESHOLD", 5)

    seen_cues_per_batch = []

    class WindowCheckModel(SyntheticModel):
        async def generate(self, config, secret, operation, instructions, data):
            seen_cues_per_batch.append(len(data["chinese_subtitles"]))
            return await super().generate(config, secret, operation, instructions, data)

    items = [source(f"弹幕 {i}", i * 60_000, i) for i in range(120)]
    cues = [(i * 60, i * 60 + 2, f"台词 {i}") for i in range(120)]
    with app_with_inputs(tmp_path, items, duration_ms=8_000_000, model=WindowCheckModel()) as client:
        headers = connect_session(client)
        project, body = prepare(client, headers, cues=cues)
        task_id = classify(client, project, {**body, "batch_mode": "auto"}, headers).json()["id"]
        wait_task(client, task_id, "succeeded")
        assert len(seen_cues_per_batch) >= 2
        assert all(count < len(cues) for count in seen_cues_per_batch)

    # Provider concurrency semaphore caps concurrent requests to the same endpoint at 2
    lock = Lock()
    active = 0
    max_active = 0
    entered_three = Event()

    class ConcurrencyModel(SyntheticModel):
        async def generate(self, config, secret, operation, instructions, data):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
                if active >= 2:
                    entered_three.set()
            try:
                await asyncio.sleep(0.15)
                return await super().generate(config, secret, operation, instructions, data)
            finally:
                with lock:
                    active -= 1

    conc_dir = tmp_path / "concurrency"
    conc_dir.mkdir()
    with app_with_inputs(conc_dir, [source("合成", 1000, 1)], model=ConcurrencyModel()) as client:
        headers = connect_session(client)
        cfg = client.put(f"{API}/settings/llm", headers=headers, json={
            "provider": "openai_compatible", "base_url": ENDPOINT, "model": "custom-model", "api_key": SYNTHETIC_KEY,
        }).json()
        tasks = []
        for idx in range(3):
            p, b = prepare(client, headers)
            t = classify(client, p, {**b, "llm_config_version": cfg["version"]}, headers, key=f"c-{idx}").json()["id"]
            tasks.append(t)
        for t in tasks:
            wait_task(client, t, "succeeded")
        assert max_active <= 2


def test_sqlite_v34_v40_upgrade_to_v41_and_legacy_batches_isolation(tmp_path):
    # Create a current v41 DB first, then downgrade schema_version & drop new artifacts to simulate v40 with legacy analysis_batches row
    with app_with_inputs(tmp_path, [source("合成弹幕", 1000, 1)]) as client:
        headers = connect_session(client)
        project, body = prepare(client, headers)
        task_id = classify(client, project, body, headers).json()["id"]
        wait_task(client, task_id, "succeeded")

    db_path = tmp_path / "workbench.sqlite3"
    with sqlite3.connect(db_path) as db:
        db.execute(
            "INSERT INTO analysis_batches (run_id, \"index\", spec, summary, diagnostic) VALUES (?, 0, '{}', NULL, NULL)",
            (task_id,),
        )
        db.execute("DROP TABLE analysis_run_batches")
        cols = [row[1] for row in db.execute("PRAGMA table_info(analysis_console_logs)").fetchall()]
        assert "usage" in cols
        db.execute("ALTER TABLE analysis_console_logs DROP COLUMN usage")
        db.execute("UPDATE schema_version SET version = 40 WHERE id = 1")

    with app_with_inputs(tmp_path, [source("合成弹幕", 1000, 1)]) as client:
        headers = connect_session(client)
        # Existing v40 task with legacy analysis_batches row must remain cleanly readable and not treated as new batched run
        old_task = client.get(f"{API}/tasks/{task_id}").json()
        assert old_task["state"] == "succeeded"
        assert old_task["checkpoint"]["total_batches"] == 1
        assert client.get(f"{API}/projects/{project}/review", params={"run_id": task_id}).status_code == 200
        # Deleting project cleans up both legacy analysis_batches and new analysis_run_batches
        assert client.delete(f"{API}/projects/{project}", headers=headers).status_code == 204

    assert (tmp_path / "workbench.sqlite3.v40.bak").exists()
    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT version FROM schema_version").fetchone() == (SCHEMA_VERSION,)
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "analysis_run_batches" in tables


def test_chatgpt_preflight_input_tokens_fallback_and_usage(tmp_path):
    from danmaku.adapters.chatgpt_responses import ChatGPTResponses

    count_calls = []
    fail_count = False

    def respond(request):
        if request.url.path.endswith("/responses/input_tokens"):
            count_calls.append(json.loads(request.content))
            if fail_count:
                return httpx.Response(429, json={"error": {"message": "rate limit"}})
            return httpx.Response(200, json={"object": "response.input_tokens", "input_tokens": 321})
        if request.url.path.endswith("/responses"):
            sse_body = "".join(
                f"data: {json.dumps(event)}\n\n"
                for event in [
                    {"type": "response.output_text.delta", "delta": '{"results":[{"id":1,"decision":"keep"}]}'},
                    {
                        "type": "response.completed",
                        "response": {
                            "status": "completed",
                            "usage": {
                                "input_tokens": 321,
                                "output_tokens": 44,
                                "total_tokens": 365,
                                "output_tokens_details": {"reasoning_tokens": 9},
                            },
                        },
                    },
                ]
            )
            return httpx.Response(200, content=sse_body.encode("utf-8"), headers={"content-type": "text/event-stream"})
        raise AssertionError(f"Unexpected path {request.url.path}")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            adapter = ChatGPTResponses(client)
            cfg = ModelConfig(
                provider="chatgpt_subscription",
                base_url="https://chatgpt.com/backend-api/codex",
                model="gpt-5.4",
                version=1,
            )
            secret = SecretStr("synthetic-token")
            count = await adapter.count_input_tokens(cfg, secret, "classify", "sys", {"items": [{"id": 1, "text": "hello"}]})
            assert count is not None
            assert count.tokens == 321 and count.source == "provider_api"
            assert len(count_calls) == 1

            nonlocal fail_count
            fail_count = True
            fallback = await adapter.count_input_tokens(cfg, secret, "classify", "sys", {"items": [{"id": 1, "text": "hello"}]})
            assert fallback is None

            usages = []
            payload = await adapter.generate_tracked(
                cfg,
                secret,
                "classify",
                "sys",
                {"items": [{"id": 1, "text": "hello"}]},
                lambda *_: None,
                lambda *_: None,
                lambda u: usages.append(u),
            )
            assert payload == {"results": [{"id": 1, "decision": "keep"}]}
            assert len(usages) >= 2 and usages[0].estimated is True and usages[-1].estimated is False
            usage = usages[-1]
            assert usage.input_tokens == 321
            assert usage.output_tokens == 44
            assert usage.reasoning_tokens == 9
            assert usage.context_tokens == 365

    asyncio.run(run())


def test_forced_single_batch_preserves_atomic_failure_without_partial_results(tmp_path):
    class FailingModel(SyntheticModel):
        async def generate(self, config, secret, operation, instructions, data):
            raise ModelFailure("llm_timeout")

    items = [source(f"合成弹幕 {i}", 1000 + i * 50, i) for i in range(6)]
    with app_with_inputs(tmp_path, items, duration_ms=10_000, model=FailingModel()) as client:
        headers = connect_session(client)
        project, body = prepare(client, headers)
        created = classify(
            client, project, {**body, "batch_mode": "single", "force_single_batch": True}, headers
        ).json()
        task_id = created["id"]
        failed = wait_task(client, task_id, "failed")
        assert failed["checkpoint"]["total_batches"] == 1
        assert failed["checkpoint"]["completed_batches"] == 0
        assert failed["progress"]["done"] == 0
        assert results(client, project, task_id) == []
