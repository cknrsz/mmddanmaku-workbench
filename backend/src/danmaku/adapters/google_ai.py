import asyncio
import json

import httpx
from pydantic import SecretStr

from danmaku.adapters.llm import MAX_ERROR_BYTES, MAX_RESPONSE_BYTES, _response_json, _stream_events, _transport_failure
from danmaku.application.classification.model import (
    ModelFailure, PublishSummary, PublishText, PublishUsage, ReasoningItemEnded, SummaryTextEvent, TokenCountResult,
)
from danmaku.diagnostics import protect, upstream
from danmaku.domain.analysis import ANALYSIS_TIMEOUT_SECONDS, Categories, FilterDecisions, ModelConfig, Operation
from danmaku.domain.google_ai import GOOGLE_API, GOOGLE_MODEL_ID, GoogleRequestOptions
from danmaku.domain.workbench import TokenUsage

_PROVIDER = "google_ai_studio"
_CATALOG_TIMEOUT = 15


def _classification_schema() -> dict:
    schema = Categories.model_json_schema()
    item = schema.pop("$defs")["CategoryResponse"]
    schema["properties"]["items"]["items"] = item
    return schema


def _filter_schema() -> dict:
    schema = FilterDecisions.model_json_schema()
    item = schema.pop("$defs")["FilterDecisionResponse"]
    schema["properties"]["items"]["items"] = item
    return schema


_CATEGORY_SCHEMA = _classification_schema()
_FILTER_SCHEMA = _filter_schema()


async def _read_limited(response: httpx.Response, limit: int) -> bytes:
    body = bytearray()
    async for chunk in response.aiter_bytes(chunk_size=8192):
        if len(body) + len(chunk) > limit:
            raise ModelFailure("llm_context_limit")
        body.extend(chunk)
    return bytes(body)


def _google_failure(status: int, envelope: object) -> ModelFailure:
    error = envelope.get("error") if isinstance(envelope, dict) else None
    error = error if isinstance(error, dict) else {}
    details = error.get("details")
    key_invalid = isinstance(details, list) and any(
        isinstance(entry, dict) and entry.get("reason") == "API_KEY_INVALID" for entry in details
    )
    if status in {401, 403} or key_invalid:
        code = "llm_credential_rejected"
    elif status == 404:
        code = "google_model_unavailable"
    elif status == 429:
        code = "llm_rate_limited"
    elif status == 408 or status >= 500:
        code = "llm_unavailable"
    elif status == 413:
        code = "llm_context_limit"
    else:
        code = "llm_request_rejected"
    return ModelFailure(code, http_status=status)


async def _check_status(response: httpx.Response) -> None:
    if response.is_success:
        return
    try:
        envelope = _response_json(await _read_limited(response, MAX_ERROR_BYTES))
    except ModelFailure:
        envelope = None
    raise _google_failure(response.status_code, envelope)


def _extract_google_usage(frame: dict) -> TokenUsage | None:
    meta = frame.get("usageMetadata")
    if not isinstance(meta, dict):
        return None
    prompt = meta.get("promptTokenCount")
    candidates = meta.get("candidatesTokenCount")
    thoughts = meta.get("thoughtsTokenCount")
    total = meta.get("totalTokenCount")
    if not any(type(value) is int for value in (prompt, candidates, thoughts, total)):
        return None
    has_out = type(candidates) is int or type(thoughts) is int
    out = (candidates if type(candidates) is int else 0) + (thoughts if type(thoughts) is int else 0)
    return TokenUsage(
        input_tokens=prompt if type(prompt) is int else None,
        output_tokens=out if has_out else None,
        reasoning_tokens=thoughts if type(thoughts) is int else None,
        context_tokens=total if type(total) is int else ((prompt + out) if type(prompt) is int and has_out else None),
        estimated=False,
    )


async def _decode_stream(
    response: httpx.Response, options: GoogleRequestOptions, publish: PublishText, publish_summary: PublishSummary,
    publish_usage: PublishUsage | None = None,
) -> object:
    output: list[str] = []
    summary_id = "gemini"
    summary_index = 0
    summary_open = False
    size = 0
    finished = False
    last_usage: TokenUsage | None = None
    try:
        async for event in _stream_events(response):
            frame = _response_json(event)
            if not isinstance(frame, dict):
                break
            feedback = frame.get("promptFeedback", {})
            if "error" in frame or feedback.get("blockReason"):
                break
            if (usage := _extract_google_usage(frame)) is not None and usage != last_usage:
                last_usage = usage
                if publish_usage is not None:
                    publish_usage(usage)
            candidates = frame.get("candidates", [])
            if candidates == []:
                continue  # Usage and other response metadata may arrive after STOP.
            if not isinstance(candidates, list) or len(candidates) != 1 or finished:
                break
            candidate = candidates[0]
            parts = candidate.get("content", {}).get("parts", [])
            if not isinstance(parts, list):
                break
            for part in parts:
                if not isinstance(part, dict) or part.keys() - {"text", "thought", "thoughtSignature"}:
                    raise ModelFailure("llm_invalid_response")
                thought = part.get("thought", False)
                value = part.get("text", "")
                if not isinstance(value, str) or type(thought) is not bool:
                    raise ModelFailure("llm_invalid_response")
                if not value:
                    continue
                size += len(value.encode("utf-8"))
                if size > MAX_RESPONSE_BYTES:
                    raise ModelFailure("llm_context_limit")
                if thought:
                    if options.thought_text == "summary":
                        publish_summary(SummaryTextEvent((summary_id, summary_index), "delta", value))
                        summary_open = True
                    elif options.thought_text == "full":
                        publish("reasoning", value)
                    continue
                if summary_open:
                    publish_summary(SummaryTextEvent((summary_id, summary_index), "done", None))
                    summary_index += 1
                    summary_open = False
                if not output:
                    publish_summary(None)
                publish("output", value)
                output.append(value)
            reason = candidate.get("finishReason")
            if reason == "MAX_TOKENS":
                raise ModelFailure("llm_context_limit")
            if reason not in {None, "FINISH_REASON_UNSPECIFIED", "STOP"}:
                break
            finished = reason == "STOP"
        else:
            if finished and output:
                if summary_open:
                    publish_summary(SummaryTextEvent((summary_id, summary_index), "done", None))
                publish_summary(ReasoningItemEnded(summary_id))
                return _response_json("".join(output).encode("utf-8"))
    except (AttributeError, TypeError, UnicodeError):
        pass
    raise ModelFailure("llm_invalid_response")


class GoogleAI:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    async def list_models(self, key: SecretStr) -> list[dict]:
        api_key = key.get_secret_value()
        models: list[dict] = []
        tokens: set[str] = set()
        params: dict[str, str] = {"pageSize": "100"}
        try:
            async with asyncio.timeout(_CATALOG_TIMEOUT):
                while True:
                    async with self.client.stream(
                        "GET", f"{GOOGLE_API}/models", params=params, headers={"x-goog-api-key": api_key},
                        follow_redirects=False, timeout=_CATALOG_TIMEOUT,
                    ) as response:
                        await _check_status(response)
                        page = _response_json(await _read_limited(response, MAX_RESPONSE_BYTES))
                    if not isinstance(page, dict):
                        raise ModelFailure("llm_invalid_response")
                    entries = page.get("models", [])
                    if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
                        raise ModelFailure("llm_invalid_response")
                    models.extend(entries)
                    token = page.get("nextPageToken")
                    if token is None or token == "":
                        return models
                    if not isinstance(token, str) or len(token) > 4096 or token in tokens or len(tokens) >= 100:
                        raise ModelFailure("llm_invalid_response")
                    tokens.add(token)
                    params["pageToken"] = token
        except (httpx.RequestError, TimeoutError) as exc:
            protect(exc, private=True)
            code = "llm_timeout" if isinstance(exc, (TimeoutError, httpx.TimeoutException)) else "llm_network"
            raise _transport_failure(exc, code) from None

    async def count_input_tokens(
        self, config: ModelConfig, secret: SecretStr | None, operation: Operation, instructions: str, data: dict,
    ) -> TokenCountResult | None:
        if secret is None or not GOOGLE_MODEL_ID.fullmatch(config.model):
            return None
        options = config.google_options
        if options is not None and not options.native_schema:
            instructions += "\n请只返回一个合法的 JSON 对象，禁止 Markdown 代码围栏、解释或其他前后缀。"
        body = {
            "generateContentRequest": {
                "model": f"models/{config.model}",
                "systemInstruction": {"parts": [{"text": instructions}]},
                "contents": [{"role": "user", "parts": [{"text": json.dumps(data, ensure_ascii=False)}]}],
            }
        }
        try:
            async with self.client.stream(
                "POST", f"{GOOGLE_API}/models/{config.model}:countTokens",
                headers={"x-goog-api-key": secret.get_secret_value()}, json=body, follow_redirects=False,
                timeout=httpx.Timeout(10, connect=5),
            ) as response:
                if not response.is_success:
                    return None
                payload = _response_json(await _read_limited(response, MAX_ERROR_BYTES))
                if isinstance(payload, dict) and type(payload.get("totalTokens")) is int:
                    return TokenCountResult(tokens=payload["totalTokens"], source="provider_api")
        except (httpx.RequestError, TimeoutError, ModelFailure) as exc:
            protect(exc, private=True)
        return None

    async def get_model_limits(self, key: SecretStr, model_id: str) -> tuple[int | None, int | None]:
        if not GOOGLE_MODEL_ID.fullmatch(model_id):
            return None, None
        try:
            async with self.client.stream(
                "GET", f"{GOOGLE_API}/models/{model_id}",
                headers={"x-goog-api-key": key.get_secret_value()}, follow_redirects=False,
                timeout=_CATALOG_TIMEOUT,
            ) as response:
                if not response.is_success:
                    return None, None
                payload = _response_json(await _read_limited(response, MAX_ERROR_BYTES))
                if isinstance(payload, dict):
                    inp = payload.get("inputTokenLimit")
                    out = payload.get("outputTokenLimit")
                    return (
                        inp if type(inp) is int and inp > 0 else None,
                        out if type(out) is int and out > 0 else None,
                    )
        except (httpx.RequestError, TimeoutError, ModelFailure) as exc:
            protect(exc, private=True)
        return None, None

    async def generate(
        self, config: ModelConfig, secret: SecretStr | None, operation: Operation, instructions: str, data: dict,
    ) -> object:
        return await self.generate_stream(config, secret, operation, instructions, data, lambda *_: None)

    async def generate_stream(
        self, config: ModelConfig, secret: SecretStr | None, operation: Operation, instructions: str,
        data: dict, publish: PublishText,
    ) -> object:
        return await self.generate_summary_stream(config, secret, operation, instructions, data, publish, lambda _: None)

    async def generate_summary_stream(
        self, config: ModelConfig, secret: SecretStr | None, operation: Operation, instructions: str,
        data: dict, publish: PublishText, publish_summary: PublishSummary,
    ) -> object:
        return await self.generate_tracked(
            config, secret, operation, instructions, data, publish, publish_summary, lambda _: None,
        )

    async def generate_tracked(
        self, config: ModelConfig, secret: SecretStr | None, operation: Operation, instructions: str,
        data: dict, publish: PublishText, publish_summary: PublishSummary, publish_usage: PublishUsage,
    ) -> object:
        assert secret is not None
        options = config.google_options
        if options is None or not GOOGLE_MODEL_ID.fullmatch(config.model):
            raise ModelFailure("google_model_unavailable")
        generation: dict = {}
        if options.native_schema:
            schema = _FILTER_SCHEMA if operation == "process" else _CATEGORY_SCHEMA
            generation.update(responseMimeType="application/json", responseJsonSchema=schema)
        else:
            instructions += "\n请只返回一个合法的 JSON 对象，禁止 Markdown 代码围栏、解释或其他前后缀。"
        thinking: dict = {}
        if options.thought_text == "summary":
            thinking["includeThoughts"] = True
        if options.thinking_level is not None:
            thinking["thinkingLevel"] = options.thinking_level
        if options.thinking_budget is not None:
            thinking["thinkingBudget"] = options.thinking_budget
        if thinking:
            generation["thinkingConfig"] = thinking
        body = {
            "systemInstruction": {"parts": [{"text": instructions}]},
            "contents": [{"role": "user", "parts": [{"text": json.dumps(data, ensure_ascii=False)}]}],
        }
        if generation:
            body["generationConfig"] = generation
        try:
            async with self.client.stream(
                "POST", f"{GOOGLE_API}/models/{config.model}:streamGenerateContent", params={"alt": "sse"},
                headers={"x-goog-api-key": secret.get_secret_value()}, json=body, follow_redirects=False,
                timeout=httpx.Timeout(ANALYSIS_TIMEOUT_SECONDS, connect=10),
            ) as response:
                try:
                    await _check_status(response)
                    if response.headers.get("content-type", "").split(";", 1)[0].strip() != "text/event-stream":
                        raise ModelFailure("llm_invalid_response", http_status=response.status_code)
                    return await _decode_stream(response, options, publish, publish_summary, publish_usage)
                except ModelFailure as exc:
                    if exc.http_status is None:
                        exc.http_status = response.status_code
                        exc.detail = "SSE 流内错误"
                    upstream(_PROVIDER, "analysis_stream", response, code=exc.code)
                    raise
        except httpx.RequestError as exc:
            protect(exc, private=True)
            if isinstance(exc, httpx.ConnectTimeout):
                code = "llm_connect_timeout"
            elif isinstance(exc, httpx.TimeoutException):
                code = "llm_timeout"
            elif isinstance(exc, httpx.ConnectError):
                code = "llm_network"
            else:
                code = "llm_connection_interrupted"
            raise _transport_failure(exc, code) from None
