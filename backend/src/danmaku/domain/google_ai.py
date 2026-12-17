import re
from typing import Literal

from pydantic import BaseModel, model_serializer

GOOGLE_API = "https://generativelanguage.googleapis.com/v1beta"
GOOGLE_CREDENTIAL = f"google_ai_studio:{GOOGLE_API}"
GOOGLE_MODEL_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,199}")
GoogleThinking = Literal["default", "off", "auto", "minimal", "low", "medium", "high", "xhigh"]
GeminiLevel = Literal["MINIMAL", "LOW", "MEDIUM", "HIGH", "XHIGH"]


class GoogleModel(BaseModel):
    id: str
    display_name: str
    thinking_mode: Literal["required", "optional", "none", "default", "gemma"]
    efforts: tuple[GoogleThinking, ...]
    default_effort: GoogleThinking
    input_token_limit: int | None = None
    output_token_limit: int | None = None

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        data = handler(self)
        if self.input_token_limit is None:
            data.pop("input_token_limit", None)
        if self.output_token_limit is None:
            data.pop("output_token_limit", None)
        return data


class GoogleCatalog(BaseModel):
    models: list[GoogleModel]


class GoogleRequestOptions(BaseModel):
    thinking_level: GeminiLevel | None = None
    thinking_budget: int | None = None
    thought_text: Literal["summary", "full"] | None = None
    native_schema: bool = True
    input_token_limit: int | None = None
    output_token_limit: int | None = None
