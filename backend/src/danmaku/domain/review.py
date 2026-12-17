from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from danmaku.domain.analysis import Category, Classification, FilterDecision
from danmaku.domain.inputs import Cue, NormalizedItem
from danmaku.domain.workbench import Page, ResourceId

class ReviewFilter(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sources: list[str] = Field(default_factory=list)
    match_none: bool = False
    colors: list[Annotated[int, Field(ge=-1, le=0xFFFFFF)]] = Field(default_factory=list)
    modes: list[int] = Field(default_factory=list)
    start_ms: int | None = Field(default=None, ge=-9007199254740991, le=9007199254740991)
    end_ms: int | None = Field(default=None, ge=-9007199254740991, le=9007199254740991)
    color_rgb: int | None = Field(default=None, ge=-1, le=0xFFFFFF)
    font_size: int | None = Field(default=None, gt=0, le=2147483647)
    mode: int | None = Field(default=None, ge=0, le=2147483647)
    category: Category | Literal["needs_review"] | None = None
    decision: FilterDecision | None = None
    selected: bool | None = None
    q: str = Field(default="", max_length=200)


class ReviewedItem(BaseModel):
    original: NormalizedItem
    text: str
    selected: bool
    offset_ms: int
    source: str

    @property
    def time_ms(self) -> int:
        return self.original.time_ms + self.offset_ms

    @property
    def effective(self) -> NormalizedItem:
        return self.original.model_copy(update={"text": self.text})


class ReviewRow(BaseModel):
    source_name: str | None = None
    item_id: str
    time_ms: int
    offset_ms: int = 0
    text: str
    text_edited: bool = False
    color_rgb: int | None
    font_size: int
    mode: int
    checkbox_type: Literal[0, 4] = 0
    classification: Classification | None
    nearby_cues: list[Cue]
    evidence_cues: list[Cue]
    selected: bool
    selection_source: Literal["suggestion", "manual"]


class ReviewPage(Page[ReviewRow]):
    sources: list[str] = Field(default_factory=list)
    selected_count: int
    has_needs_review: bool


class ReviewCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: ResourceId


class ReviewChange(ReviewCommand):
    item_ids: list[str] = Field(min_length=1, max_length=500)
    selected: bool = Field(strict=True)


class ReviewBulkChange(ReviewCommand):
    filters: ReviewFilter
    selected: bool = Field(strict=True)


class ReviewOffset(ReviewCommand):
    item_id: str = Field(min_length=1)
    offset_ms: int = Field(strict=True, ge=-9_007_199_254_740_991, le=9_007_199_254_740_991)
    apply_to_following: bool = Field(strict=True)


class ReviewText(ReviewCommand):
    item_id: str = Field(min_length=1)
    text: str | None = Field(min_length=1)

    @field_validator("text")
    @classmethod
    def require_nonblank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("弹幕内容不能为空")
        return value


class ReviewCommit(BaseModel):
    changed_count: int
    selected_count: int
