from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

from pydantic import SecretStr

from danmaku.domain.analysis import ModelConfig, Operation
from danmaku.domain.workbench import LimitSource, TokenCountSource, TokenUsage

ModelText = Literal["reasoning", "output"]
PublishText = Callable[[ModelText, str], None]
PublishUsage = Callable[[TokenUsage], None]
SummaryKey = tuple[str, int]


def estimate_tokens_local(text: str) -> int:
    """Estimate BPE tokens calibrated for Chinese/ASCII/JSON payloads."""
    if not text:
        return 0
    total = 0.0
    for ch in text:
        code = ord(ch)
        if code <= 127:
            if ch in '{}[]":,':
                total += 0.65
            elif ch.isspace():
                total += 0.25
            else:
                total += 0.32
        elif 0x4E00 <= code <= 0x9FFF or 0x3040 <= code <= 0x30FF or 0xFF00 <= code <= 0xFFEF:
            total += 0.65
        else:
            total += 0.85
    return max(1, int(total * 1.10 + 0.999))


@dataclass(frozen=True)
class TokenCountResult:
    tokens: int
    source: TokenCountSource


@dataclass(frozen=True)
class ModelLimits:
    input_token_limit: int
    output_token_limit: int
    source: LimitSource


@dataclass(frozen=True)
class SummaryTextEvent:
    key: SummaryKey
    kind: Literal["added", "delta", "done"]
    text: str | None
    sequence: int | None = None


@dataclass(frozen=True)
class ReasoningItemEnded:
    item_id: str


PublishSummary = Callable[[SummaryTextEvent | ReasoningItemEnded | None], None]


class ModelFailure(Exception):
    """Provider-neutral code and optional sanitized provider or transport details."""

    def __init__(self, code: str, *, http_status: int | None = None, detail: str | None = None):
        super().__init__(code)
        self.code = code
        self.http_status = http_status
        self.detail = detail


class SummaryParameterRejected(ModelFailure):
    """The HTTP request was rejected before streaming because it requested a summary."""


class ModelProvider(Protocol):
    async def generate(
        self, config: ModelConfig, secret: SecretStr | None, operation: Operation,
        instructions: str, data: dict,
    ) -> object:
        """Return decoded JSON for one operation, or raise ModelFailure."""
        ...


@runtime_checkable
class StreamingModelProvider(ModelProvider, Protocol):
    async def generate_stream(
        self, config: ModelConfig, secret: SecretStr | None, operation: Operation,
        instructions: str, data: dict, publish: PublishText,
    ) -> object:
        """Publish provisional text from the same request and return its decoded final JSON."""
        ...


@runtime_checkable
class SummaryStreamingModelProvider(StreamingModelProvider, Protocol):
    async def generate_summary_stream(
        self, config: ModelConfig, secret: SecretStr | None, operation: Operation,
        instructions: str, data: dict, publish: PublishText, publish_summary: PublishSummary,
    ) -> object: ...


@runtime_checkable
class TokenCountingProvider(Protocol):
    async def count_input_tokens(
        self, config: ModelConfig, secret: SecretStr | None, operation: Operation,
        instructions: str, data: dict,
    ) -> TokenCountResult | None: ...


@runtime_checkable
class UsageTrackingModelProvider(ModelProvider, Protocol):
    async def generate_tracked(
        self, config: ModelConfig, secret: SecretStr | None, operation: Operation,
        instructions: str, data: dict, publish: PublishText, publish_summary: PublishSummary,
        publish_usage: PublishUsage,
    ) -> object: ...
