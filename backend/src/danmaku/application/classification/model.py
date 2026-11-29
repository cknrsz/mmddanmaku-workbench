from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

from pydantic import SecretStr

from danmaku.domain.analysis import ModelConfig, Operation

ModelText = Literal["reasoning", "output"]
PublishText = Callable[[ModelText, str], None]
SummaryKey = tuple[str, int]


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
