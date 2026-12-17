import json
import re
from typing import Literal

import httpx
from pydantic import SecretStr

from danmaku.adapters.chatgpt_oauth import RESOURCE
from danmaku.adapters.llm import (
    MAX_ERROR_BYTES, MAX_RESPONSE_BYTES, _provider_error_detail, _request_secrets, _response_json, _stream_events,
    _transport_failure,
)
from danmaku.application.classification.model import (
    ModelFailure, PublishSummary, PublishText, PublishUsage, ReasoningItemEnded, SummaryKey, SummaryParameterRejected,
    SummaryTextEvent, TokenCountResult, estimate_tokens_local,
)
from danmaku.domain.analysis import ANALYSIS_TIMEOUT_SECONDS, ModelConfig, Operation
from danmaku.domain.workbench import TokenUsage
from danmaku.diagnostics import protect, redact, upstream as log_upstream


_ERRORS = {
    "subscription_sharing_usage_limit_exceeded": "chatgpt_usage_limit",
    "subscription_sharing_usage_unavailable": "chatgpt_temporary",
    "subscription_sharing_user_unavailable": "chatgpt_temporary",
    "subscription_sharing_user_not_eligible": "chatgpt_ineligible",
    "subscription_sharing_invalid_user": "chatgpt_reconnect",
    "subscription_sharing_unsupported_capability": "chatgpt_unsupported",
    "subscription_sharing_route_not_supported": "chatgpt_unsupported",
    "chatpass_v2_scope_not_authorized": "chatgpt_permission",
    "chatpass_v2_invalid_authorization_context": "chatgpt_permission",
    "context_length_exceeded": "llm_context_limit",
    "model_not_found": "chatgpt_model_unavailable",
}

_SUMMARY_EVENTS: dict[str, Literal["added", "delta", "done"]] = {
    "response.reasoning_summary_part.added": "added",
    "response.reasoning_summary_text.delta": "delta",
    "response.reasoning_summary_text.done": "done",
    "response.reasoning_summary_part.done": "done",
}


def _failure(
    response: httpx.Response, envelope: dict, sensitive: set[str], *, in_stream: bool = False,
    requested_summary: bool = False,
) -> ModelFailure:
    status = response.status_code
    upstream = envelope.get("code")
    code = _ERRORS.get(upstream) if isinstance(upstream, str) else None
    if code is None:
        if in_stream:
            code = "llm_request_rejected"
        elif status == 401:
            code = "chatgpt_token_rejected"
        elif status == 403:
            code = "chatgpt_permission"
        elif status == 413:
            code = "llm_context_limit"
        elif status in {408, 429} or status >= 500:
            code = "chatgpt_temporary"
        else:
            code = "llm_request_rejected"
    request_id = response.headers.get("x-request-id", "")
    detail = _provider_error_detail(envelope, sensitive)
    if re.fullmatch(r"req_[a-zA-Z0-9_-]{1,100}", request_id):
        redacted_id = redact(request_id, sensitive)
        if redacted_id == request_id:
            detail = f"{detail}\nRequest ID {request_id}" if detail else f"Request ID {request_id}"
    log_upstream("chatgpt", "responses", response,
                 code=upstream if isinstance(upstream, str) and upstream in _ERRORS else None, detail=detail)
    if requested_summary and not in_stream and status in (400, 422) and envelope.get("param") == "reasoning.summary":
        return SummaryParameterRejected(code, http_status=status, detail=detail)
    return ModelFailure(code, http_status=status, detail=detail)


async def _error_body(response: httpx.Response) -> dict:
    body = bytearray()
    async for chunk in response.aiter_bytes(chunk_size=8192):
        body.extend(chunk)
        if len(body) > MAX_ERROR_BYTES:
            return {}
    try:
        payload = _response_json(body)
    except ModelFailure:
        return {}
    return payload["error"] if isinstance(payload, dict) and isinstance(payload.get("error"), dict) else {}


def _extract_responses_usage(obj: object) -> TokenUsage | None:
    if not isinstance(obj, dict):
        return None
    usage = obj.get("usage")
    if not isinstance(usage, dict):
        return None
    inp = usage.get("input_tokens")
    out = usage.get("output_tokens")
    total = usage.get("total_tokens")
    details = usage.get("output_tokens_details")
    reasoning = details.get("reasoning_tokens") if isinstance(details, dict) else None
    if not any(type(value) is int for value in (inp, out, total)):
        return None
    return TokenUsage(
        input_tokens=inp if type(inp) is int else None,
        output_tokens=out if type(out) is int else None,
        reasoning_tokens=reasoning if type(reasoning) is int else None,
        context_tokens=total if type(total) is int else (
            (inp + out) if type(inp) is int and type(out) is int else None
        ),
        estimated=False,
    )


class ChatGPTResponses:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    async def count_input_tokens(
        self, config: ModelConfig, secret: SecretStr | None, operation: Operation, instructions: str, data: dict,
    ) -> TokenCountResult | None:
        if secret is None:
            return None
        access_token = secret.get_secret_value()
        serialized = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        body = {
            "model": config.model,
            "instructions": instructions,
            "input": [{"role": "user", "content": serialized}],
        }
        try:
            async with self.client.stream(
                "POST", RESOURCE + "/responses/input_tokens", json=body,
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=httpx.Timeout(10, connect=5),
            ) as response:
                if response.status_code == 401:
                    raise ModelFailure("chatgpt_token_rejected", http_status=401)
                if not response.is_success:
                    return None
                raw = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=8192):
                    raw.extend(chunk)
                    if len(raw) > MAX_ERROR_BYTES:
                        return None
                payload = _response_json(bytes(raw))
                if isinstance(payload, dict) and type(payload.get("input_tokens")) is int:
                    return TokenCountResult(tokens=payload["input_tokens"], source="provider_api")
        except (httpx.RequestError, TimeoutError):
            return None
        except ModelFailure as exc:
            if exc.code == "chatgpt_token_rejected":
                raise
            return None
        return None

    async def generate(
        self, config: ModelConfig, secret: SecretStr | None, operation: Operation, instructions: str, data: dict,
    ) -> object:
        return await self.generate_stream(config, secret, operation, instructions, data, lambda *_: None)

    async def generate_stream(
        self, config: ModelConfig, secret: SecretStr | None, operation: Operation, instructions: str, data: dict,
        publish: PublishText,
    ) -> object:
        return await self._generate(config, secret, instructions, data, publish, None, None)

    async def generate_summary_stream(
        self, config: ModelConfig, secret: SecretStr | None, operation: Operation, instructions: str, data: dict,
        publish: PublishText, publish_summary: PublishSummary,
    ) -> object:
        return await self._generate(config, secret, instructions, data, publish, publish_summary, None)

    async def generate_tracked(
        self, config: ModelConfig, secret: SecretStr | None, operation: Operation, instructions: str, data: dict,
        publish: PublishText, publish_summary: PublishSummary, publish_usage: PublishUsage,
    ) -> object:
        return await self._generate(config, secret, instructions, data, publish, publish_summary, publish_usage)

    async def _generate(
        self, config: ModelConfig, secret: SecretStr | None, instructions: str, data: dict,
        publish: PublishText, publish_summary: PublishSummary | None, publish_usage: PublishUsage | None,
    ) -> object:
        if secret is None:
            raise ModelFailure("chatgpt_reconnect")
        access_token = secret.get_secret_value()
        serialized = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        sensitive = _request_secrets(access_token, instructions, data, serialized)
        body = {
            "model": config.model, "instructions": instructions, "store": False, "stream": True,
            "input": [{"role": "user", "content": serialized}],
        }
        reasoning = {}
        if config.chatgpt_effort is not None:
            reasoning["effort"] = config.chatgpt_effort
            if publish_summary is not None and config.chatgpt_effort != "none":
                reasoning["summary"] = "auto"
            body["reasoning"] = reasoning
        status = None
        try:
            async with self.client.stream(
                "POST", RESOURCE + "/responses", json=body,
                headers={"Authorization": f"Bearer {access_token}", "Accept": "text/event-stream"},
                timeout=httpx.Timeout(ANALYSIS_TIMEOUT_SECONDS, connect=10),
            ) as response:
                status = response.status_code
                if not response.is_success:
                    try:
                        error = await _error_body(response)
                    except httpx.RequestError as exc:
                        log_upstream("chatgpt", "responses_error_body", response, error=exc, secrets=sensitive)
                        error = {}
                    raise _failure(response, error, sensitive, requested_summary="summary" in reasoning)
                try:
                    return await self._consume(response, publish, publish_summary, publish_usage, sensitive)
                except ModelFailure as exc:
                    exc.http_status = status
                    exc.detail = f"SSE 流内错误\n{exc.detail}" if exc.detail else "SSE 流内错误"
                    log_upstream("chatgpt", "responses_stream", response, error=exc, detail=exc.detail)
                    raise
                finally:
                    if publish_summary is not None:
                        publish_summary(None)
        except httpx.TimeoutException as error:
            protect(error, secrets=sensitive)
            kind = "llm_connect_timeout" if isinstance(error, httpx.ConnectTimeout) else "llm_timeout"
            raise _transport_failure(error, kind, http_status=status) from None
        except httpx.RequestError as error:
            protect(error, secrets=sensitive)
            raise _transport_failure(error, "llm_network", http_status=status) from None

    @staticmethod
    async def _consume(
        response: httpx.Response, publish: PublishText, publish_summary: PublishSummary | None,
        publish_usage: PublishUsage | None, sensitive: set[str],
    ) -> object:
        size = 0
        chunks: list[str] = []
        summary_sizes: dict[SummaryKey, int] = {}
        est_output_tokens = 0
        est_reasoning_tokens = 0
        last_emitted_est = 0
        async for payload in _stream_events(response):
            event = _response_json(payload)
            if not isinstance(event, dict):
                raise ModelFailure("llm_invalid_response")
            kind = event.get("type")
            if kind == "response.output_text.delta":
                delta = event.get("delta")
                if not isinstance(delta, str):
                    raise ModelFailure("llm_invalid_response")
                encoded = delta.encode("utf-8", errors="replace")
                size += len(encoded)
                if size > MAX_RESPONSE_BYTES:
                    raise ModelFailure("llm_context_limit")
                if not chunks and publish_summary is not None:
                    publish_summary(None)
                delta = encoded.decode()
                chunks.append(delta)
                publish("output", delta)
                if publish_usage is not None:
                    est_output_tokens += estimate_tokens_local(delta)
                    if est_output_tokens + est_reasoning_tokens - last_emitted_est >= 8:
                        last_emitted_est = est_output_tokens + est_reasoning_tokens
                        publish_usage(TokenUsage(
                            output_tokens=last_emitted_est,
                            reasoning_tokens=est_reasoning_tokens or None,
                            estimated=True,
                        ))
            elif isinstance(kind, str) and kind in _SUMMARY_EVENTS:
                summary_kind = _SUMMARY_EVENTS[kind]
                part = event.get("part")
                text = part.get("text") if isinstance(part, dict) else event.get("delta" if summary_kind == "delta" else "text")
                if summary_kind == "delta" and not isinstance(text, str):
                    raise ModelFailure("llm_invalid_response")
                encoded = text.encode("utf-8", errors="replace") if isinstance(text, str) else None
                item_id, index = event.get("item_id"), event.get("summary_index")
                if publish_summary is not None and isinstance(item_id, str) and item_id and type(index) is int and index >= 0:
                    key = (item_id, index)
                    if encoded is not None:
                        previous = summary_sizes.get(key, 0)
                        # Done events repeat the accumulated text, potentially with a correction.
                        current = previous + len(encoded) if summary_kind == "delta" else max(previous, len(encoded))
                        size += current - previous
                        if size > MAX_RESPONSE_BYTES:
                            raise ModelFailure("llm_context_limit")
                        summary_sizes[key] = current
                    sequence = event.get("sequence_number")
                    publish_summary(SummaryTextEvent(
                        key, summary_kind, encoded.decode() if encoded is not None else None,
                        sequence if type(sequence) is int else None,
                    ))
                    if publish_usage is not None and summary_kind == "delta" and encoded:
                        est_reasoning_tokens += estimate_tokens_local(encoded.decode())
                        if est_output_tokens + est_reasoning_tokens - last_emitted_est >= 8:
                            last_emitted_est = est_output_tokens + est_reasoning_tokens
                            publish_usage(TokenUsage(
                                output_tokens=last_emitted_est,
                                reasoning_tokens=est_reasoning_tokens,
                                estimated=True,
                            ))
                elif summary_kind == "delta" and encoded:
                    size += len(encoded)
                    if size > MAX_RESPONSE_BYTES:
                        raise ModelFailure("llm_context_limit")
                    publish("reasoning", encoded.decode())
                    if publish_usage is not None:
                        est_reasoning_tokens += estimate_tokens_local(encoded.decode())
                        if est_output_tokens + est_reasoning_tokens - last_emitted_est >= 8:
                            last_emitted_est = est_output_tokens + est_reasoning_tokens
                            publish_usage(TokenUsage(
                                output_tokens=last_emitted_est,
                                reasoning_tokens=est_reasoning_tokens,
                                estimated=True,
                            ))
            elif kind == "response.output_item.done" and publish_summary is not None:
                item = event.get("item")
                if isinstance(item, dict) and item.get("type") == "reasoning" and isinstance(item.get("id"), str):
                    publish_summary(ReasoningItemEnded(item["id"]))
            elif kind == "response.completed":
                final = event.get("response")
                if not isinstance(final, dict) or final.get("status") != "completed":
                    raise ModelFailure("llm_invalid_response")
                if publish_usage is not None and (usage := _extract_responses_usage(final)) is not None:
                    publish_usage(usage)
                return _response_json("".join(chunks).encode())
            elif kind in ("response.failed", "error"):
                final = event.get("response")
                error = final.get("error") if isinstance(final, dict) else event.get("error", event)
                raise _failure(response, error if isinstance(error, dict) else {}, sensitive, in_stream=True)
            elif kind == "response.incomplete":
                final = event.get("response")
                if publish_usage is not None and (usage := _extract_responses_usage(final)) is not None:
                    publish_usage(usage)
                details = final.get("incomplete_details") if isinstance(final, dict) else None
                limit = isinstance(details, dict) and details.get("reason") == "max_output_tokens"
                raise ModelFailure("llm_context_limit" if limit else "llm_invalid_response")
            elif kind in ("response.refusal.delta", "response.refusal.done"):
                raise ModelFailure("llm_invalid_response")
        raise ModelFailure("llm_connection_interrupted")
