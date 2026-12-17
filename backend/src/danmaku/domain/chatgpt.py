import re
from typing import Literal

from pydantic import BaseModel, Field

ChatGPTEffort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]


class ChatGPTModel(BaseModel):
    slug: str
    display_name: str
    efforts: tuple[ChatGPTEffort, ...] = ()
    default_effort: ChatGPTEffort | None = None
    context_length: int | None = None
    max_output_tokens: int | None = None


class ChatGPTAccount(BaseModel):
    id: str
    label: str
    connected: bool = False
    sharing: bool = False


class ChatGPTStatus(BaseModel):
    accounts: list[ChatGPTAccount]
    active_account: str | None
    login: Literal["idle", "pending", "succeeded", "failed"] = "idle"
    login_message: str = ""
    first_use: bool = False


class ChatGPTCatalog(BaseModel):
    account_id: str | None = None
    state: Literal["idle", "loading", "ready", "failed"] = "idle"
    models: list[ChatGPTModel] = Field(default_factory=list)
    message: str = ""


# https://developers.openai.com/api/docs/guides/reasoning
# Exact aliases only. Models without documented options use the upstream defaults.
_STANDARD = ("low", "medium", "high")
_EXTENDED = (*_STANDARD, "xhigh", "max")
_OPTIONAL_XHIGH = ("none", *_STANDARD, "xhigh")
_REASONING = {
    "gpt-6.2-astra": (_EXTENDED, "medium"),
    "gpt-6.2-sol": (_EXTENDED, "medium"),
    "gpt-6.1-terra": (("none", *_EXTENDED), "medium"),
    "gpt-6.1-sol": (_EXTENDED, "medium"),
    "gpt-6-astra": (_EXTENDED, "medium"),
    "gpt-6-sol": (("none", *_EXTENDED), "medium"),
    "gpt-6-luna": (("none", *_EXTENDED), "medium"),
    "gpt-5.6": (("none", *_EXTENDED), "medium"),
    "gpt-5.5": (_OPTIONAL_XHIGH, "medium"),
    "gpt-5.4": (_OPTIONAL_XHIGH, "none"),
    "gpt-5.4-mini": (_OPTIONAL_XHIGH, "none"),
    "gpt-5.4-nano": (_OPTIONAL_XHIGH, "none"),
    "gpt-5.2": (_OPTIONAL_XHIGH, "none"),
    "gpt-5.1": (("none", *_STANDARD), "none"),
    "gpt-5": (("minimal", *_STANDARD), "medium"),
}


def model_catalog(items: list[dict]) -> list[ChatGPTModel]:
    models = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict) or item.get("visibility") != "list":
            continue
        slug, name = item.get("slug"), item.get("display_name")
        if not isinstance(slug, str) or not slug.strip() or len(slug) > 200 or (
            not isinstance(name, str) or not name.strip() or len(name) > 200
        ):
            raise ValueError("invalid model catalog")
        if slug not in seen:
            efforts, default = _REASONING.get(slug, ((), None))
            context_length = item.get("context_length") if type(item.get("context_length")) is int and item["context_length"] > 0 else None
            max_output = item.get("max_output_tokens") if type(item.get("max_output_tokens")) is int and item["max_output_tokens"] > 0 else None
            models.append(ChatGPTModel(
                slug=slug, display_name=name, efforts=efforts, default_effort=default,
                context_length=context_length, max_output_tokens=max_output,
            ))
            seen.add(slug)
    return sorted(models, key=_generation, reverse=True)


def _generation(model: ChatGPTModel) -> tuple[int, int]:
    match = re.match(r"^(?:chatgpt|gpt)-(\d+)(?:\.(\d+))?(?=[a-z-]|$)", model.slug, re.ASCII)
    return (int(match[1]), int(match[2] or 0)) if match else (-1, -1)
