import re
from typing import Literal

from pydantic import BaseModel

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


class GoogleCatalog(BaseModel):
    models: list[GoogleModel]


class GoogleRequestOptions(BaseModel):
    thinking_level: GeminiLevel | None = None
    thinking_budget: int | None = None
    thought_text: Literal["summary", "full"] | None = None
    native_schema: bool = True
