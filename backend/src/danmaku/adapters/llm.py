import json
import re
import socket
import ssl
from collections.abc import AsyncIterator

import httpx
from pydantic import SecretStr

from danmaku.application.classification.model import (
    ModelFailure, PublishSummary, PublishText, PublishUsage, TokenCountResult, estimate_tokens_local,
)
from danmaku.diagnostics import protect, redact, upstream
from danmaku.domain.analysis import ANALYSIS_TIMEOUT_SECONDS, ModelConfig, Operation
from danmaku.domain.workbench import TokenUsage

MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_ERROR_BYTES = 32 * 1024
MAX_STREAM_BYTES = 64 * 1024 * 1024


def _transport_failure(
    error: httpx.RequestError | TimeoutError, code: str, *, http_status: int | None = None,
) -> ModelFailure:
    pending: list[BaseException] = [error]
    seen: set[BaseException] = set()
    details: list[str] = []
    connect_codes = {
        ssl.SSLCertVerificationError: "llm_tls_certificate",
        ssl.SSLError: "llm_tls",
        socket.gaierror: "llm_dns",
        ConnectionRefusedError: "llm_connection_refused",
    }
    detected = set()
    while pending:
        cause = pending.pop()
        if cause in seen:
            continue
        seen.add(cause)
        detected.update(kind for kind in connect_codes if isinstance(cause, kind))
        if isinstance(cause, BaseExceptionGroup):
            pending.extend(reversed(cause.exceptions))
        if chained := (cause.__cause__ or cause.__context__):
            pending.append(chained)
        fields = [type(cause).__name__]
        for field in ("errno", "winerror", "verify_code"):
            value = getattr(cause, field, None)
            if type(value) is int:
                fields.append(f"{field}={value}")
        if isinstance(cause, ssl.SSLError) and cause.reason and re.fullmatch(r"[A-Z0-9_]+", cause.reason):
            fields.append(cause.reason)
        diagnostic = " ".join(fields)
        if diagnostic not in details:
            details.append(diagnostic)
    if isinstance(error, httpx.ConnectError):
        code = next((failure for kind, failure in connect_codes.items() if kind in detected), code)
    return ModelFailure(code, http_status=http_status, detail=" → ".join(details))


def _provider_error_detail(error: dict, sensitive: set[str]) -> str | None:
    if any(isinstance(value, str) and "\\" in value for value in error.values()):
        sensitive = sensitive.union(
            json.dumps(text, ensure_ascii=ascii_only)[1:-1]
            for text in tuple(sensitive) for ascii_only in (False, True)
        )
    details = []
    for field in ("code", "type", "param", "message"):
        value = error.get(field)
        if type(value) is int:
            value = str(value)
        if not isinstance(value, str):
            continue
        matches = sorted((text for text in sensitive if text and text in value), key=len, reverse=True)
        if matches:
            value = re.sub("|".join(map(re.escape, matches)), "［已隐藏］", value)
        value = redact(value, sensitive).encode("utf-8", errors="replace").decode("utf-8").strip()
        if value:
            details.append(f"{field}={value}")
    return "\n".join(details) or None


def _request_secrets(api_key: str, instructions: str, data: dict, serialized: str) -> set[str]:
    values = {api_key, instructions, serialized}
    values.update(line for line in instructions.splitlines() if line.strip())
    values.update(
        entry["text"] for entries in data.values() if isinstance(entries, list)
        for entry in entries if isinstance(entry, dict) and isinstance(entry.get("text"), str)
    )
    return values


def _response_json(body: bytes) -> object:
    try:
        return json.loads(body)
    except (ValueError, RecursionError):
        raise ModelFailure("llm_invalid_response") from None


def _extract_chat_usage(envelope: object) -> TokenUsage | None:
    if not isinstance(envelope, dict):
        return None
    usage = envelope.get("usage")
    if not isinstance(usage, dict):
        return None
    prompt = usage.get("prompt_tokens")
    completion = usage.get("completion_tokens")
    total = usage.get("total_tokens")
    details = usage.get("completion_tokens_details")
    reasoning = details.get("reasoning_tokens") if isinstance(details, dict) else None
    if not any(type(value) is int for value in (prompt, completion, total)):
        return None
    return TokenUsage(
        input_tokens=prompt if type(prompt) is int else None,
        output_tokens=completion if type(completion) is int else None,
        reasoning_tokens=reasoning if type(reasoning) is int else None,
        context_tokens=total if type(total) is int else (
            (prompt + completion) if type(prompt) is int and type(completion) is int else None
        ),
        estimated=False,
    )


def _decode(
    status: int, body: bytes, sensitive: set[str], publish: PublishText | None,
    publish_usage: PublishUsage | None = None,
) -> object:
    successful = 200 <= status < 300
    if successful:
        envelope = _response_json(body)
    else:
        try:
            envelope = json.loads(body)
        except (ValueError, RecursionError):
            envelope = None
    error = envelope.get("error") if isinstance(envelope, dict) else None
    if not successful or isinstance(error, dict):
        error = error if isinstance(error, dict) else {}
        message = error.get("message")
        message = message.lower() if isinstance(message, str) else ""
        code = "llm_request_rejected"
        if status in {401, 403}:
            code = "llm_credential_rejected"
        elif status == 429:
            code = "llm_rate_limited"
        elif status == 408 or status >= 500:
            code = "llm_unavailable"
        elif (status == 413 or error.get("code") in ("context_length_exceeded", "context_window_exceeded")
              or "maximum context length" in message or "maximum context window" in message):
            code = "llm_context_limit"
        detail = None
        if error and len(body) <= MAX_ERROR_BYTES:
            detail = _provider_error_detail(error, sensitive)
        raise ModelFailure(code, http_status=status, detail=detail)
    try:
        if publish_usage is not None and (usage := _extract_chat_usage(envelope)) is not None:
            publish_usage(usage)
        choice = envelope["choices"][0]
        message = choice.get("message")
        if publish is not None and isinstance(message, dict):
            for field, section in (("reasoning_content", "reasoning"), ("content", "output")):
                value = message.get(field)
                if isinstance(value, str):
                    publish(section, value.encode("utf-8", errors="replace").decode("utf-8"))
        if choice["finish_reason"] == "length":
            raise ModelFailure("llm_context_limit")
        if choice["finish_reason"] != "stop":
            raise ModelFailure("llm_invalid_response")
        if message.get("tool_calls") or message.get("function_call") or message.get("refusal"):
            raise ModelFailure("llm_invalid_response")
        content = message.get("content")
        if not isinstance(content, str):
            raise TypeError
        encoded = content.encode("utf-8")
        return _response_json(encoded)
    except (TypeError, AttributeError, IndexError, KeyError, UnicodeError):
        raise ModelFailure("llm_invalid_response") from None


async def _stream_events(response: httpx.Response) -> AsyncIterator[bytes]:
    """Decode SSE data fields with bounded line and response sizes."""
    pending = b""
    fields: list[bytes] = []
    size = 0
    event_size = 0
    async for chunk in response.aiter_bytes():
        size += len(chunk)
        if size > MAX_STREAM_BYTES:
            raise ModelFailure("llm_context_limit")
        *lines, pending = (pending + chunk).split(b"\n")
        for raw_line in lines:
            line = raw_line.removesuffix(b"\r")
            if not line:
                if fields:
                    yield b"\n".join(fields)
                    fields.clear()
                    event_size = 0
            elif line.startswith(b"data:"):
                field = line[5:].removeprefix(b" ")
                event_size += len(field) + 1
                if event_size > MAX_RESPONSE_BYTES:
                    raise ModelFailure("llm_context_limit")
                fields.append(field)
        if len(pending) > MAX_RESPONSE_BYTES:
            raise ModelFailure("llm_context_limit")


async def _decode_stream(
    response: httpx.Response, publish: PublishText, sensitive: set[str],
    publish_usage: PublishUsage | None = None,
) -> object:
    output: list[str] = []
    size = 0
    finished = False
    est_output = 0
    est_reasoning = 0
    last_emitted_est = 0
    saw_exact_usage = False
    try:
        async for event in _stream_events(response):
            if event == b"[DONE]":
                if not finished:
                    break
                return _response_json("".join(output).encode("utf-8"))
            frame = _response_json(event)
            error = frame.get("error") if isinstance(frame, dict) else None
            if isinstance(error, dict):
                detail = _provider_error_detail(error, sensitive) if len(event) <= MAX_ERROR_BYTES else None
                raise ModelFailure("llm_invalid_response", detail=detail)
            if publish_usage is not None and (usage := _extract_chat_usage(frame)) is not None:
                saw_exact_usage = True
                publish_usage(usage)
            choices = frame["choices"]
            if choices == []:
                continue
            if finished or len(choices) != 1:
                break
            choice = choices[0]
            delta = choice["delta"]
            for field, section in (("reasoning_content", "reasoning"), ("content", "output")):
                text = delta.get(field)
                if text is None or text == "":
                    continue
                if not isinstance(text, str):
                    raise TypeError
                size += len(text.encode("utf-8"))
                if size > MAX_RESPONSE_BYTES:
                    raise ModelFailure("llm_context_limit")
                publish(section, text)
                if section == "output":
                    output.append(text)
                    est_output += estimate_tokens_local(text)
                else:
                    est_reasoning += estimate_tokens_local(text)
                if publish_usage is not None and not saw_exact_usage:
                    total_est = est_output + est_reasoning
                    if total_est - last_emitted_est >= 8:
                        last_emitted_est = total_est
                        publish_usage(TokenUsage(
                            output_tokens=total_est,
                            reasoning_tokens=est_reasoning or None,
                            estimated=True,
                        ))
            if any(delta.get(field) for field in ("tool_calls", "function_call", "refusal")):
                break
            reason = choice.get("finish_reason")
            if reason == "length":
                raise ModelFailure("llm_context_limit")
            if reason not in (None, "stop"):
                break
            finished = reason == "stop"
    except (TypeError, AttributeError, IndexError, KeyError, UnicodeError):
        raise ModelFailure("llm_invalid_response") from None
    raise ModelFailure("llm_invalid_response")


class ChatCompletions:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    async def generate(
        self, config: ModelConfig, secret: SecretStr | None, operation: Operation,
        instructions: str, data: dict,
    ) -> object:
        return await self._generate(config, secret, instructions, data, None, None)

    async def generate_stream(
        self, config: ModelConfig, secret: SecretStr | None, operation: Operation,
        instructions: str, data: dict, publish: PublishText,
    ) -> object:
        return await self._generate(config, secret, instructions, data, publish, None)

    async def generate_tracked(
        self, config: ModelConfig, secret: SecretStr | None, operation: Operation,
        instructions: str, data: dict, publish: PublishText, publish_summary: PublishSummary,
        publish_usage: PublishUsage,
    ) -> object:
        return await self._generate(config, secret, instructions, data, publish, publish_usage)

    async def _generate(
        self, config: ModelConfig, secret: SecretStr | None, instructions: str, data: dict,
        publish: PublishText | None, publish_usage: PublishUsage | None,
    ) -> object:
        assert config.base_url is not None and secret is not None
        api_key = secret.get_secret_value()
        serialized = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        sensitive = _request_secrets(api_key, instructions, data, serialized)
        body = {
            "model": config.model,
            "messages": [
                {"role": "system", "content": instructions},
                {"role": "user", "content": serialized},
            ],
            "response_format": {"type": "json_object"},
        }
        if config.uses_deepseek_thinking:
            body["thinking"] = {"type": "enabled" if config.thinking_enabled else "disabled"}
            if config.thinking_enabled:
                body["reasoning_effort"] = config.reasoning_effort
            if publish is not None:
                body["stream"] = True
                body["stream_options"] = {"include_usage": True}
        status = None
        try:
            async with self.client.stream(
                "POST", f"{config.base_url}/chat/completions", follow_redirects=False,
                timeout=httpx.Timeout(ANALYSIS_TIMEOUT_SECONDS, connect=10),
                headers={"Authorization": f"Bearer {api_key}"},
                json=body,
            ) as response:
                status = response.status_code
                response_body = bytearray()
                successful = 200 <= status < 300
                if (successful and publish is not None and
                        response.headers.get("content-type", "").split(";", 1)[0].strip() == "text/event-stream"):
                    try:
                        return await _decode_stream(response, publish, sensitive, publish_usage)
                    except ModelFailure as exc:
                        exc.http_status = status
                        exc.detail = f"SSE 流内错误\n{exc.detail}" if exc.detail else "SSE 流内错误"
                        upstream("openai_compatible", "chat_stream", response, error=exc, detail=exc.detail,
                                 secrets=sensitive)
                        raise
                limit = MAX_RESPONSE_BYTES if successful else MAX_ERROR_BYTES
                try:
                    async for chunk in response.aiter_bytes(chunk_size=8192):
                        response_body.extend(chunk)
                        if len(response_body) > limit:
                            if successful:
                                raise ModelFailure("llm_context_limit", http_status=status)
                            response_body.clear()
                            break
                except httpx.RequestError as exc:
                    if successful:
                        raise
                    upstream("openai_compatible", "chat_body_read", response, error=exc, secrets=sensitive)
                try:
                    return _decode(status, bytes(response_body), sensitive, publish, publish_usage)
                except ModelFailure as exc:
                    exc.http_status = status
                    upstream("openai_compatible", "chat_completions", response, error=exc,
                             detail=exc.detail if not successful or len(response_body) <= MAX_ERROR_BYTES else None,
                             size=len(response_body) or None, secrets=sensitive)
                    raise
        except httpx.ConnectTimeout as exc:
            protect(exc, secrets=sensitive)
            raise _transport_failure(exc, "llm_connect_timeout", http_status=status) from None
        except httpx.ConnectError as exc:
            protect(exc, secrets=sensitive)
            raise _transport_failure(exc, "llm_network", http_status=status) from None
        except (TimeoutError, httpx.TimeoutException) as exc:
            protect(exc, secrets=sensitive)
            raise _transport_failure(exc, "llm_timeout", http_status=status) from None
        except (httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError) as exc:
            protect(exc, secrets=sensitive)
            raise _transport_failure(exc, "llm_connection_interrupted", http_status=status) from None
        except httpx.DecodingError as exc:
            protect(exc, private=True)
            raise ModelFailure("llm_invalid_response", http_status=status) from None
        except httpx.RequestError as exc:
            protect(exc, secrets=sensitive)
            raise _transport_failure(exc, "llm_network", http_status=status) from None
        except httpx.InvalidURL as exc:
            protect(exc, private=True)
            raise ModelFailure("llm_request_rejected") from None


class SyntheticModel:
    """Deterministic offline responses for exercising the workflow."""

    async def generate(
        self, config: ModelConfig, secret: SecretStr | None, operation: Operation,
        instructions: str, data: dict,
    ) -> object:
        cues = data.get("chinese_subtitles") or data.get("japanese_subtitles") or []
        if operation == "process":
            return {"items": [self._process(item, cues) for item in data["items"]]}
        return {"items": [self._classify(item, cues) for item in data["items"]]}

    async def count_input_tokens(
        self, config: ModelConfig, secret: SecretStr | None, operation: Operation,
        instructions: str, data: dict,
    ) -> TokenCountResult | None:
        serialized = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        return TokenCountResult(
            tokens=estimate_tokens_local(instructions) + estimate_tokens_local(serialized),
            source="local_estimate",
        )

    async def generate_stream(
        self, config: ModelConfig, secret: SecretStr | None, operation: Operation,
        instructions: str, data: dict, publish: PublishText,
    ) -> object:
        result = await self.generate(config, secret, operation, instructions, data)
        publish("output", json.dumps(result, ensure_ascii=False, indent=2))
        return result

    async def generate_tracked(
        self, config: ModelConfig, secret: SecretStr | None, operation: Operation,
        instructions: str, data: dict, publish: PublishText, publish_summary: PublishSummary,
        publish_usage: PublishUsage,
    ) -> object:
        result = await self.generate_stream(config, secret, operation, instructions, data, publish)
        serialized_in = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        serialized_out = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        inp = estimate_tokens_local(instructions) + estimate_tokens_local(serialized_in)
        out = estimate_tokens_local(serialized_out)
        publish_usage(TokenUsage(
            input_tokens=inp, output_tokens=out, reasoning_tokens=0, context_tokens=inp + out,
            estimated=False, input_source="local_estimate",
        ))
        return result

    @staticmethod
    def _process(item: dict, cues: list[dict]) -> dict:
        text = item["text"]
        if any(keyword in text for keyword in ("广告", "加群", "代充", "引流", "扫码")):
            return {"id": item["id"], "decision": "exclude", "reason": "合成规则识别为广告或引流"}
        if any(keyword in text for keyword in ("不确定", "疑似")):
            nearby = [cue for cue in cues if cue["start_ms"] - 3000 <= item["time_ms"] <= cue["end_ms"] + 3000]
            result: dict = {
                "id": item["id"], "decision": "review", "reason": "合成规则无法确定，建议人工核对",
            }
            if nearby:
                result["cue_ids"] = [nearby[0]["id"]]
            return result
        return {"id": item["id"], "decision": "keep"}

    @staticmethod
    def _classify(item: dict, cues: list[dict]) -> dict:
        nearby = [cue for cue in cues if cue["start_ms"] - 3000 <= item["time_ms"] <= cue["end_ms"] + 3000]
        text = item["text"].strip(" 。！？!?")
        match = next((cue for cue in nearby if text == cue["text"].strip(" 。！？!?")), None)
        return {
            "id": item["id"], "category": "translation" if match else "other",
            "reason": "与同期字幕一致" if match else "合成规则未找到一致的同期字幕",
            "cue_ids": [match["id"]] if match else [],
            "evidence": "sufficient",
        }
