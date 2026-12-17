from datetime import datetime
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints, computed_field, field_validator, model_validator

from danmaku.domain.chatgpt import ChatGPTEffort
from danmaku.domain.google_ai import GoogleRequestOptions, GoogleThinking
from danmaku.domain.inputs import Cue
from danmaku.domain.presets import PresetSnapshot
from danmaku.domain.workbench import (
    BatchMode, Command, ErrorInfo, LimitSource, ReasoningEffort, ResourceId, SampleRecord, SampleSelection,
    TaskState, TokenCountSource, TokenUsage,
)

Provider = Literal["mock", "openai_compatible", "chatgpt_subscription", "google_ai_studio"]
Strategy = Literal["full", "segmented", "bilingual", "single_subtitle", "skipped", "generic_filter"]
Category = Literal["translation", "other"]
ResultKind = Literal["legacy_translation", "generic_filter"]
FilterDecision = Literal["keep", "exclude", "review"]
Operation = Literal["classify", "process"]
PROMPT_VERSION = "6"
PROCESS_PROTOCOL_VERSION = 1
ANALYSIS_TIMEOUT_SECONDS = 15 * 60
ANALYSIS_STOPPED = ErrorInfo(code="analysis_stopped", message="分析已停止")


class ModelOptions(BaseModel):
    thinking_enabled: bool = Field(default=True, strict=True)
    reasoning_effort: ReasoningEffort = "high"
    chatgpt_effort: ChatGPTEffort | None = None
    google_thinking: GoogleThinking | None = None
    extra_requirements: Annotated[str, StringConstraints(strip_whitespace=True, max_length=4000)] = ""


class ModelConfig(ModelOptions):
    provider: Provider
    base_url: str | None
    model: str
    version: int
    chatgpt_account_id: str | None = None
    google_options: GoogleRequestOptions | None = None

    @property
    def uses_deepseek_thinking(self) -> bool:
        return (
            self.provider == "openai_compatible" and self.base_url is not None
            and urlsplit(self.base_url).hostname == "api.deepseek.com" and self.model == "deepseek-flash"
        )

    @property
    def supports_reasoning_effort(self) -> bool:
        return self.uses_deepseek_thinking and self.thinking_enabled


MOCK_CONFIG = ModelConfig(provider="mock", base_url=None, model="synthetic-v1", version=0)


class ModelKeyInput(Command):
    api_key: Annotated[SecretStr, Field(min_length=1, max_length=1024, json_schema_extra={"writeOnly": True})] | None = None

    @field_validator("api_key")
    @classmethod
    def valid_key(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and any(not 33 <= ord(character) <= 126 for character in value.get_secret_value()):
            raise ValueError("invalid API key")
        return value


class ModelConfigInput(ModelKeyInput, ModelOptions):
    provider: Provider
    base_url: Annotated[str, StringConstraints(max_length=500)] | None = None
    model: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    chatgpt_account_id: Annotated[str, StringConstraints(min_length=1, max_length=32)] | None = None
    remove_api_key: bool = Field(default=False, strict=True)

    @field_validator("base_url")
    @classmethod
    def valid_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.isascii() or any(ord(character) <= 32 for character in value) or any(
            character in value for character in "\\?#@%"
        ):
            raise ValueError("invalid endpoint")
        url = urlsplit(value)
        port = url.port
        host = url.hostname
        loopback = host in {"127.0.0.1", "localhost", "::1"}
        if not host or (url.scheme != "https" and not (url.scheme == "http" and loopback)):
            raise ValueError("invalid endpoint")
        if not all(character.isalnum() or character in ".-:" for character in host):
            raise ValueError("invalid hostname")
        if port == 0 or any(segment in {".", ".."} for segment in url.path.split("/")):
            raise ValueError("invalid endpoint")
        return url.geturl().rstrip("/")


class ModelSettings(ModelConfig):
    configured: bool
    deepseek_key_endpoint: str | None = None
    google_key_configured: bool = False

    @computed_field(json_schema_extra={"deprecated": True})
    @property
    def can_set_reasoning_effort(self) -> bool:
        return self.supports_reasoning_effort


class AnalysisPreflightRequest(Command):
    snapshot_id: ResourceId
    subtitle_version_id: ResourceId | None = None
    foreign_subtitle_version_id: ResourceId | None = None
    llm_config_version: Annotated[int, Field(strict=True, ge=0, le=2**53 - 1)]
    reasoning_effort: ReasoningEffort | None = Field(
        default=None, json_schema_extra={"deprecated": True},
    )
    preset_id: ResourceId | None = None
    preset_version: Annotated[int, Field(strict=True, ge=1, le=2**53 - 1)] | None = None
    run_requirements: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)] | None = None
    trial: Annotated[bool, Field(strict=True)] = False
    sample: SampleSelection | None = None

    @model_validator(mode="after")
    def check_sample(self):
        if self.preset_version is not None and self.preset_id is None:
            raise ValueError("preset_version requires preset_id")
        if self.sample is not None and not self.trial:
            raise ValueError("sample selection is only valid for trial runs")
        return self


class AnalysisPreflightResponse(BaseModel):
    item_count: int
    model: str
    provider: Provider
    operation: Operation
    input_tokens: int
    input_source: TokenCountSource
    estimated_json_output_tokens: int
    estimated_thinking_tokens: int
    estimated_output_tokens: int
    estimated_total_tokens: int
    context_limit: int
    output_limit: int
    limit_source: LimitSource
    exceeds_output_limit: bool
    exceeds_context_limit: bool
    would_exceed: bool
    recommended_batch_count: int
    recommended_batch_item_limit: int | None = None
    warnings: list[str] = Field(default_factory=list)


class AnalysisInput(BaseModel):
    id: str
    project_id: str
    snapshot_id: str
    subtitle_version_id: str | None = None
    foreign_subtitle_version_id: str | None = None
    config: ModelConfig | None
    prompt_version: str | None = "1"
    strategy: Strategy | None = None
    reused_from_run_id: str | None = None
    preset: PresetSnapshot | None = None
    run_requirements: str = ""
    output_protocol_version: int | None = None
    trial: bool = False
    sample: SampleRecord | None = None
    batch_mode: BatchMode = "single"
    batch_count: int = 1
    force_single_batch: bool = False


REVIEWABLE_RUN_STATES = frozenset({"succeeded"})


class AnalysisRun(AnalysisInput):
    name: str = ""
    state: TaskState


class ReusableAnalysis(BaseModel):
    run_id: str
    project_name: str
    chinese_subtitle: str | None
    foreign_subtitle: str | None
    model: str | None
    thinking_enabled: bool | None
    reasoning_effort: ReasoningEffort | None


class Classification(BaseModel):
    id: str
    category: Category | None = None
    reason: str | None = None
    cue_ids: list[str] = Field(default_factory=list)
    diagnostic: str | None = None
    result_kind: ResultKind | None = None
    protocol_version: int | None = None
    decision: FilterDecision | None = None


class FilterDecisionResponse(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    id: str
    decision: FilterDecision
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)] | None = None
    cue_ids: list[str] = Field(default_factory=list, max_length=60)


class FilterDecisions(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    items: list[FilterDecisionResponse]


class TrialItem(BaseModel):
    item_id: str
    time_ms: int
    text: str
    color_rgb: int | None
    font_size: int
    mode: int
    source_name: str | None = None
    classification: Classification | None = None
    evidence_cues: list[Cue] = Field(default_factory=list)


class TrialCounts(BaseModel):
    total: int = 0
    keep: int = 0
    exclude: int = 0
    review: int = 0
    translation: int = 0
    other: int = 0
    needs_review: int = 0


class TrialRunResult(BaseModel):
    run: AnalysisRun
    counts: TrialCounts
    items: list[TrialItem]


class AnalysisOutput(BaseModel):
    classifications: list[Classification] = Field(default_factory=list)
    batch_index: int | None = None
    usage: TokenUsage | None = None


class CategoryResponse(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    id: str
    category: Category
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)] | None = None
    cue_ids: list[str] = Field(default_factory=list, max_length=60)
    evidence: Literal["sufficient", "insufficient"]
    translation_request: bool = False
    subtitle_or_translation_topic: bool = False


class Categories(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    items: list[CategoryResponse]


ConsoleStatus = Literal["succeeded", "failed", "cancelled"]


class ReasoningSummary(BaseModel):
    item_id: str
    summary_index: int
    title: str | None = None
    body: str
    done: bool


class AnalysisConsole(BaseModel):
    id: int
    run_id: str
    reasoning: str
    output: str
    summaries: list[ReasoningSummary] | None = None
    model: str
    status: ConsoleStatus
    usage: TokenUsage | None = None
    created_at: datetime
