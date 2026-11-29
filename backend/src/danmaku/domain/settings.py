from typing import Annotated

from pydantic import AfterValidator, BaseModel, Field, StrictBool

from danmaku.domain.analysis import ModelConfigInput, ModelSettings
from danmaku.domain.inputs import REPOST_NOTICE
from danmaku.domain.sending import (
    BilibiliCredential, BilibiliSettingsView, SendIntervalSeconds, SendTiming, SendTimingFields,
)
from danmaku.domain.workbench import Command


REPOST_NOTICE_MAX_LENGTH = 100


def require_repost_notice_text(value: str) -> str:
    if not value.strip():
        raise ValueError("UP主声明弹幕内容不能为空")
    return value


RepostNoticeText = Annotated[str, AfterValidator(require_repost_notice_text)]


class SendingSettings(SendTiming):
    dual_account_enabled: StrictBool = False
    repost_notice_enabled: StrictBool = True
    repost_notice_text: RepostNoticeText = REPOST_NOTICE.text


class SendingSettingsUpdate(SendTimingFields):
    item_min_seconds: SendIntervalSeconds = 5
    item_max_seconds: SendIntervalSeconds = 7
    dual_account_enabled: StrictBool | None = None
    repost_notice_enabled: StrictBool | None = None
    repost_notice_text: Annotated[RepostNoticeText, Field(max_length=REPOST_NOTICE_MAX_LENGTH)] | None = None


class ReviewSettings(Command):
    uncheck_small_by_default: StrictBool = True


class SettingsUpdate(Command):
    bilibili: BilibiliCredential | None = None
    llm: ModelConfigInput | None = None
    review: ReviewSettings | None = None
    sending: SendingSettingsUpdate | None = None


class SettingsView(BaseModel):
    bilibili: BilibiliSettingsView
    llm: ModelSettings
    review: ReviewSettings
    sending: SendingSettings
