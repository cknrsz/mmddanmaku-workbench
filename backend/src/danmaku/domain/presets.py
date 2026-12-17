from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, field_validator

from danmaku.domain.workbench import Command

PresetOperation = Literal["filter"]
SubtitlePolicy = Literal["required", "optional", "none"]
PresetEngine = Literal["legacy_translation", "generic"]
BUILTIN_TRANSLATION_PRESET_ID = "builtin:migration_translation_filter"
MAX_PRESET_IMPORT_BYTES = 64 * 1024


class PresetSpec(Command):
    format_version: Literal[1] = 1
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    description: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] = ""
    operations: Annotated[list[PresetOperation], Field(min_length=1, max_length=4)]
    subtitle_policy: SubtitlePolicy = "optional"
    instructions: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]

    @field_validator("operations")
    @classmethod
    def unique_operations(cls, value: list[PresetOperation]) -> list[PresetOperation]:
        if len(set(value)) != len(value):
            raise ValueError("operations must be unique")
        return value


class PresetUpdate(PresetSpec):
    expected_version: Annotated[int, Field(strict=True, ge=1, le=2**53 - 1)]


class PresetDeactivate(Command):
    expected_version: Annotated[int, Field(strict=True, ge=1, le=2**53 - 1)]


class PresetDuplicate(Command):
    version: Annotated[int, Field(strict=True, ge=1, le=2**53 - 1)] | None = None
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)] | None = None


class PresetImportPayload(Command):
    content: Annotated[str, Field(min_length=1, max_length=MAX_PRESET_IMPORT_BYTES)]


class PresetImportIssue(BaseModel):
    field: str
    message: str


class PresetImportPreview(BaseModel):
    valid: bool
    token: str | None = None
    preset: PresetSpec | None = None
    errors: list[PresetImportIssue] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class PresetSnapshot(BaseModel):
    preset_id: str
    version: int
    name: str
    description: str = ""
    builtin: bool = False
    engine: PresetEngine
    operations: list[PresetOperation]
    subtitle_policy: SubtitlePolicy
    instructions: str


class PresetVersionView(BaseModel):
    preset_id: str
    version: int
    spec: PresetSpec
    created_at: datetime


class PresetView(BaseModel):
    id: str
    name: str
    description: str
    builtin: bool
    active: bool
    current_version: int
    engine: PresetEngine
    operations: list[PresetOperation]
    subtitle_policy: SubtitlePolicy
    instructions: str
    created_at: datetime | None = None
    updated_at: datetime | None = None


_BUILTIN_TRANSLATION_INSTRUCTIONS = """筛选旧视频中已被内嵌中文字幕替代的翻译弹幕，以及因缺少字幕而求翻译或讨论字幕的话题弹幕。
- 排除（exclude）：主要向观众传达外语台词中文含义的翻译弹幕（含直译、意译、局部翻译及明显尝试翻译的译文），以及求翻译、催更字幕、评价译文或讨论字幕时轴与样式的话题弹幕。
- 保留（keep）：剧情讨论、角色吐槽、玩梗、问候、情绪反应、表情和纯标点弹幕；引用台词仅用于评论剧情或角色时也保留。
- 待核对（review）：同期存在相关台词且出现具体翻译迹象，但结合语境后仍难以判断主要用途时交由人工核对。"""

BUILTIN_TRANSLATION_PRESET = PresetView(
    id=BUILTIN_TRANSLATION_PRESET_ID,
    name="过滤翻译弹幕",
    description="识别旧视频中已被内嵌字幕替代的翻译弹幕，以及字幕或翻译相关话题，供迁移审核时默认取消勾选。",
    builtin=True,
    active=True,
    current_version=1,
    engine="legacy_translation",
    operations=["filter"],
    subtitle_policy="required",
    instructions=_BUILTIN_TRANSLATION_INSTRUCTIONS,
)


def builtin_presets() -> tuple[PresetView, ...]:
    return (BUILTIN_TRANSLATION_PRESET,)


def builtin_preset(preset_id: str) -> PresetView | None:
    if preset_id == BUILTIN_TRANSLATION_PRESET_ID:
        return BUILTIN_TRANSLATION_PRESET
    return None
