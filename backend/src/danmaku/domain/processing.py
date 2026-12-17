from typing import Literal

from pydantic import BaseModel, Field

from danmaku.domain.review import ReviewCommand, ReviewFilter


def public_danmaku_record(*, time_ms: int, text: str, color_rgb: int | None,
                          font_size: int, mode: int) -> dict[str, object]:
    return {
        "time_ms": time_ms,
        "text": text,
        "color": f"#{color_rgb:06X}" if color_rgb is not None else "special",
        "font_size": font_size,
        "mode": mode,
    }


class ExportOptions(ReviewCommand):
    format: Literal["json", "csv", "tsv", "txt", "report"] = "json"
    selected_only: bool = True
    original_text: bool = False
    original_time: bool = False
    compatible_only: bool = False


class Sample(BaseModel):
    source: str
    time_ms: int
    text: str
    reason: str = ""


class ExportPreview(BaseModel):
    token: str
    count: int
    excluded: int
    size: int
    sample: list[Sample]
    issues: list[Sample]
    warnings: list[str]
    blocked: bool


class BulkText(ReviewCommand):
    filters: ReviewFilter
    action: Literal["replace", "spaces"]
    find: str = Field(default="", max_length=500)
    replacement: str = Field(default="", max_length=500)
    include_edited: bool = False


class ChangeSample(Sample):
    after: str


class BulkPreview(BaseModel):
    token: str
    matched: int
    changed: int
    conflicts: int
    skipped: dict[str, int]
    sample: list[ChangeSample]


class DuplicateQuery(ReviewCommand):
    filters: ReviewFilter
    window_ms: int = Field(default=5000, ge=0, le=2147483647)


class DuplicatePair(Sample):
    previous_ms: int
    previous_source: str


class DedupPreview(BaseModel):
    token: str
    pairs: list[DuplicatePair]
