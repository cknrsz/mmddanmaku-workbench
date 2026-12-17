from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, computed_field, model_validator

from danmaku.domain.text_encoding import TextEncoding
from danmaku.domain.workbench import Bvid, Command, NumericId, Page, PageNumber, ReasoningEffort, ResourceId

DownloadMode = Literal["mock", "bilibili"]
SubtitleEncoding = TextEncoding
SubtitleFormat = Literal["ass", "srt", "txt"]
SubtitleLanguage = Literal["foreign", "chinese"]
MAX_SUBTITLE_BYTES = 2 * 1024 * 1024
SEGMENT_MS = 360_000


class VideoPart(BaseModel):
    bvid: Bvid
    page: PageNumber
    cid: Annotated[str, Field(pattern=r"^[1-9][0-9]*$")]
    duration_ms: Annotated[int, Field(gt=0)]
    title: str
    video_title: str | None = None
    owner_id: NumericId | None = None


class CidPart(Command):
    cid: NumericId
    duration_ms: None = None


class LocalPart(Command):
    kind: Literal["file", "paste"]
    source_id: str
    title: str
    format: Literal["txt", "csv", "tsv", "json"]
    parser_version: int = 1
    fingerprint: str
    unordered_hash: str
    duration_ms: None = None


class ManualPart(Command):
    kind: Literal["manual"] = "manual"
    title: str
    source_id: str
    duration_ms: None = None


class ReviewPart(Command):
    kind: Literal["review"] = "review"
    title: str
    run_id: ResourceId
    snapshot_id: ResourceId
    duration_ms: None = None


SourcePart = LocalPart | ManualPart | ReviewPart | VideoPart | CidPart


class ProjectParts(BaseModel):
    mode: DownloadMode
    source: VideoPart | None = None
    target: VideoPart


class SourceItem(BaseModel):
    platform_id: str | None = None
    text: str
    time_ms: Annotated[int, Field(ge=0)]
    color: Annotated[int, Field(ge=0, le=0xFFFFFF)] | Literal["special"]
    font_size: Annotated[int, Field(gt=0)]
    mode: Annotated[int, Field(ge=0)]


class NormalizedItem(BaseModel):
    source_key: str
    delivery_key: str | None = None
    text: str
    time_ms: int
    color_rgb: int | None
    font_size: int
    mode: int
    checkbox_type: Literal[0, 4] = 0
    diagnostic: Literal["unsupported_color", "outside_video"] | None = None
    normalizer_version: Literal[1] = 1


REPOST_NOTICE = NormalizedItem(
    source_key="notice:repost",
    text="站内转载，因此会将之前的弹幕一并搬运过来（不含弹幕翻译）",
    time_ms=500,
    color_rgb=0xFFFFFF,
    font_size=25,
    mode=5,
    checkbox_type=4,
)


class Snapshot(BaseModel):
    id: str
    mode: Literal["mock", "bilibili", "local"]
    part: SourcePart
    range_kind: Literal["current_segments", "synthetic", "merged", "imported", "derived"]
    state: Literal["draft", "complete"] = "draft"
    segment_count: int
    completed_segments: int = 0
    covered_until_ms: int = 0
    item_count: int = 0
    sequence: int | None = None
    outside_count: int = 0
    member_names: dict[str, str] = Field(default_factory=dict)
    members: list[str] = Field(default_factory=list)
    member_parts: dict[str, SourcePart] = Field(default_factory=dict, exclude=True)
    merged_name: str | None = Field(default=None, exclude=True)
    content_hash: str | None = Field(default=None, exclude=True)
    last_pull: PullStatus | None = None

    origin_names: dict[str, str] = Field(default_factory=dict, exclude=True)

    @property
    def origins(self) -> dict[str, str]:
        return self.origin_names or {f"{key}:": name for key, name in self.member_names.items()} or {"": self.name}

    def item_origin(self, key: str) -> str:
        if key == REPOST_NOTICE.source_key:
            return "转载公告"
        return next((name for prefix, name in self.origins.items() if key.startswith(prefix)), self.name)

    def item_duration(self, key: str) -> int | None:
        if self.members:
            member = self.member_parts.get(key.partition(":")[0])
            return member.duration_ms if member else None
        return self.part.duration_ms

    @computed_field
    @property
    def name(self) -> str:
        if self.merged_name is not None:
            return self.merged_name
        prefix = f"{self.sequence:02d} " if self.sequence is not None else ""
        if isinstance(self.part, (LocalPart, ManualPart, ReviewPart)):
            return prefix + self.part.title
        if isinstance(self.part, CidPart):
            return f"{prefix}CID {self.part.cid}"
        return f"{prefix}{self.part.video_title or self.part.title} P{self.part.page} {self.part.bvid}"


class PullStatus(BaseModel):
    task_id: str
    completed_at: datetime | None = None
    previous_completed_at: datetime | None = None
    unchanged: bool = False


class SnapshotMerge(Command):
    selection: Literal["latest", "selected"] = "latest"
    snapshot_ids: Annotated[list[ResourceId], Field(min_length=2)]
    confirm_duration_mismatch: bool = False


class SnapshotSelection(Command):
    snapshot_id: ResourceId


class ManualDanmaku(Command):
    time_ms: Annotated[int, Field(strict=True, ge=0, le=2147483647)]
    text: Annotated[str, Field(min_length=1)]
    color: Annotated[str, Field(pattern=r"^#[0-9a-fA-F]{6}$")]
    font_size: Annotated[int, Field(strict=True, ge=1, le=2147483647)]
    mode: Annotated[int, Field(strict=True, ge=0, le=2147483647)]

    @model_validator(mode="after")
    def check_text(self):
        if not self.text.strip() or len(self.text) > 100 or any(ord(char) < 32 or ord(char) == 127 for char in self.text):
            raise ValueError("弹幕正文须为 1 至 100 个字符，且不能包含换行或控制字符")
        return self


class ManualSnapshotCreate(Command):
    items: Annotated[list[ManualDanmaku], Field(min_length=1, max_length=50000)]


class SnapshotExportOptions(Command):
    snapshot_ids: Annotated[list[ResourceId], Field(min_length=1)]
    format: Literal["csv", "tsv", "json"]


class ReviewReady(Command):
    run_id: ResourceId


class ReviewConfirmation(ReviewReady):
    token: ResourceId | None = None


class Workflow(BaseModel):
    snapshot_id: str | None = None
    foreign_subtitle_id: str | None = None
    chinese_subtitle_id: str | None = None
    analysis_id: str | None = None
    reasoning_effort: ReasoningEffort | None = Field(
        default=None, json_schema_extra={"deprecated": True},
    )
    review: ReviewConfirmation | None = None

    def with_inputs(self, **changes: str | None) -> "Workflow":
        return self.model_copy(update={**changes, "analysis_id": None, "review": None})


class SnapshotItem(BaseModel):
    source_name: str | None = None
    id: str
    time_ms: int
    text: str
    font_size: int
    color_rgb: int | None
    mode: int


class SnapshotItemPage(Page[SnapshotItem]):
    total_count: int


class SnapshotPreviewItem(SnapshotItem):
    snapshot_id: str
    snapshot_name: str


class SnapshotPreviewPage(Page[SnapshotPreviewItem]):
    total_count: int


class SourceBatch(BaseModel):
    part: VideoPart | CidPart
    segment_count: int
    segment: int | None = None
    items: list[SourceItem] = Field(default_factory=list)


class Cue(BaseModel):
    id: str
    start_ms: int
    end_ms: int
    plaintext: str
    style: str
    order: int
    line: int


class SubtitleWarning(BaseModel):
    line: int
    code: Literal["non_text", "empty_text"]


class SubtitleVersion(BaseModel):
    subtitle_version_id: str
    filename: str | None = None
    format: SubtitleFormat
    encoding: SubtitleEncoding
    sha256: str
    parser_version: str
    cue_count: int
    warnings: list[SubtitleWarning]


class ParsedSubtitle(BaseModel):
    format: SubtitleFormat
    cues: list[Cue]
    warnings: list[SubtitleWarning]

class ProjectInputs(BaseModel):
    parts: ProjectParts | None
    snapshots: list[Snapshot]
    subtitles: list[SubtitleVersion]
    send_in_queue: bool
    merge_snapshot_ids: list[str] = Field(default_factory=list)
    workflow: Workflow | None = None
