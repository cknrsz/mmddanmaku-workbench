import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Event

import httpx
import pytest

from danmaku.adapters.credentials import MemoryCredentialStore
from danmaku.application.classification.console import ConsoleRun
from test_analysis import app_with_inputs, classify, prepare, results, source
from test_workbench import API, connect_session, open_client, wait_task


CATALOG = f"{API}/settings/llm/google-ai-studio/models"
SETTINGS = f"{API}/settings/llm"
KEY = "synthetic-google-key"
NEON = "gemini-4-neon"
GEMMA = "gemma-4-31b-it"
LITE = "gemini-2.5-flash-lite"
ALIAS = "gemini-flash-latest"


def model(model_id, *methods, thinking=True):
    return {"name": f"models/{model_id}", "displayName": model_id.upper(), "thinking": thinking,
            "supportedGenerationMethods": list(methods or ("generateContent",))}


def google_config(model_id, effort=None, **extra):
    return {"provider": "google_ai_studio", "model": model_id, "google_thinking": effort, **extra}


def frame(*parts, finish=None):
    candidate = {"content": {"role": "model", "parts": parts}}
    if finish is not None:
        candidate["finishReason"] = finish
    return {"candidates": [candidate]}


def sse(*frames):
    return "".join(f"data: {json.dumps(update, ensure_ascii=False)}\n\n" for update in frames).encode()


def output(request):
    assert request.method == "POST" and dict(request.url.params) == {"alt": "sse"}
    payload = json.loads(request.content)
    entries = json.loads(payload["contents"][0]["parts"][0]["text"])["items"]
    reply = {"items": [{"id": row["id"], "category": "translation", "evidence": "sufficient", "cue_ids": ["zh:c1"]}
                       for row in entries]}
    return payload, json.dumps(reply)


def consoles(response):
    assert response.status_code == 200
    return [json.loads(part.split("\ndata: ", 1)[1]) for part in response.text.split("\n\n")
            if part.startswith("event: analysis.console\n")]


def test_catalog_is_paginated_key_scoped_and_rechecked_by_both_settings_routes(tmp_path):
    calls = []
    other_key = "synthetic-replacement-key"
    forbidden_key = "synthetic-invalid-key"

    def respond(request):
        assert request.url.host == "generativelanguage.googleapis.com" and request.url.path == "/v1beta/models"
        key, page = request.headers["x-goog-api-key"], request.url.params.get("pageToken")
        assert request.method == "GET" and key not in str(request.url)
        calls.append((key, page))
        if key == forbidden_key:
            return httpx.Response(400, json={"error": {"message": forbidden_key,
                                                       "details": [{"reason": "API_KEY_INVALID"}]}})
        if key == other_key:
            return httpx.Response(200, json={"models": [model(GEMMA)]})
        assert key == KEY
        if not page:
            return httpx.Response(200, json={"models": [model(NEON), model(ALIAS), model(LITE),
                model("gemini-3.8-flash-tts"), model("gemini-4-live", "bidiGenerateContent"),
                model("gemini-3.1-pro-preview", "countTokens"), model("gemini-embedding-001", "embedContent"),
                model("gemini-2.0-flash-lite", thinking=False), {"name": "models/../bad"}], "nextPageToken": "second"})
        assert page == "second"
        return httpx.Response(200, json={"models": [model(GEMMA), model("gemma-4-26b-a4b-it"), model(NEON)]})

    with open_client(tmp_path, google_ai_transport=httpx.MockTransport(respond)) as client:
        headers = connect_session(client)
        assert client.post(CATALOG, json={"api_key": KEY}).status_code == 403
        assert client.post(CATALOG, headers=headers, json={}).json()["error"]["code"] == "llm_credential_missing"
        bad = client.post(CATALOG, headers=headers, json={"api_key": forbidden_key})
        assert bad.status_code == 422 and forbidden_key not in bad.text
        reply = client.post(CATALOG, headers=headers, json={"api_key": KEY})
        assert reply.status_code == 200 and reply.headers["cache-control"] == "no-store" and KEY not in reply.text
        listed = {entry["id"]: entry for entry in reply.json()["models"]}
        assert set(listed) == {NEON, ALIAS, LITE, GEMMA, "gemma-4-26b-a4b-it", "gemini-2.0-flash-lite"}
        assert listed[NEON] == {"id": NEON, "display_name": NEON.upper(), "thinking_mode": "required",
                                "efforts": ["low", "medium", "high", "xhigh"], "default_effort": "high"}
        assert listed[LITE]["thinking_mode"] == "optional" and listed[LITE]["default_effort"] == "off"
        assert listed[GEMMA]["efforts"] == ["default", "off", "high"]
        assert listed[ALIAS]["thinking_mode"] == "default"
        assert listed["gemini-2.0-flash-lite"]["thinking_mode"] == "none"
        assert calls[-2:] == [(KEY, None), (KEY, "second")]
        assert not client.get(SETTINGS).json()["google_key_configured"]

        invalid = client.put(f"{API}/settings", headers=headers, json={
            "llm": google_config(NEON, "off", api_key=KEY), "sending": {"rate_limit_seconds": 17},
        })
        assert invalid.status_code == 422 and invalid.json()["error"]["code"] == "google_thinking_invalid"
        assert client.get(f"{API}/settings").json()["sending"]["rate_limit_seconds"] != 17
        saved = client.put(f"{API}/settings", headers=headers, json={"llm": google_config(NEON, "xhigh", api_key=KEY)})
        assert saved.status_code == 200 and KEY not in saved.text
        saved = saved.json()["llm"]
        assert saved["configured"] and saved["google_key_configured"] and saved["google_thinking"] == "xhigh"
        assert client.post(CATALOG, headers=headers, json={}).json() == reply.json()

        preview = client.post(CATALOG, headers=headers, json={"api_key": other_key})
        assert [entry["id"] for entry in preview.json()["models"]] == [GEMMA]
        assert client.post(CATALOG, headers=headers, json={}).json() == reply.json()
        unavailable = client.put(SETTINGS, headers=headers, json=google_config(NEON, "xhigh", api_key=other_key))
        assert unavailable.status_code == 409 and unavailable.json()["error"]["code"] == "google_model_unavailable"
        assert client.get(SETTINGS).json() == saved
        replaced = client.put(SETTINGS, headers=headers, json=google_config(GEMMA, api_key=other_key))
        assert replaced.status_code == 200 and replaced.json()["google_thinking"] == "default"
        assert client.post(CATALOG, headers=headers, json={}).json() == preview.json()
        deleted = client.put(SETTINGS, headers=headers, json=google_config(GEMMA, remove_api_key=True))
        assert deleted.status_code == 200 and not deleted.json()["configured"]
        assert client.post(CATALOG, headers=headers, json={}).status_code == 409


@pytest.mark.parametrize(("model_id", "effort", "thinking", "thought_output"), [
    (NEON, "xhigh", {"includeThoughts": True, "thinkingLevel": "XHIGH"}, "summary"),
    (LITE, "off", {"thinkingBudget": 0}, None),
    (LITE, "medium", {"includeThoughts": True, "thinkingBudget": 4096}, "summary"),
    (ALIAS, "default", {"includeThoughts": True}, None),
    (GEMMA, "default", None, "full"),
    (GEMMA, "off", {"thinkingLevel": "MINIMAL"}, None),
    (GEMMA, "high", {"thinkingLevel": "HIGH"}, "full"),
])
def test_google_analysis_options_and_terminal_replay(tmp_path, model_id, effort, thinking, thought_output):
    thought = '**合成标题**\n\n{"items":[{"id":"thought-only"}]}'
    requests = []

    def respond(request):
        if request.method == "GET":
            return httpx.Response(200, json={"models": [model(model_id)]})
        assert request.url.path == f"/v1beta/models/{model_id}:streamGenerateContent"
        assert request.headers["x-goog-api-key"] == KEY
        payload, answer = output(request)
        requests.append(payload)
        part = {"thoughtSignature": "synthetic-signature"}
        if model_id != ALIAS:
            part.update(thought=True, text=thought)
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse(
            frame(part), frame({"text": answer[:10]}), frame({"text": answer[10:]}, finish="STOP"),
            {"usageMetadata": {"totalTokenCount": 3}},
        ))

    store = MemoryCredentialStore()
    items = [source("合成弹幕", 1000, 0)]
    with app_with_inputs(tmp_path, items, credential_store=store,
                         google_ai_transport=httpx.MockTransport(respond)) as client:
        headers = connect_session(client)
        config = google_config(model_id, effort, api_key=KEY, extra_requirements="合成额外要求")
        saved = client.put(SETTINGS, headers=headers, json=config)
        assert saved.status_code == 200, saved.text
        project, body = prepare(client, headers)
        run = classify(client, project, {**body, "llm_config_version": saved.json()["version"]}, headers).json()["id"]
        wait_task(client, run, "succeeded")
        assert [row["category"] for row in results(client, project, run)] == ["translation"]
    assert len(requests) == 1
    instructions = requests[0]["systemInstruction"]["parts"][0]["text"]
    generation = requests[0].get("generationConfig", {})
    assert generation.get("thinkingConfig") == thinking and "合成额外要求" in instructions
    if model_id == GEMMA:
        assert "responseMimeType" not in generation and "responseJsonSchema" not in generation
        assert "禁止 Markdown 代码围栏" in instructions
    else:
        assert generation["responseMimeType"] == "application/json"
        schema = generation["responseJsonSchema"]["properties"]["items"]["items"]
        assert set(schema["required"]) == {"id", "category", "evidence"}

    with app_with_inputs(tmp_path, items, credential_store=store) as client:
        connect_session(client)
        replay = client.get(f"{API}/tasks/{run}/events", params={"analysis_console": "true"})
        console = consoles(replay)[0]
        assert "synthetic-signature" not in replay.text
        assert "thought-only" not in console["output"] and json.loads(console["output"])["items"]
        if thought_output == "summary":
            assert console["reasoning"] == "" and console["summaries"]["active"] is None
            assert console["summaries"]["parts"][0]["title"] == "合成标题"
            assert console["summaries"]["parts"][0]["done"]
        elif thought_output == "full":
            assert console["reasoning"] == thought and "summaries" not in console
        else:
            assert console["reasoning"] == "" and "summaries" not in console


@pytest.mark.parametrize("model_id", [NEON, GEMMA])
def test_google_thought_reaches_terminal_before_answer(tmp_path, monkeypatch, model_id):
    observed, release = Event(), Event()
    update = ConsoleRun.update

    def observe(console, after):
        snapshot = update(console, after)
        if snapshot and (snapshot.reasoning or snapshot.summaries) and not snapshot.output:
            observed.set()
        return snapshot

    monkeypatch.setattr(ConsoleRun, "update", observe)

    class HeldStream(httpx.AsyncByteStream):
        def __init__(self, answer):
            self.answer = answer

        async def __aiter__(self):
            yield sse(frame({"text": "**合成思考**\n\n合成正文", "thought": True}))
            while not release.is_set():
                await asyncio.sleep(0.01)
            yield sse(frame({"text": self.answer}, finish="STOP"))

    def respond(request):
        if request.method == "GET":
            return httpx.Response(200, json={"models": [model(model_id)]})
        _, answer = output(request)
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=HeldStream(answer))

    with app_with_inputs(tmp_path, [source("合成弹幕", 1000, 0)],
                         google_ai_transport=httpx.MockTransport(respond)) as client:
        headers = connect_session(client)
        saved = client.put(SETTINGS, headers=headers, json=google_config(model_id, api_key=KEY)).json()
        project, body = prepare(client, headers)
        task = classify(client, project, {**body, "llm_config_version": saved["version"]}, headers).json()["id"]
        with ThreadPoolExecutor(max_workers=1) as pool:
            live = pool.submit(client.get, f"{API}/tasks/{task}/events", params={"analysis_console": "true"})
            showed_thought = observed.wait(3)
            release.set()
            updates = consoles(live.result(timeout=5))
        assert showed_thought and len(updates) >= 2
        assert updates[0]["output"] == "" and json.loads("".join(update["output"] for update in updates))["items"]
        wait_task(client, task, "succeeded")


@pytest.mark.parametrize(("fault", "error"), [
    ("invalid_json", "llm_invalid_response"), ("missing_ids", "llm_invalid_response"),
    ("truncated", "llm_invalid_response"), ("output_limit", "llm_context_limit"),
])
def test_gemma_bad_output_never_becomes_classifications_and_can_be_restarted(tmp_path, fault, error):
    attempts = 0

    def respond(request):
        nonlocal attempts
        if request.method == "GET":
            return httpx.Response(200, json={"models": [model(GEMMA)]})
        _, answer = output(request)
        attempts += 1
        finish = "STOP"
        if attempts == 1:
            if fault == "invalid_json":
                answer = "```json\n" + answer + "\n```"
            elif fault == "missing_ids":
                answer = '{"items":[]}'
            elif fault == "truncated":
                finish = None
            elif fault == "output_limit":
                finish = "MAX_TOKENS"
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse(
            frame({"thought": True, "text": '{"items":[]}'}), frame({"text": answer}, finish=finish),
        ))

    with app_with_inputs(tmp_path, [source("合成弹幕", 1000, 0)],
                         google_ai_transport=httpx.MockTransport(respond)) as client:
        headers = connect_session(client)
        saved = client.put(SETTINGS, headers=headers, json=google_config(GEMMA, api_key=KEY)).json()
        project, initial = prepare(client, headers)
        body = {**initial, "llm_config_version": saved["version"]}
        first = classify(client, project, body, headers).json()["id"]
        failed = wait_task(client, first, "failed")
        assert failed["error"]["code"] == error and failed["progress"]["done"] == 0 and attempts == 1
        assert results(client, project, first) == []
        assert client.get(f"{API}/projects/{project}/review", params={"run_id": first}).status_code == 409
        second = classify(client, project, body, headers, key="google-restart").json()["id"]
        wait_task(client, second, "succeeded")
        assert attempts == 2 and second != first
        assert [row["category"] for row in results(client, project, second)] == ["translation"]


def test_google_credential_pause_resumes_with_replacement_key_and_frozen_thinking(tmp_path):
    replacement = "synthetic-replacement"
    attempts = []

    def respond(request):
        if request.method == "GET":
            return httpx.Response(200, json={"models": [model(NEON)]})
        key = request.headers["x-goog-api-key"]
        payload, answer = output(request)
        attempts.append((key, payload["generationConfig"]["thinkingConfig"]))
        if key == KEY:
            return httpx.Response(400, json={"error": {"details": [{"reason": "API_KEY_INVALID"}]}})
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse(
            frame({"text": answer}, finish="STOP"),
        ))

    with app_with_inputs(tmp_path, [source("合成弹幕", 1000, 0)],
                         google_ai_transport=httpx.MockTransport(respond)) as client:
        headers = connect_session(client)
        saved = client.put(SETTINGS, headers=headers, json=google_config(NEON, "xhigh", api_key=KEY)).json()
        project, initial = prepare(client, headers)
        body = {**initial, "llm_config_version": saved["version"]}
        run = classify(client, project, body, headers).json()["id"]
        paused = wait_task(client, run, "paused")
        assert paused["error"]["code"] == "llm_credential_rejected" and results(client, project, run) == []
        rotated = client.put(SETTINGS, headers=headers, json=google_config(NEON, "medium", api_key=replacement))
        assert rotated.status_code == 200 and rotated.json()["google_thinking"] == "medium"
        resumed = client.post(f"{API}/tasks/{run}/resume", headers=headers, json={"expected_version": paused["version"]})
        assert resumed.status_code in (200, 202)
        wait_task(client, run, "succeeded")
        assert attempts == [(key, {"thinkingLevel": "XHIGH", "includeThoughts": True}) for key in (KEY, replacement)]


def test_catalog_validation_does_not_overwrite_concurrent_google_settings(tmp_path):
    verifying, release = Event(), Event()
    candidate = "synthetic-candidate"

    async def respond(request):
        if request.headers["x-goog-api-key"] == candidate:
            verifying.set()
            while not release.is_set():
                await asyncio.sleep(0.01)
        return httpx.Response(200, json={"models": [model(NEON)]})

    with open_client(tmp_path, google_ai_transport=httpx.MockTransport(respond)) as client:
        headers = connect_session(client)
        original = client.put(SETTINGS, headers=headers, json=google_config(NEON, "high", api_key=KEY))
        assert original.status_code == 200
        with ThreadPoolExecutor(max_workers=1) as pool:
            waiting = pool.submit(client.put, SETTINGS, headers=headers,
                                  json=google_config(NEON, "xhigh", api_key=candidate))
            try:
                assert verifying.wait(3)
                saved = client.put(SETTINGS, headers=headers,
                                   json=google_config(NEON, "high", extra_requirements="合成并发修改"))
            finally:
                release.set()
            stale = waiting.result(timeout=5)
        assert saved.status_code == 200
        assert stale.status_code == 409 and stale.json()["error"]["code"] == "google_settings_changed"
        assert client.get(SETTINGS).json() == saved.json()


def test_google_process_operation_uses_filter_schema_and_validates_failures(tmp_path):
    captured_schemas = []
    mode = "good"

    def respond(request):
        if request.method == "GET":
            return httpx.Response(200, json={"models": [model(NEON)]})
        payload = json.loads(request.content)
        captured_schemas.append(payload["generationConfig"]["responseJsonSchema"])
        if mode == "bad_extra":
            reply = {"items": [{"id": "d1", "decision": "keep", "suggested_text": "forbidden"}]}
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse(
                frame({"text": json.dumps(reply)}, finish="STOP"),
            ))
        if mode == "truncated":
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse(
                frame({"text": '{"items":[{"id":"d1"'}, finish="MAX_TOKENS"),
            ))
        if mode == "cred":
            return httpx.Response(401, json={"error": {"message": "bad key"}})
        reply = {"items": [{"id": "d1", "decision": "exclude", "reason": "广告"}]}
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse(
            frame({"text": json.dumps(reply)}, finish="STOP"),
        ))

    with app_with_inputs(tmp_path, [source("广告弹幕", 1000, 0)],
                         google_ai_transport=httpx.MockTransport(respond)) as client:
        headers = connect_session(client)
        saved = client.put(SETTINGS, headers=headers, json=google_config(NEON, "high", api_key=KEY)).json()
        project, initial = prepare(client, headers)
        preset = client.post(f"{API}/presets", headers=headers, json={
            "format_version": 1, "name": "Google 广告筛选", "operations": ["filter"],
            "subtitle_policy": "none", "instructions": "排除广告",
        }).json()
        body = {
            "kind": "classify", "snapshot_id": initial["snapshot_id"], "llm_config_version": saved["version"],
            "preset_id": preset["id"],
        }

        good = classify(client, project, body, headers, key="g-good").json()["id"]
        wait_task(client, good, "succeeded")
        assert results(client, project, good)[0]["decision"] == "exclude"
        schema_props = captured_schemas[0]["properties"]["items"]["items"]["properties"]
        assert "decision" in schema_props and "category" not in schema_props

        for fault_mode, expected_state, expected_code in [
            ("bad_extra", "failed", "llm_invalid_response"),
            ("truncated", "failed", "llm_context_limit"),
            ("cred", "paused", "llm_credential_rejected"),
        ]:
            mode = fault_mode
            tid = classify(client, project, body, headers, key=f"g-{fault_mode}").json()["id"]
            done = wait_task(client, tid, expected_state)
            assert done["error"]["code"] == expected_code
            assert results(client, project, tid) == []
