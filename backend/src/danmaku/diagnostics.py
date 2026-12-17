"""Process-local diagnostics. Only sanitized records reach a sink."""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import sys
from time import monotonic
from urllib.parse import quote, quote_plus, unquote
from uuid import uuid4


_HIDDEN = "[redacted]"
_KEYS = (
    r"authorization|proxy[-_]authorization|cookie|set[-_]cookie|sessdata|bili_jct|bilicsrf|"
    r"dedeuserid|buvid3|refresh_csrf|csrf(?:[-_]token)?|x[-_]csrf[-_]token|danmaku_session|"
    r"x[-_]api[-_]key|(?:api|private|secret)[-_ ]?key|(?:access|id|refresh|oauth|session)[-_ ]?token|token|"
    r"client[-_]secret|password|code[-_]verifier|(?:auth(?:orization)?[-_])code|state|nonce|qrcode[-_]key"
)
_ASSIGNMENT = re.compile(
    r"""(?ix)(["']?(?:\b(?:%s)\b)["']?\s*[:=]\s*)""" % _KEYS
)
_TOKEN = re.compile(
    r"(?i)\b(?:Bearer|Basic)\s+[^\s,;]+|\bsk-[\w-]+|\beyJ[\w-]+\.[\w-]+\.[\w-]+"
)
_OAUTH_CODE = re.compile(r"(?i)([?&])code=[^\s&#]+")
_URL = re.compile(r"""(?i)\b(?:https?|wss?)://[^\s"'<>]+|(?<!\w)/[^\s"'<>]*[?#][^\s"'<>]+""")
_CONTEXT_KEYS = frozenset({
    "request_id", "method", "route", "status", "code", "operation", "provider", "endpoint",
    "upstream_code", "response_type", "response_bytes", "detail", "retryable", "validation",
    "project_id", "task_id", "run_id", "attempt_id", "kind", "batch", "segment", "outcome",
    "bvid", "cid", "page", "published", "expected_cid", "publish_at", "previous_publish_at",
    "port", "stage", "exit_code", "capture", "observed_at", "browser_id", "stack", "message",
    "error_type", "connected", "bytes", "truncated", "error", "expected_duration", "actual_duration",
    "previous_time", "publication_time", "duration_ms", "actual_cid", "source", "delivery_id",
    "type", "field", "missing_cue_count",
    "tls_client", "target_host", "trust_source", "proxy_mode", "proxy_transport",
    "verify_code", "verify_reason", "issuer", "not_before", "not_after",
    "reason", "timeout", "renderer",
})
_sink = ContextVar("diagnostics_sink", default=None)
_context = ContextVar("diagnostics_context", default={})
_secrets = ContextVar("diagnostics_secrets", default=())
private_http_request = ContextVar("diagnostics_private_http_request", default=False)
_logger = logging.getLogger("danmaku.diagnostics")
_logger.propagate = False
_logger.addHandler(logging.NullHandler())
_IDENTIFIER = re.compile(r"^[A-Za-z0-9_.:-]{1,100}$")


class _PrivateHttpFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not private_http_request.get()


_http_filter = _PrivateHttpFilter()
for _http_logger in ("httpx", "httpcore.connection", "httpcore.http11", "httpcore.http2",
                     "httpcore.proxy", "httpcore.socks"):
    logging.getLogger(_http_logger).addFilter(_http_filter)


def redact(value: str, secrets=(), *, limit: int = 8192) -> str:
    raw = value
    decoded = unquote(raw)
    twice = unquote(decoded)
    # Inspect decoded variants for credentials while preserving ordinary messages.
    for candidate in (raw, decoded, twice):
        if _ASSIGNMENT.search(candidate) or _TOKEN.search(candidate) or _URL.search(candidate) or _OAUTH_CODE.search(candidate):
            raw = candidate
    secret_values = tuple(filter(None, (*_secrets.get(), *secrets)))
    if any(secret in twice for secret in secret_values):
        raw = twice
    needles = set()
    for secret in secret_values:
        encoded = quote(secret, safe="", errors="replace")
        variants = (secret, encoded, quote_plus(secret, safe="", errors="replace"), unquote(secret),
                    json.dumps(secret, ensure_ascii=True)[1:-1], json.dumps(secret, ensure_ascii=False)[1:-1])
        needles.update(item for item in variants if item in raw)
    if needles:
        raw = re.sub("|".join(re.escape(s) for s in sorted(needles, key=len, reverse=True)), _HIDDEN, raw)
    # Escaped key names can obscure which fields must be hidden.
    if re.search(r"\\(?:u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2})", raw):
        return _HIDDEN
    raw = _URL.sub(_safe_url, raw)
    raw = _OAUTH_CODE.sub(lambda match: match[1] + "code=" + _HIDDEN, raw)
    raw = _TOKEN.sub(_HIDDEN, raw)
    if match := _ASSIGNMENT.search(raw):
        raw = raw[:match.end(1)] + _HIDDEN
    return raw if len(raw) <= limit else raw[:limit] + "…"


def _safe_url(match: re.Match) -> str:
    base = re.split(r"[?#]", match[0], maxsplit=1)[0]
    authority = base.partition("://")[2].split("/", 1)[0]
    return _HIDDEN if "@" in authority else base


def _value(value):
    if type(value) in (int, bool) or value is None:
        return value
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, (list, tuple)):
        return [_value(item) for item in value[:32]]
    if type(value) is dict:
        return {key: _value(item) for key, item in value.items() if key in _CONTEXT_KEYS}
    return None


def exception_details(error: BaseException, *, secrets=(), private=False, seen=None) -> dict:
    if seen is None:
        seen = set()
    name = f"{type(error).__module__}.{type(error).__qualname__}"
    if id(error) in seen:
        return {"type": name, "reference": True}
    seen.add(id(error))
    saved = getattr(error, "_danmaku_diagnostic", None)
    hide_message = (
        private or isinstance(error, (UnicodeError, KeyError)) or
        type(error).__name__ in {"ValidationError", "RequestValidationError", "ResponseValidationError",
                                 "JSONDecodeError", "InvalidRequest", "ParseError", "SubprocessError",
                                 "CalledProcessError", "TimeoutExpired"} or
        type(error).__module__.startswith(("sqlalchemy", "sqlite3", "pysubs2"))
    )
    frames = []
    trace = error.__traceback__
    while trace is not None:
        code = trace.tb_frame.f_code
        frames.append({"file": redact(code.co_filename), "line": trace.tb_lineno, "function": redact(code.co_name)})
        trace = trace.tb_next
    message = _HIDDEN
    if not hide_message:
        try:
            # The traceback can acquire more frames as the error unwinds.
            message = saved if saved is not None else redact(str(error), secrets)
        except Exception:
            pass
    details = {"type": name, "message": message, "frames": frames}
    if isinstance(error, OSError):
        for field in ("errno", "winerror", "verify_code"):
            value = getattr(error, field, None)
            if type(value) is int:
                details[field] = value
    if error.__cause__ is not None:
        details["cause"] = exception_details(error.__cause__, secrets=secrets, private=private, seen=seen)
    if error.__context__ is not None and error.__context__ is not error.__cause__:
        details["context"] = exception_details(error.__context__, secrets=secrets, private=private, seen=seen)
    if isinstance(error, BaseExceptionGroup):
        details["exceptions"] = [
            exception_details(child, secrets=secrets, private=private, seen=seen) for child in error.exceptions
        ]
    if error.__suppress_context__:
        details["context_suppressed"] = True
    return details


def protect(error: BaseException, *, secrets=(), private=False) -> None:
    """Seal exception messages while an adapter still knows what the request contained."""
    seen = set()
    pending = [error]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        try:
            previous = getattr(current, "_danmaku_diagnostic", None)
            current._danmaku_diagnostic = _HIDDEN if private else redact(
                str(current) if previous is None else previous, secrets,
            )
        except Exception:
            # Do not interfere with an adapter's existing exception handling.
            pass
        pending.extend(item for item in (current.__cause__, current.__context__) if item is not None)
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions)


@contextmanager
def context(sink=None, *, secrets=(), **fields):
    token = _context.set({**_context.get(), **fields})
    previous = _sink.set(sink) if sink is not None else None
    sensitive = _secrets.set((*_secrets.get(), *secrets))
    try:
        yield
    finally:
        _secrets.reset(sensitive)
        if previous is not None:
            _sink.reset(previous)
        _context.reset(token)


class JsonLog(RotatingFileHandler):
    def __init__(self, path: Path, level: int, max_bytes: int, backups: int):
        super().__init__(path, maxBytes=max_bytes, backupCount=backups, encoding="utf-8", delay=True,
                         errors="backslashreplace")
        self.setLevel(level)
        self.last_failure = float("-inf")
        self.repeated = {}
        self.write_failed = False

    def _open(self):
        Path(self.baseFilename).parent.mkdir(parents=True, exist_ok=True)
        return self._builtin_open(self.baseFilename, self.mode, encoding=self.encoding, errors=self.errors, newline="\n")

    def handleError(self, record):
        self.write_failed = True
        self.warn_unavailable()

    def warn_unavailable(self):
        now = monotonic()
        if now - self.last_failure < 60:
            return
        self.last_failure = now
        try:
            sys.stderr.write("Danmaku diagnostics unavailable. Check the log directory.\n")
        except Exception:
            pass

    def handle(self, record):
        if record.levelno < self.level:
            return True
        with self.lock:
            return self.emit(record)

    def emit(self, record):
        try:
            fields = record.diagnostic_fields
            payload = {
                "time": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
                "level": record.levelname, "pid": record.process, "component": record.component,
                "event": record.msg, **_value(fields),
            }
            error = record.exc_info[1] if record.exc_info else None
            key = None
            if record.suppress_repeats:
                now = monotonic()
                for key, state in list(self.repeated.items()):
                    if now - state[0] >= 60:
                        self._flush_repeat(key)
                key = (record.component, record.msg, record.pathname, record.lineno,
                       type(error), *(payload.get(name) for name in (
                           "code", "status", "method", "route", "provider", "operation", "task_id", "upstream_code", "capture",
                           "error_type", "message", "stack", "tls_client", "target_host",
                           "proxy_transport", "verify_code", "verify_reason", "issuer", "not_before", "not_after",
                       )))
                if key in self.repeated:
                    started, count, last = self.repeated[key]
                    self.repeated[key] = (started, count + 1, last)
                    return True
                if len(self.repeated) >= 512:
                    self._flush_repeat(next(iter(self.repeated)))
            if error is not None:
                payload["exception"] = exception_details(error, private=record.private_error)
            written = self._write(payload)
            if written and key is not None:
                self.repeated[key] = (now, 0, {
                    k: v for k, v in payload.items() if k not in {"message", "stack", "detail", "validation"}
                })
            return written
        except Exception:
            self.warn_unavailable()
            return False

    def _flush_repeat(self, key):
        _, count, payload = self.repeated.pop(key)
        if count:
            self._write({**payload, "time": datetime.now(timezone.utc).isoformat(), "repeated": count})

    def _write(self, payload):
        rendered = json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
        # RotatingFileHandler formats the message twice. Supply only the safe string.
        record = logging.LogRecord(_logger.name, logging.INFO, "", 0, rendered, (), None)
        self.write_failed = False
        super().emit(record)
        return not self.write_failed

    def flush_repeats(self):
        with self.lock:
            try:
                for key, state in list(self.repeated.items()):
                    if monotonic() - state[0] >= 60:
                        self._flush_repeat(key)
            except Exception:
                self.warn_unavailable()

    def close(self):
        with self.lock:
            try:
                for key in list(self.repeated):
                    self._flush_repeat(key)
                super().close()
            except Exception:
                self.warn_unavailable()


def open_log(root: Path, name: str = "workbench.jsonl") -> JsonLog:
    invalid = False

    def number(key, default, maximum):
        nonlocal invalid
        try:
            result = int(os.environ.get(key, default))
            if not 1 <= result <= maximum:
                raise ValueError
            return result
        except ValueError:
            invalid = True
            return default

    level = os.environ.get("DANMAKU_LOG_LEVEL", "INFO").upper()
    levels = {"DEBUG": logging.DEBUG, "INFO": logging.INFO, "WARNING": logging.WARNING,
              "ERROR": logging.ERROR, "CRITICAL": logging.CRITICAL}
    invalid = level not in levels
    sink = JsonLog(root / "logs" / name, levels.get(level, logging.INFO),
                   number("DANMAKU_LOG_MAX_BYTES", 5 * 1024 * 1024, 1024**3),
                   number("DANMAKU_LOG_BACKUP_COUNT", 5, 100))
    if invalid:
        with context(sink):
            event("logging", "invalid_configuration", max(logging.WARNING, sink.level))
    return sink


def identifier(value) -> str | None:
    return value if isinstance(value, str) and _IDENTIFIER.fullmatch(value) else None


def event(component, name, level=logging.INFO, *, error=None, repeat=False, private=False, sink=None, **fields):
    receiver = sink if sink is not None else _sink.get()
    if receiver is None:
        return
    try:
        caller = sys._getframe(1)
        record = _logger.makeRecord(
            _logger.name, level, caller.f_code.co_filename, caller.f_lineno, name, (),
            (type(error), error, error.__traceback__) if error is not None else None,
            extra={"component": component, "diagnostic_fields": {**_context.get(), **fields},
                   "suppress_repeats": repeat, "private_error": private},
        )
        return receiver.handle(record)
    except Exception:
        receiver.warn_unavailable()
        return False


def upstream(provider, operation, response=None, *, status=None, code=None, detail=None, size=None,
             error=None, private=False, secrets=()):
    try:
        if error is not None and (private or secrets):
            protect(error, secrets=secrets, private=private)
        content_type = None
        if response is not None:
            status = response.status_code
            content_type = response.headers.get("content-type", "").split(";", 1)[0]
            if not re.fullmatch(r"[\w.+-]+/[\w.+-]+", content_type):
                content_type = None
            if size is None:
                length = response.headers.get("content-length", "")
                if len(length) < 20 and length.isascii() and length.isdecimal():
                    size = int(length)
        event("upstream", "failure", logging.WARNING, repeat=True, error=error, private=private,
              provider=provider, operation=operation, status=status, upstream_code=code,
              detail=redact(detail, secrets) if isinstance(detail, str) else None,
              response_type=content_type, response_bytes=size)
    except Exception:
        if (sink := _sink.get()) is not None:
            sink.warn_unavailable()


def request_id() -> str:
    return uuid4().hex


def current_log():
    return _sink.get()


def reported(error: BaseException) -> None:
    try:
        error._danmaku_reported = True
    except Exception:
        pass


def observe_task(task, operation):
    if current_log() is None:
        return task

    def complete(finished):
        if not finished.cancelled() and (error := finished.exception()) is not None:
            event("background", "task_exited", logging.ERROR, error=error, operation=operation)
            reported(error)

    task.add_done_callback(complete)
    return task


class UvicornLog(logging.Handler):
    def __init__(self, sink):
        super().__init__()
        self.sink = sink

    def emit(self, record):
        error = record.exc_info[1] if record.exc_info else None
        if error is not None and getattr(error, "_danmaku_reported", False):
            return
        try:
            # Uvicorn trace/access records may contain paths and request parameters.
            if record.name.endswith((".access", ".asgi")):
                return
            raw = record.getMessage()
            message = "Server exception. See workbench diagnostics." if error or "\n" in raw.strip() else redact(raw.strip())
            event("server", "uvicorn", record.levelno, sink=self.sink, error=error, message=message)
            sys.stderr.write(message + "\n")
        except Exception:
            self.sink.warn_unavailable()


class PyWebViewLog(logging.Handler):
    def __init__(self, sink):
        super().__init__(level=logging.WARNING)
        self.sink = sink

    def emit(self, record):
        try:
            error = record.exc_info[1] if record.exc_info else None
            event(
                "desktop", "pywebview", record.levelno, sink=self.sink, error=error,
                message=redact(record.getMessage().strip()),
            )
        except Exception:
            self.sink.warn_unavailable()


@contextmanager
def uvicorn_logging(sink):
    logger = logging.getLogger("uvicorn")
    children = [logging.getLogger(name) for name in ("uvicorn.error", "uvicorn.access", "uvicorn.asgi")]
    snapshots = [(item, item.handlers[:], item.propagate, item.level) for item in (logger, *children)]
    handler = UvicornLog(sink)
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.INFO)
    for child in children:
        child.handlers = []
        child.propagate = True
    try:
        yield
    finally:
        for item, handlers, propagate, level in snapshots:
            item.handlers = handlers
            item.propagate = propagate
            item.setLevel(level)
        handler.close()


@contextmanager
def pywebview_logging(sink):
    logger = logging.getLogger("pywebview")
    previous_handlers = logger.handlers[:]
    previous_propagate = logger.propagate
    previous_level = logger.level
    handler = PyWebViewLog(sink)
    logger.handlers = [*previous_handlers, handler]
    logger.propagate = False
    if logger.level == logging.NOTSET or logger.level > logging.WARNING:
        logger.setLevel(logging.WARNING)
    try:
        yield
    finally:
        logger.handlers = previous_handlers
        logger.propagate = previous_propagate
        logger.setLevel(previous_level)
        handler.close()
