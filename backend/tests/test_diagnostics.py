import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
from threading import Thread

from fastapi.testclient import TestClient
from starlette.responses import StreamingResponse
import httpx
from pydantic import SecretStr
import pytest

from danmaku.adapters.chatgpt_oauth import OAuth
from danmaku.adapters.llm import ChatCompletions
from danmaku.application.classification.model import ModelFailure
from danmaku.diagnostics import context, event, open_log, pywebview_logging, redact
from danmaku.desktop_window import _with_context
from danmaku.domain.analysis import ModelConfig
from danmaku.domain.workbench import WorkbenchError
from danmaku.main import create_app
from danmaku.persistence.database import Database
from test_workbench import API, ORIGIN, connect_session, connected_probe, create_project, download, open_client, wait_task


def records(root):
    directory = root / "logs"
    return [json.loads(line) for file in sorted(directory.glob("workbench.jsonl*"), reverse=True)
            for line in file.read_text(encoding="utf-8").splitlines()]


def test_exception_group_private_context_and_rotation(tmp_path, monkeypatch):
    monkeypatch.setenv("DANMAKU_LOG_MAX_BYTES", "4000")
    monkeypatch.setenv("DANMAKU_LOG_BACKUP_COUNT", "2")
    monkeypatch.setenv("DANMAKU_LOG_LEVEL", "DEBUG")
    sink = open_log(tmp_path)
    credential = "synthetic/credential@value"
    try:
        try:
            raise OSError(
                "connection refused synthetic%2fcredential%40value at "
                "https://example.invalid/callback?code=synthetic-code"
            )
        except OSError as exc:
            raise RuntimeError("connection failed; Authorization: Bearer other-test-key") from None
    except RuntimeError as error:
        group = ExceptionGroup("group", [error, ValueError("separate error")])
        with context(sink, secrets=[credential], task_id="synthetic-task"):
            event("test", "exception", logging.ERROR, error=group)
    sink.close()
    [entry] = records(tmp_path)
    branch = entry["exception"]["exceptions"][0]
    assert entry["task_id"] == "synthetic-task" and entry["level"] == "ERROR"
    assert branch["context_suppressed"] and branch["context"]["type"] == "builtins.OSError"
    assert branch["context"]["frames"][-1]["function"] == "test_exception_group_private_context_and_rotation"
    assert "connection refused" in branch["context"]["message"]
    rendered = json.dumps(entry)
    for value in (credential, "synthetic%2fcredential", "synthetic-code", "other-test-key"):
        assert value not in rendered
    assert redact("Cookie=SESSDATA%3Dmasked-value; subsequent-cookie=also-masked") == "Cookie=[redacted]"
    assert redact("API Key: synthetic-value\n  folded-value") == "API Key: [redacted]"
    assert redact('{"refresh_token":"secret-json-value","message":"other"}') == '{"refresh_token":[redacted]'

    sink = open_log(tmp_path)
    with context(sink):
        event("test", "restarted")
    assert [item["event"] for item in records(tmp_path)] == ["exception", "restarted"]

    def write(number):
        assert event("test", "concurrent", sink=sink, detail="z" * 400, batch=number)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(write, range(45)))
    sink.close()
    assert {item.name for item in (tmp_path / "logs").iterdir()} == {
        "workbench.jsonl", "workbench.jsonl.1", "workbench.jsonl.2",
    }
    assert 44 in {item["batch"] for item in records(tmp_path)}


def test_repeat_summary_and_write_recovery(tmp_path, capsys):
    (tmp_path / "logs").write_text("simulate unwritable output")
    sink = open_log(tmp_path)
    for _ in range(3):
        assert not event("test", "disk", sink=sink, repeat=True, detail="SESSDATA=secret-stderr")
    warning = capsys.readouterr().err
    assert warning.count("diagnostics unavailable") == 1
    assert "secret-stderr" not in warning
    (tmp_path / "logs").unlink()
    for _ in range(4):
        assert event("test", "disk", sink=sink, repeat=True, task_id="task-a")
    assert event("test", "disk", sink=sink, repeat=True, task_id="task-b")
    sink.close()
    assert [(row["task_id"], row.get("repeated")) for row in records(tmp_path)] == [
        ("task-a", None), ("task-b", None), ("task-a", 3),
    ]


def test_launcher_failure_reason_and_exception_details_are_preserved(tmp_path):
    sink = open_log(tmp_path)
    try:
        with context(sink):
            try:
                raise TypeError("synthetic cookie conversion failure")
            except TypeError as exc:
                event(
                    "launcher", "desktop_window_failed", logging.ERROR, error=exc,
                    reason="无法给桌面窗口设置访问凭据", timeout=20, renderer="edgechromium",
                )
    finally:
        sink.close()
    [entry] = records(tmp_path)
    assert entry["reason"] == "无法给桌面窗口设置访问凭据"
    assert entry["timeout"] == 20
    assert entry["renderer"] == "edgechromium"
    assert entry["exception"]["type"] == "builtins.TypeError"
    assert entry["exception"]["message"] == "synthetic cookie conversion failure"


def test_pywebview_errors_are_written_to_workbench_diagnostics(tmp_path):
    sink = open_log(tmp_path)
    try:
        with pywebview_logging(sink):
            try:
                raise RuntimeError("synthetic WebView2 initialization failure")
            except RuntimeError:
                logging.getLogger("pywebview").exception(
                    "WebView2 failed at https://example.invalid/callback?code=synthetic-secret"
                )
    finally:
        sink.close()
    [entry] = records(tmp_path)
    assert entry["component"] == "desktop" and entry["event"] == "pywebview"
    assert entry["exception"]["type"] == "builtins.RuntimeError"
    assert entry["exception"]["message"] == "synthetic WebView2 initialization failure"
    assert "synthetic-secret" not in json.dumps(entry)


def test_pywebview_worker_threads_inherit_diagnostic_context(tmp_path):
    sink = open_log(tmp_path)
    try:
        with context(sink):
            worker = _with_context(lambda: event(
                "launcher", "worker_failure", logging.ERROR,
                reason="synthetic worker failure", error=RuntimeError("worker detail"),
            ))
            thread = Thread(target=worker)
            thread.start()
            thread.join(5)
            assert not thread.is_alive()
    finally:
        sink.close()
    [entry] = records(tmp_path)
    assert entry["event"] == "worker_failure"
    assert entry["reason"] == "synthetic worker failure"
    assert entry["exception"]["message"] == "worker detail"


def test_http_validation_and_sse_keep_correlation_and_business_response(tmp_path):
    app = create_app(data_dir=tmp_path, connection_probe=connected_probe)

    @app.get("/synthetic-failure")
    async def failure():
        try:
            raise OSError("synthetic disk failure")
        except OSError as exc:
            raise RuntimeError("escaped error") from exc

    @app.get("/synthetic-stream")
    async def stream():
        async def events():
            yield "data: started\n\n"
            raise RuntimeError("stream failed")
        return StreamingResponse(events(), media_type="text/event-stream")

    with TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 5000), raise_server_exceptions=False) as client:
        headers = connect_session(client)
        invalid = client.post(API + "/projects", json={"target_bvid": "private-invalid-input"}, headers=headers)
        fault = client.get("/synthetic-failure?secret=unlogged-query")
        interrupted = client.get("/synthetic-stream")
    assert invalid.status_code == 422 and invalid.json()["error"]["code"] == "invalid_fields"
    assert fault.status_code == 500 and fault.text == "Internal Server Error"
    assert interrupted.status_code == 200
    entries = {row.get("request_id"): row for row in records(tmp_path)}
    assert entries[fault.headers["x-request-id"]]["exception"]["cause"]["message"] == "synthetic disk failure"
    assert entries[interrupted.headers["x-request-id"]]["status"] == 200
    assert entries[invalid.headers["x-request-id"]]["validation"]
    assert "private-invalid-input" not in json.dumps(entries)
    assert "unlogged-query" not in json.dumps(entries)


def test_browser_intake_validates_limits_redacts_and_acknowledges(tmp_path):
    path = API + "/diagnostics/browser"
    payload = {"events": [{
        "id": "a" * 32, "observed_at": 1_800_000_000, "capture": "network", "operation": "api",
        "error_type": "TypeError", "message": "SESSDATA%3Dsynthetic-browser-secret",
        "stack": "https://localhost/a.js?csrf=synthetic-query-secret",
        "request_id": "b" * 32, "status": 502,
    }]}
    with open_client(tmp_path) as client:
        assert client.post(path, json=payload, headers={"Origin": ORIGIN}).status_code == 401
        headers = connect_session(client)
        assert client.post(path, json=payload, headers={**headers, "Origin": "http://outside.invalid"}).status_code == 403
        assert client.post(path, json=payload, headers={**headers, "X-CSRF-Token": "wrong"}).status_code == 403
        assert client.post(path, json={"events": payload["events"] * 11}, headers=headers).status_code == 422
        assert client.post(path, content=b" " * (64 * 1024 + 1),
                           headers={**headers, "Content-Type": "application/json"}).status_code == 413
        assert client.post(path, json=payload, headers=headers).status_code == 204
        assert client.post(path, json=payload, headers=headers).status_code == 204
        for _ in range(27):
            response = client.post(path, json=payload, headers=headers)
        assert response.status_code == 429
    [row] = [item for item in records(tmp_path) if item["component"] == "browser"]
    assert row["request_id"] == "b" * 32 and row["status"] == 502
    assert "[redacted]" in row["message"] and "synthetic-browser-secret" not in json.dumps(row)
    assert "synthetic-query-secret" not in row["stack"]


def test_worker_logs_unexpected_batch_without_changing_task_error(tmp_path):
    async def fail(_batch):
        raise RuntimeError("synthetic worker failure API_KEY=unprinted-worker-key")

    with open_client(tmp_path, execute_batch=fail) as client:
        headers = connect_session(client)
        submission = download(client, create_project(client, headers), headers).json()
        failed = wait_task(client, submission["id"], "failed")
        assert failed["error"]["code"] == "batch_failed"
    [row] = [item for item in records(tmp_path) if item["event"] == "batch_exception"]
    assert row["task_id"] == submission["id"]
    assert row["exception"]["frames"][-1]["function"] == "fail"
    assert "unprinted-worker-key" not in json.dumps(row)


def test_oauth_rejected_status_and_database_startup_exception(tmp_path, monkeypatch):
    async def request_tokens():
        def refuse(_request):
            return httpx.Response(400, json={
                "error": "invalid_grant", "error_description": "private-oauth-refresh-token",
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as client:
            with pytest.raises(WorkbenchError, match="invalid_grant"):
                await OAuth(client).tokens("synthetic-client", refresh_token="private-oauth-refresh-token")

    sink = open_log(tmp_path)
    with context(sink):
        asyncio.run(request_tokens())
    sink.close()

    def db_error(_self):
        raise OSError("database open failed")

    monkeypatch.setattr(Database, "initialize", db_error)
    with pytest.raises(OSError, match="database open failed"):
        with open_client(tmp_path):
            pytest.fail("The failing application must not start")
    logged = records(tmp_path)
    assert any(item.get("upstream_code") == "invalid_grant" and item["status"] == 400 for item in logged)
    assert any(item["event"] == "lifespan_error" and item["exception"]["type"] == "builtins.OSError" for item in logged)
    assert "private-oauth-refresh-token" not in json.dumps(logged)


def test_provider_logs_allowlisted_error_fields_without_echoed_input(tmp_path):
    token = "synthetic/provider@credential"

    def refuse(_request):
        return httpx.Response(400, json={
            "error": {"type": "invalid_request", "code": "synthetic_code",
                      "message": "server rejected synthetic%2fprovider%40credential and private-danmaku",
                      "unknown": "opaque-private-response"},
        })

    async def call_provider():
        async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as client:
            config = ModelConfig(provider="openai_compatible", base_url="https://model.example.invalid/v1",
                                 model="synthetic", version=1)
            with pytest.raises(ModelFailure, match="llm_request_rejected"):
                await ChatCompletions(client).generate(
                    config, SecretStr(token), "classify", "synthetic instructions",
                    {"items": [{"text": "private-danmaku"}]},
                )

    sink = open_log(tmp_path)
    with context(sink):
        asyncio.run(call_provider())
    sink.close()
    [row] = records(tmp_path)
    assert row["status"] == 400 and row["response_type"] == "application/json"
    assert "synthetic_code" in row["detail"] and "server rejected" in row["detail"]
    assert "private-danmaku" not in json.dumps(row)
    assert "provider@credential" not in json.dumps(row) and "provider%40credential" not in json.dumps(row)
    assert "opaque-private-response" not in json.dumps(row)


def test_process_restart_retains_internal_launch_failures(tmp_path):
    env = {**os.environ, "DANMAKU_DATA_DIR": str(tmp_path), "DANMAKU_INTERNAL_MODE": "headless"}
    env.pop("DANMAKU_INTERNAL_WINDOW_TOKEN", None)
    args = [sys.executable, "-m", "danmaku"]
    for _ in range(2):
        result = subprocess.run(args, env=env, capture_output=True, timeout=10)
    assert result.returncode == 1
    entries = [item for item in records(tmp_path) if item["event"] == "startup_failed"]
    assert len(entries) == 2
