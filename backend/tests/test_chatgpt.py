import asyncio
import hashlib
import json
import sqlite3
import ssl
import sys
from base64 import urlsafe_b64encode
from contextlib import closing
from threading import Event
from time import monotonic, sleep, time
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import urlopen

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import SecretStr

from danmaku.adapters.chatgpt_oauth import Authorization, ISSUER, RESOURCE, SCOPES, OAuth
from danmaku.adapters.chatgpt_responses import ChatGPTResponses
from danmaku.adapters.chatgpt_storage import WindowsTokenProtection
from danmaku.application.classification.console import ConsoleRun
from danmaku.application.classification.model import ModelFailure
from danmaku.application.sessions import LOCAL_OWNER_ID
from danmaku.domain.analysis import ModelConfig
from danmaku.domain.workbench import WorkbenchError
from test_analysis import RecordingModel, app_with_inputs, classify, prepare, source
from test_workbench import API, connect_session, open_client, wait_task

CHATGPT = API + "/settings/llm/chatgpt"


def wait_catalog(client, state="ready"):
    end = monotonic() + 4
    while monotonic() < end:
        catalog = client.get(CHATGPT + "/models").json()
        if catalog["state"] == state:
            return catalog
        sleep(0.01)
    raise AssertionError(f"Unexpected directory state {catalog}")


def wait_login(client, state="succeeded"):
    end = monotonic() + 4
    while monotonic() < end:
        status = client.get(CHATGPT + "/status").json()
        if status["login"] != "pending":
            assert status["login"] == state, status
            return status
        sleep(0.01)
    raise AssertionError(f"Login still pending: {status}")


def model(slug, visibility="list"):
    return {"slug": slug, "display_name": slug.upper(), "visibility": visibility}


def sse(*events):
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events)


def summary_event(kind, item="reasoning-a", index=0, **fields):
    return {
        "type": f"response.reasoning_summary_{kind}", "item_id": item, "summary_index": index, **fields,
    }


def test_browser_callback_uses_loopback_state_and_pkce(monkeypatch):
    captured = {}

    def browser(url):
        authorization = urlsplit(url)
        assert authorization.scheme == "https" and authorization.netloc == "auth.openai.com"
        query = {key: values[0] for key, values in parse_qs(authorization.query).items()}
        captured.update(query)
        redirect = urlsplit(query["redirect_uri"])
        assert redirect.hostname == "127.0.0.1" and redirect.path == "/auth/callback" and redirect.port
        callback = {"state": "wrong-state", "code": "synthetic-code", "client_id": "oaiapp_callback"}
        with pytest.raises(HTTPError) as error:
            urlopen(f"{redirect.geturl()}?{urlencode(callback)}", timeout=3)
        assert error.value.code == 400
        callback["state"] = query["state"]
        with urlopen(f"{redirect.geturl()}?{urlencode(callback)}", timeout=3) as response:
            assert response.status == 200 and response.headers["Cache-Control"] == "no-store"
        return True

    monkeypatch.setattr("webbrowser.open", browser)
    host = "urn:uuid:3af32ee3-89bc-43df-b5bf-1d91fca883fa"
    code, client_id, verifier, uri, nonce = asyncio.run(Authorization(None, host).run())
    assert code == "synthetic-code" and client_id == "oaiapp_callback"
    assert captured["client_id"] == "dynamic_agent_client" and captured["ext_agent_host_id"] == host
    assert captured["scope"] == SCOPES and captured["resource"] == RESOURCE
    assert uri == captured["redirect_uri"] and nonce == captured["nonce"]
    assert captured["code_challenge_method"] == "S256"
    digest = hashlib.sha256(verifier.encode()).digest()
    assert captured["code_challenge"] == urlsafe_b64encode(digest).decode().rstrip("=")


@pytest.fixture
def official(monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update(kid="synthetic-key", alg="RS256", use="sig")

    class Service:
        signed = []
        models = [
            model("gpt-6.1-terra"), model("gpt-6.2-sol"), model("gpt-6.1-sol"),
            model("gpt-6.2-astra"), model("gpt-99", "hidden"), model("new-model"),
        ]
        calls = []
        profile = 1
        ttl = 3600
        revoke_code = 200
        catalog_code = 200
        consent = True
        fail_refresh = False
        refresh_subject = None
        keys_status = 200
        output_error = None

        @staticmethod
        def identity(client, subject, nonce=None):
            claims = {"iss": ISSUER, "aud": client, "exp": time() + 100, "sub": subject}
            if nonce is not None:
                claims["nonce"] = nonce
            return jwt.encode(claims, key, algorithm="RS256", headers={"kid": "synthetic-key"})

        async def authorize(self, attempt):
            self.signed.append((attempt.client_id, attempt.host_id, attempt.consent))
            return "synthetic-code", attempt.client_id or f"oaiapp_test_{self.profile}", "synthetic-verifier", (
                "http://127.0.0.1:54321/auth/callback"
            ), "synthetic-nonce"

        async def handle(self, request):
            self.calls.append(request)
            if request.url.path == "/api/accounts/oauth/token":
                body = parse_qs(request.content.decode())
                assert body["resource"] == [RESOURCE]
                client = body["client_id"][0]
                if body["grant_type"] == ["refresh_token"]:
                    if self.fail_refresh:
                        return httpx.Response(400, json={"error": "invalid_grant"})
                    renewed = {
                        "access_token": f"synthetic-rotated-{client}", "refresh_token": "synthetic-replacement",
                        "token_type": "Bearer", "expires_in": 3600,
                    }
                    if self.refresh_subject:
                        renewed["id_token"] = self.identity(client, self.refresh_subject)
                    return httpx.Response(200, json=renewed)
                assert body["code_verifier"] == ["synthetic-verifier"]
                assert body["redirect_uri"] == ["http://127.0.0.1:54321/auth/callback"]
                token = self.identity(client, f"synthetic-subject-{client}", "synthetic-nonce")
                return httpx.Response(200, json={
                    "id_token": token, "access_token": f"synthetic-access-{client}",
                    "refresh_token": f"synthetic-refresh-{client}",
                    "token_type": "Bearer", "expires_in": self.ttl,
                    "scope": SCOPES if self.consent else "openid profile email",
                })
            if request.url.path == "/.well-known/jwks.json":
                return httpx.Response(self.keys_status, json={"keys": [jwk]})
            if request.url.path == "/.well-known/openid-configuration":
                return httpx.Response(200, json={"revocation_endpoint": ISSUER + "/api/accounts/oauth/revoke"})
            if request.url.path == "/api/accounts/oauth/revoke":
                assert parse_qs(request.content.decode())["token_type_hint"] == ["refresh_token"]
                return httpx.Response(self.revoke_code)
            if request.url.path == "/v1/models":
                assert request.headers["Authorization"].startswith("Bearer synthetic-")
                return httpx.Response(self.catalog_code, json={"models": self.models})
            assert request.url.path == "/v1/responses"
            if self.output_error:
                return httpx.Response(200, text=sse({
                    "type": "response.failed", "response": {"error": {"code": self.output_error}},
                }))
            rows = json.loads(json.loads(request.content)["input"][0]["content"])["items"]
            return httpx.Response(200, text=sse(
                summary_event("part.added", part={"type": "summary_text", "text": ""}),
                summary_event("text.delta", delta="**合成标题**\n\n合成正文"),
                summary_event("text.done", text="**合成标题**\n\n合成正文"),
                summary_event("part.done", part={"type": "summary_text", "text": "**合成标题**\n\n合成正文"}),
                {"type": "response.output_item.done", "item": {"id": "reasoning-a", "type": "reasoning"}},
                {"type": "response.output_text.delta", "delta": json.dumps({
                    "items": [{"id": row["id"], "category": "other", "evidence": "sufficient"} for row in rows],
                })},
                {"type": "response.completed", "response": {"status": "completed"}},
            ))

    service = Service()

    async def authorize(attempt):
        return await service.authorize(attempt)

    monkeypatch.setattr(Authorization, "run", authorize)
    if sys.platform != "win32":
        monkeypatch.setattr(WindowsTokenProtection, "seal", lambda _, value: value[::-1].hex())
        monkeypatch.setattr(WindowsTokenProtection, "open", lambda _, value: bytes.fromhex(value)[::-1])
    return service


def login(client, headers, **options):
    assert client.post(CHATGPT + "/login", headers=headers, json=options).status_code == 202
    return wait_login(client)


def test_oauth_certificate_failure_is_private_and_does_not_retry(tmp_path, official, caplog):
    calls = []

    async def fail_certificate(request):
        assert request.url.host == "auth.openai.com"
        body = parse_qs(request.content.decode())
        assert body["code"] == ["synthetic-code"]
        assert body["code_verifier"] == ["synthetic-verifier"]
        calls.append(request.method)
        error = ssl.SSLCertVerificationError("synthetic-exception-token")
        error.verify_code = 19
        error.verify_message = "synthetic-exception-token"
        try:
            raise error
        except ssl.SSLCertVerificationError:
            try:
                raise OSError("synthetic-proxy-password") from None
            except OSError as wrapped:
                raise httpx.ConnectError("synthetic-request-detail", request=request) from wrapped

    with caplog.at_level("DEBUG"), open_client(
        tmp_path, chatgpt_transport=httpx.MockTransport(fail_certificate),
    ) as client:
        headers = connect_session(client)
        assert client.post(CHATGPT + "/login", headers=headers, json={}).status_code == 202
        assert wait_login(client, "failed")["login_message"] == "暂时无法连接 ChatGPT 授权服务"

    assert calls == ["POST"]
    raw = (tmp_path / "logs/workbench.jsonl").read_text(encoding="utf-8")
    for secret in ("synthetic-code", "synthetic-verifier", "synthetic-exception-token",
                   "synthetic-proxy-password", "synthetic-request-detail", "/api/accounts/oauth/token"):
        assert secret not in raw + caplog.text
    records = [json.loads(line) for line in raw.splitlines()]
    failure, = [record for record in records if record["event"] == "certificate_verification_failed"]
    assert failure["target_host"] == "auth.openai.com"
    assert failure["tls_client"] == "chatgpt"
    assert failure["verify_code"] == 19
    assert failure["verify_reason"] == "self-signed certificate in certificate chain"
    assert failure["trust_source"] and failure["proxy_mode"] == failure["proxy_transport"] == "direct"
    assert {"issuer", "not_before", "not_after"}.isdisjoint(failure)
    assert any(r["event"] == "login_failed" and r["code"] == "chatgpt_unavailable" for r in records)


def test_oauth_settings_directory_restart_and_revocation(tmp_path, official):
    transport = httpx.MockTransport(official.handle)
    with open_client(tmp_path, chatgpt_transport=transport) as client:
        assert client.get(CHATGPT + "/status").status_code == 401
        headers = connect_session(client)
        assert client.post(CHATGPT + "/login", json={}).status_code == 403
        official.consent = False
        identity = login(client, headers)
        account = identity["active_account"]
        assert identity["accounts"][0]["connected"] and not identity["accounts"][0]["sharing"]
        assert client.get(CHATGPT + "/models").json()["state"] == "idle"
        official.consent = True
        subscribed = login(client, headers, account_id=account, consent=True)
        assert subscribed["first_use"]
        assert not client.post(CHATGPT + "/welcome", headers=headers).json()["first_use"]
        assert official.signed[1] == ("oaiapp_test_1", official.signed[0][1], True)
        catalog = wait_catalog(client)
        assert [entry["slug"] for entry in catalog["models"]] == [
            "gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.1-terra", "gpt-6.1-sol", "new-model",
        ]
        assert "none" not in catalog["models"][0]["efforts"] and "none" in catalog["models"][2]["efforts"]
        url = API + "/settings/llm"
        config = {
            "provider": "chatgpt_subscription", "base_url": None, "model": "gpt-6.2-sol",
            "chatgpt_account_id": account, "chatgpt_effort": "none", "thinking_enabled": False,
        }
        assert client.put(url, json=config, headers=headers).status_code == 422
        config.update(chatgpt_effort="high", thinking_enabled=True)
        assert client.put(url, json=config, headers=headers).json()["configured"]
        deepseek = {
            "provider": "openai_compatible", "base_url": "https://api.deepseek.com", "model": "deepseek-flash",
        }
        assert client.put(url, json=deepseek, headers=headers).status_code == 200
        assert client.get(CHATGPT + "/status").json()["accounts"][0]["connected"]
    with closing(sqlite3.connect(tmp_path / "workbench.sqlite3")) as db:
        stored = db.execute("SELECT data FROM chatgpt_settings").fetchone()[0]
    assert "synthetic-access" not in stored and "synthetic-refresh" not in stored

    official.models = [model("gpt-7"), model("gpt-6.2-sol")]
    with open_client(tmp_path, chatgpt_transport=transport) as client:
        headers = connect_session(client)
        assert client.get(url).json()["provider"] == "openai_compatible"
        assert [entry["slug"] for entry in wait_catalog(client)["models"]] == ["gpt-7", "gpt-6.2-sol"]
        official.catalog_code = 503
        assert client.post(CHATGPT + "/models", headers=headers).status_code == 202
        assert wait_catalog(client, "failed")["message"]
        official.revoke_code = 200
        logged_out = client.post(CHATGPT + "/logout", headers=headers, json={"account_id": account})
        assert logged_out.json()["revocation_confirmed"]
        assert not logged_out.json()["status"]["accounts"][0]["connected"]
        assert logged_out.json()["status"]["active_account"] == account
        assert client.get(CHATGPT + "/models").json()["state"] == "idle"
        assert not login(client, headers, account_id=account)["first_use"]
        assert official.signed[-1][:2] == ("oaiapp_test_1", official.signed[0][1])


def test_concurrent_refresh_reuses_rotated_token_and_pauses_if_revoked(tmp_path, official):
    with open_client(tmp_path, chatgpt_transport=httpx.MockTransport(official.handle)) as client:
        headers = connect_session(client)
        account = login(client, headers)["active_account"]
        wait_catalog(client)
        assert client.portal is not None
        service = client.app.state.chatgpt

        async def rotate():
            token = await service.access(LOCAL_OWNER_ID, account)
            return await asyncio.gather(*(
                service.access(LOCAL_OWNER_ID, account, rejected_token=token) for _ in range(3)
            ))

        tokens = client.portal.call(rotate)
        assert tokens == ["synthetic-rotated-oaiapp_test_1"] * 3
        assert len([call for call in official.calls if b"grant_type=refresh_token" in call.content]) == 1
        official.fail_refresh = True

        async def reject():
            return await service.access(LOCAL_OWNER_ID, account, rejected_token=tokens[0])

        with pytest.raises(WorkbenchError) as error:
            client.portal.call(reject)
        assert error.value.info.code == "chatgpt_reconnect"
        assert not client.get(CHATGPT + "/status").json()["accounts"][0]["connected"]


def test_token_rotation_recovers_after_a_temporary_jwks_failure(tmp_path, official):
    with open_client(tmp_path, chatgpt_transport=httpx.MockTransport(official.handle)) as client:
        account = login(client, connect_session(client))["active_account"]
        wait_catalog(client)
        assert client.portal is not None
        service = client.app.state.chatgpt

        async def refresh():
            return await service.access(LOCAL_OWNER_ID, account, rejected_token="synthetic-access-oaiapp_test_1")

        official.refresh_subject = "synthetic-subject-oaiapp_test_1"
        official.keys_status = 503
        with pytest.raises(WorkbenchError) as error:
            client.portal.call(refresh)
        assert error.value.info.retryable
        official.keys_status = 200
        assert client.portal.call(refresh) == "synthetic-rotated-oaiapp_test_1"
        assert len([call for call in official.calls if b"grant_type=refresh_token" in call.content]) == 1


def test_signed_identity_still_requires_matching_audience_and_nonce(official):
    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(official.handle)) as client:
            oauth = OAuth(client)
            token = official.identity("oaiapp_expected", "synthetic-subject", "synthetic-nonce")
            assert (await oauth.identity(token, "oaiapp_expected", "synthetic-nonce"))["sub"] == "synthetic-subject"
            for client_id, nonce in [("oaiapp_other", "synthetic-nonce"), ("oaiapp_expected", "wrong-nonce")]:
                with pytest.raises(WorkbenchError) as error:
                    await oauth.identity(token, client_id, nonce)
                assert error.value.info.code == "chatgpt_identity_invalid"

    asyncio.run(check())


def test_late_catalog_stays_bound_to_the_account_that_requested_it(tmp_path, official):
    started = Event()
    release = asyncio.Event()

    async def handle(request):
        if request.url.path == "/v1/models" and request.headers["authorization"].endswith("oaiapp_test_1"):
            if official.profile == 2:
                started.set()
                await release.wait()
            return httpx.Response(200, json={"models": [model("old-account-model")]})
        return await official.handle(request)

    with open_client(tmp_path, chatgpt_transport=httpx.MockTransport(handle)) as client:
        headers = connect_session(client)
        first = login(client, headers)["active_account"]
        wait_catalog(client)
        official.profile = 2
        loading = client.post(CHATGPT + "/models", headers=headers).json()
        assert loading["account_id"] == first and loading["state"] == "loading"
        assert started.wait(3)
        second = login(client, headers, new_registration=True)["active_account"]
        assert second != first
        latest = wait_catalog(client)
        assert latest["account_id"] == second and latest["models"][0]["slug"] == "gpt-6.2-sol"
        assert client.portal is not None

        async def finish_first():
            release.set()
            task = client.app.state.chatgpt.refreshes.get((LOCAL_OWNER_ID, first))
            if task:
                await task

        client.portal.call(finish_first)
        assert client.get(CHATGPT + "/models").json() == latest


def test_analysis_reuses_the_current_prompt_and_pins_chatgpt_account(tmp_path, official):
    class Baseline(RecordingModel):
        instructions = ""

        async def generate(self, config, secret, operation, instructions, data):
            self.instructions = instructions
            return await super().generate(config, secret, operation, instructions, data)

    baseline = Baseline()
    with app_with_inputs(tmp_path, [source("合成弹幕", 1000, 1)], model=baseline,
                         chatgpt_transport=httpx.MockTransport(official.handle)) as client:
        headers = connect_session(client)
        account = login(client, headers)["active_account"]
        wait_catalog(client)
        config = {
            "provider": "chatgpt_subscription", "model": "gpt-6.2-sol", "chatgpt_account_id": account,
            "chatgpt_effort": "high", "extra_requirements": "合成模型约束",
        }
        saved = client.put(API + "/settings/llm", json=config, headers=headers)
        assert saved.status_code == 200, saved.text
        compatible = client.put(API + "/settings/llm", json={
            "provider": "openai_compatible", "model": "synthetic-model",
            "base_url": "https://model.example.invalid", "api_key": "synthetic-api",
            "extra_requirements": config["extra_requirements"],
        }, headers=headers).json()
        project, body = prepare(client, headers)
        run = classify(client, project, {**body, "llm_config_version": compatible["version"]}, headers).json()["id"]
        wait_task(client, run, "succeeded")
        official.output_error = "subscription_sharing_usage_limit_exceeded"
        run = classify(client, project, {**body, "llm_config_version": saved.json()["version"]},
                       headers, key="chatgpt-analysis").json()["id"]
        paused = wait_task(client, run, "paused")
        assert paused["error"]["code"] == "chatgpt_usage_limit"
        official.profile = 2
        second = login(client, headers, new_registration=True)["active_account"]
        assert second != account
        wait_catalog(client)
        official.output_error = None
        retry = client.post(f"{API}/tasks/{run}/resume", headers=headers, json={"expected_version": paused["version"]})
        assert retry.status_code in (200, 202), retry.text
        wait_task(client, run, "succeeded")
        requests = [call for call in official.calls if call.url.path == "/v1/responses"]
        assert len(requests) == 2
        assert requests[-1].headers["Authorization"] == "Bearer synthetic-access-oaiapp_test_1"
        payload = json.loads(requests[-1].content)
        assert payload["store"] is False and payload["stream"] is True
        assert payload["reasoning"] == {"effort": "high", "summary": "auto"}
        assert payload["instructions"] == baseline.instructions
        assert json.loads(payload["input"][0]["content"]) == baseline.calls[0][2]
        replay = client.get(f"{API}/tasks/{run}/events", params={"analysis_console": "true", "after": "0"})
        frames = replay.text.split("\n\n")
        console = json.loads(next(frame for frame in frames if frame.startswith("event: analysis.console\n"))
                             .split("\ndata: ")[1])
        assert console["replace"] is True and console["reasoning"] == ""
        assert console["summaries"] == {"active": None, "parts": [{
            "item_id": "reasoning-a", "summary_index": 0, "title": "合成标题", "body": "合成正文", "done": True,
        }]}
        assert "event: analysis.console.end\ndata: {}" in frames


def test_chatgpt_summary_activity_uses_item_and_part_and_outlives_text_completion():
    first = "**First title**\n\nFirst body"
    events = [
        summary_event("part.added", part={"type": "summary_text", "text": ""}),
        summary_event("text.delta", delta="**First", sequence_number=1),
        summary_event("text.delta", delta=" title**\n\nFirst body", sequence_number=2),
        summary_event("text.delta", delta=" title**\n\nFirst body", sequence_number=2),
        summary_event("text.done", text=first),
        summary_event("part.done", part={"type": "summary_text", "text": first}),
        summary_event("text.delta", index=1, delta="Body only"),
        summary_event("text.delta", item="reasoning-b", delta="**Second title** Second body"),
        summary_event("text.done", text=first + " revised"),
        {"type": "response.output_item.done", "item": {"id": "reasoning-a", "type": "reasoning"}},
        {"type": "response.output_item.done", "item": {"id": "reasoning-b", "type": "reasoning"}},
        summary_event("text.delta", item="reasoning-b", index=1, delta="**Already ended**"),
        summary_event("text.delta", item="reasoning-c", delta="**Third title**"),
        {"type": "response.output_text.delta", "delta": '{"items":[]}'},
        summary_event("text.delta", item="reasoning-d", delta="**Too late**"),
        {"type": "response.completed", "response": {"status": "completed"}},
    ]
    console = ConsoleRun()
    updates = []

    def publish(event):
        before = console.position
        console.publish_summary(event)
        update = console.update(before)
        updates.append(None if update is None else update.summaries)

    async def run():
        transport = httpx.MockTransport(lambda _: httpx.Response(200, text=sse(*events)))
        async with httpx.AsyncClient(transport=transport) as client:
            config = ModelConfig(provider="chatgpt_subscription", model="example", base_url=None,
                                 chatgpt_effort="high", version=1)
            return await ChatGPTResponses(client).generate_summary_stream(
                config, SecretStr("synthetic-secret"), "classify", "synthetic", {}, console.publish, publish,
            )

    assert asyncio.run(run()) == {"items": []}
    assert [None if snapshot is None else snapshot.active for snapshot in updates] == [
        None, None, ("reasoning-a", 0), None, ("reasoning-a", 0), None, ("reasoning-a", 0),
        ("reasoning-b", 0), ("reasoning-b", 0), None, None, None, ("reasoning-c", 0), None, None, None,
    ]
    assert updates[3] is None and updates[5] is None
    assert updates[4].parts[0].done and updates[4].parts[0].body == "First body"
    assert updates[6].parts[1].title is None and updates[6].parts[1].body == "Body only"
    assert updates[7].parts[-1].body == "Second body"
    assert updates[10].active is None
    assert updates[13].active is None
    replay = console.update(None)
    assert replay.replace and replay.summaries.active is None and replay.output == '{"items":[]}'


@pytest.mark.parametrize("terminal", ["completed", "interrupted", "failed", "cancelled"])
def test_chatgpt_summary_stops_when_the_request_ends(terminal):
    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield sse(summary_event("text.delta", delta="**Held title**")).encode()
            if terminal == "cancelled":
                await asyncio.Future()
            if terminal == "completed":
                yield sse({"type": "response.completed", "response": {"status": "completed"}}).encode()
            if terminal == "failed":
                yield sse({"type": "response.failed", "response": {"error": {}}}).encode()

    async def run():
        console = ConsoleRun()
        started = asyncio.Event()

        def publish(event):
            console.publish_summary(event)
            if event is not None:
                assert console.update(None).summaries.active == ("reasoning-a", 0)
                started.set()

        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=Stream()))) as client:
            config = ModelConfig(provider="chatgpt_subscription", model="example", base_url=None, version=1)
            task = asyncio.create_task(ChatGPTResponses(client).generate_summary_stream(
                config, SecretStr("synthetic-secret"), "classify", "synthetic", {}, console.publish, publish,
            ))
            await asyncio.wait_for(started.wait(), timeout=1)
            if terminal == "cancelled":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                with pytest.raises(ModelFailure):
                    await task
            assert console.update(None).summaries.active is None

    asyncio.run(run())


def configure_analysis(client, headers):
    account = login(client, headers)["active_account"]
    wait_catalog(client)
    saved = client.put(API + "/settings/llm", headers=headers, json={
        "provider": "chatgpt_subscription", "model": "gpt-6.2-sol", "chatgpt_account_id": account,
        "chatgpt_effort": "high",
    })
    assert saved.status_code == 200, saved.text
    project, body = prepare(client, headers)
    return project, {**body, "llm_config_version": saved.json()["version"]}


@pytest.mark.parametrize(("replies", "state", "code"), [
    (("summary", "auth", "success"), "succeeded", None),
    (("auth", "summary", "success"), "succeeded", None),
    (("summary", "auth", "summary"), "failed", "llm_request_rejected"),
    (("auth", "summary", "auth"), "paused", "chatgpt_token_rejected"),
])
def test_chatgpt_analysis_bounds_both_request_replays(tmp_path, official, replies, state, code):
    requests = []
    summary_rejected = replies.index("summary")
    auth_rejected = replies.index("auth")

    async def respond(request):
        if request.url.path != "/v1/responses":
            return await official.handle(request)
        index = len(requests)
        requests.append(request)
        if replies[index] == "summary":
            status = 400 if index == 0 else 422
            return httpx.Response(status, json={"error": {
                "param": "reasoning.summary", "code": "unsupported_parameter",
            }})
        if replies[index] == "auth":
            return httpx.Response(401)
        return await official.handle(request)

    with app_with_inputs(tmp_path, [source("合成弹幕", 1000, 0)],
                         chatgpt_transport=httpx.MockTransport(respond)) as client:
        headers = connect_session(client)
        project, body = configure_analysis(client, headers)
        run = classify(client, project, body, headers).json()["id"]
        final = wait_task(client, run, state)
        assert len(requests) == 3
        assert len([call for call in official.calls if b"grant_type=refresh_token" in call.content]) == 1
        assert final["next_attempt_at"] is None
        if code is None:
            assert final["error"] is None
        else:
            assert final["error"]["code"] == code and not final["error"]["retryable"]
            assert ("HTTP 401" if state == "paused" else "HTTP 422") in final["error"]["message"]
        for index, request in enumerate(requests):
            reasoning = json.loads(request.content)["reasoning"]
            expected = {"effort": "high", "summary": "auto"} if index <= summary_rejected else {"effort": "high"}
            assert reasoning == expected
            token = "access" if index <= auth_rejected else "rotated"
            assert request.headers["Authorization"] == f"Bearer synthetic-{token}-oaiapp_test_1"


@pytest.mark.parametrize(("fault", "code", "diagnostic"), [
    ("rate_limit", "chatgpt_temporary", "HTTP 429"),
    ("unavailable", "chatgpt_temporary", "HTTP 503"),
    ("unreadable", "chatgpt_temporary", "HTTP 503"),
    ("network", "llm_network", "ConnectError"),
    ("timeout", "llm_connect_timeout", "ConnectTimeout"),
    ("stream", "llm_request_rejected", "SSE 流内错误"),
])
def test_chatgpt_failure_ends_analysis_and_manual_restart_creates_new_run(tmp_path, official, fault, code, diagnostic):
    requests = []
    secret = "synthetic-access-oaiapp_test_1"
    text = "合成弹幕"

    class Unreadable(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"error":'
            raise httpx.ReadError("synthetic stream failure")

    async def respond(request):
        if request.url.path != "/v1/responses":
            return await official.handle(request)
        requests.append(request)
        if len(requests) > 1:
            return await official.handle(request)
        error = {"code": "synthetic_error", "type": "synthetic_type", "param": "reasoning.summary",
                 "message": f"Upstream diagnostic for {secret} and {text}"}
        headers = {"x-request-id": "req_synthetic"}
        if fault == "rate_limit":
            return httpx.Response(429, json={"error": error}, headers={**headers, "Retry-After": "17"})
        if fault == "unavailable":
            return httpx.Response(503, json={"error": error}, headers=headers)
        if fault == "unreadable":
            return httpx.Response(503, stream=Unreadable(), headers=headers)
        if fault == "network":
            raise httpx.ConnectError("synthetic connection error")
        if fault == "timeout":
            raise httpx.ConnectTimeout("synthetic timeout")
        return httpx.Response(200, headers=headers, text=sse(
            {"type": "response.output_text.delta", "delta": "partial"},
            {"type": "error", "status": 401, "error": error},
        ))

    with app_with_inputs(tmp_path, [source(text, 1000, 0)], chatgpt_transport=httpx.MockTransport(respond)) as client:
        headers = connect_session(client)
        project, body = configure_analysis(client, headers)
        run = classify(client, project, body, headers).json()["id"]
        failed = wait_task(client, run, "failed")
        assert failed["error"]["code"] == code and not failed["error"]["retryable"]
        assert failed["next_attempt_at"] is None and len(requests) == 1
        message = failed["error"]["message"]
        assert diagnostic in message and secret not in message and text not in message
        if fault in {"rate_limit", "unavailable", "stream"}:
            assert "code=synthetic_error" in message and "param=reasoning.summary" in message
            assert "type=synthetic_type" in message
            assert "Upstream diagnostic" in message and "Request ID req_synthetic" in message
        if fault == "stream":
            assert "HTTP 200" in message and "HTTP 401" not in message
        elif fault in {"network", "timeout"}:
            assert "HTTP " not in message
        fresh = classify(client, project, body, headers, key="manual-restart").json()["id"]
        assert fresh != run
        wait_task(client, fresh, "succeeded")
        assert len(requests) == 2
        assert not any(b"grant_type=refresh_token" in call.content for call in official.calls)


@pytest.mark.parametrize(("events", "code"), [
    ([{"type": "response.output_text.delta", "delta": "{\"items\":[]}"}], "llm_connection_interrupted"),
    ([{"type": "response.incomplete", "response": {
        "incomplete_details": {"reason": "max_output_tokens"},
    }}], "llm_context_limit"),
    ([{"type": "response.failed", "response": {"error": {
        "code": "subscription_sharing_user_not_eligible", "message": "synthetic-secret",
    }}}], "chatgpt_ineligible"),
])
def test_rejects_terminal_errors_and_truncated_responses(events, code):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _: httpx.Response(200, text=sse(*events)),
        )) as client:
            model_config = ModelConfig(provider="chatgpt_subscription", model="example", base_url=None, version=1)
            with pytest.raises(ModelFailure) as error:
                await ChatGPTResponses(client).generate(model_config, SecretStr("synthetic-secret"), "classify",
                                                        "合成提示", {"items": []})
            assert error.value.code == code
            assert error.value.http_status == 200
            assert "SSE 流内错误" in error.value.detail
            assert "synthetic-secret" not in error.value.detail

    asyncio.run(run())


def test_chatgpt_process_operation_validates_and_rejects_bad_results(tmp_path, official):
    mode = "good"

    async def respond(request):
        if request.url.path != "/v1/responses":
            return await official.handle(request)
        if mode == "bad":
            text = json.dumps({"items": [{"id": "d1", "decision": "keep", "labels": ["x"]}]})
        elif mode == "truncated":
            return httpx.Response(200, text=sse(
                {"type": "response.output_text.delta", "delta": '{"items":[]'},
                {"type": "response.incomplete", "response": {"incomplete_details": {"reason": "max_output_tokens"}}},
            ))
        else:
            text = json.dumps({"items": [{"id": "d1", "decision": "review", "reason": "疑似广告"}]})
        return httpx.Response(200, text=sse(
            {"type": "response.output_text.delta", "delta": text},
            {"type": "response.completed", "response": {"status": "completed"}},
        ))

    with app_with_inputs(tmp_path, [source("推广弹幕", 1000, 0)],
                         chatgpt_transport=httpx.MockTransport(respond)) as client:
        headers = connect_session(client)
        project, body = configure_analysis(client, headers)
        preset = client.post(f"{API}/presets", headers=headers, json={
            "format_version": 1, "name": "ChatGPT 筛选", "operations": ["filter"],
            "subtitle_policy": "none", "instructions": "筛选推广",
        }).json()
        cmd = {
            "kind": "classify", "snapshot_id": body["snapshot_id"],
            "llm_config_version": body["llm_config_version"], "preset_id": preset["id"],
        }

        good = classify(client, project, cmd, headers, key="cgpt-good").json()["id"]
        wait_task(client, good, "succeeded")
        row = client.get(f"{API}/projects/{project}/runs/{good}/classifications").json()["items"][0]
        assert row["decision"] == "review" and row["diagnostic"] == "needs_review"

        for bad_mode, expected_code in [("bad", "llm_invalid_response"), ("truncated", "llm_context_limit")]:
            mode = bad_mode
            bad = classify(client, project, cmd, headers, key=f"cgpt-{bad_mode}").json()["id"]
            failed = wait_task(client, bad, "failed")
            assert failed["error"]["code"] == expected_code
            assert client.get(f"{API}/projects/{project}/runs/{bad}/classifications").json()["items"] == []
