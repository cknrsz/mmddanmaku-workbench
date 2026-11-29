import logging
from time import monotonic
from typing import Annotated, Literal

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.requests import ClientDisconnect

from danmaku.api.workbench import WriteSession
from danmaku.diagnostics import context, event, identifier, reported, request_id
from danmaku.domain.workbench import WorkbenchError


router = APIRouter()
MAX_BROWSER_BODY = 64 * 1024


class BrowserEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: Annotated[str, Field(pattern=r"^[a-f0-9-]{32,36}$")]
    observed_at: Annotated[int, Field(ge=0, le=2**53 - 1)]
    capture: Literal["network", "http", "decode", "sse", "render", "unhandled", "resource"]
    operation: Literal["api", "health", "task_events", "workbench", "asset", "window"]
    error_type: Annotated[str, Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_.]{0,63}$")]
    message: Annotated[str, Field(max_length=1024)]
    stack: Annotated[str, Field(max_length=4096)]
    status: Annotated[int | None, Field(ge=100, le=599)] = None
    request_id: Annotated[str | None, Field(pattern=r"^[0-9a-f]{32}$")] = None


class BrowserBatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    events: Annotated[list[BrowserEvent], Field(min_length=1, max_length=10)]


class BrowserRate:
    def __init__(self):
        self.started = monotonic()
        self.count = 0
        self.seen = {}

    def accept(self):
        now = monotonic()
        if now - self.started >= 60:
            self.started = now
            self.count = 0
        self.count += 1
        if self.count > 30:
            raise WorkbenchError(429, "diagnostics_rate_limited", "诊断上报过于频繁", True)

    def record(self, item):
        if item.id in self.seen:
            return
        if len(self.seen) >= 4096:
            del self.seen[next(iter(self.seen))]
        result = event(
            "browser", "client_error", logging.WARNING, repeat=True, browser_id=item.id,
            request_id=item.request_id, observed_at=item.observed_at, capture=item.capture,
            operation=item.operation, error_type=item.error_type,
            message="" if item.capture in {"http", "decode"} or item.error_type == "SyntaxError" else item.message,
            stack=item.stack, status=item.status,
        )
        if result is False:
            raise WorkbenchError(503, "diagnostics_unavailable", "诊断日志暂不可写", True)
        self.seen[item.id] = None


@router.post("/diagnostics/browser", status_code=204)
async def browser_errors(request: Request, _session: WriteSession) -> Response:
    limiter = request.app.state.browser_diagnostics
    limiter.accept()
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise WorkbenchError(415, "diagnostics_content_type", "诊断上报需要 JSON")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BROWSER_BODY:
            raise WorkbenchError(413, "diagnostics_too_large", "诊断上报超过大小限制")
        body.extend(chunk)
    try:
        batch = BrowserBatch.model_validate_json(body)
    except ValidationError as exc:
        raise WorkbenchError(422, "invalid_fields", "诊断上报字段格式无效") from exc
    for item in batch.events:
        limiter.record(item)
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


def request_fields(scope):
    route = getattr(scope.get("route"), "path", None)
    path = scope.get("path_params", {})
    return {
        "method": identifier(scope.get("method")),
        "route": route,
        "request_id": scope.get("state", {}).get("diagnostic_request_id"),
        **{key: path[key] for key in ("project_id", "task_id", "run_id")
           if isinstance(path.get(key), str) and len(path[key]) == 32
           and all(char in "0123456789abcdef" for char in path[key])},
    }


class RequestDiagnostics:
    def __init__(self, app, sink):
        self.app = app
        self.sink = sink

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        correlation = request_id()
        scope.setdefault("state", {})["diagnostic_request_id"] = correlation
        status = None

        async def send_response(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = [(key, value) for key, value in message.get("headers", []) if key.lower() != b"x-request-id"]
                message = {**message, "headers": [*headers, (b"x-request-id", correlation.encode("ascii"))]}
            await send(message)

        secrets = []
        for key, raw in scope.get("headers", ()):
            value = raw.decode("latin-1")
            if key.lower() == b"cookie":
                secrets.extend(part.partition("=")[2].strip() for part in value.split(";"))
            elif key.lower() in {b"authorization", b"x-csrf-token", b"x-api-key"}:
                secrets.append(value.partition(" ")[2] or value)
        with context(self.sink, request_id=correlation, secrets=secrets):
            try:
                await self.app(scope, receive, send_response)
            except ClientDisconnect:
                raise
            except Exception as exc:
                event("http", "request_exception", logging.ERROR, error=exc,
                      status=500 if status is None else status, **request_fields(scope))
                reported(exc)
                raise
            if status is not None and status >= 400 and not scope["state"].get("diagnostic_http_logged"):
                event("http", "response_error", logging.WARNING if status >= 500 else logging.INFO,
                      repeat=True, status=status, **request_fields(scope))
