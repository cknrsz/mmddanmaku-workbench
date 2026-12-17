import re
from dataclasses import dataclass
from typing import Protocol

from pydantic import SecretStr

from danmaku.domain.google_ai import GOOGLE_MODEL_ID, GoogleModel, GoogleRequestOptions, GoogleThinking
from danmaku.domain.workbench import WorkbenchError


class GoogleCatalogSource(Protocol):
    async def list_models(self, key: SecretStr) -> list[dict]: ...


GEMMA_MODELS = frozenset({"gemma-4-31b-it", "gemma-4-26b-a4b-it"})
_GEMINI_TEXT = re.compile(
    r"gemini-(?:(?:\d+(?:\.\d+)?-(?:pro|flash(?:-lite)?|carbon|argon|neon|hydrogen)"
    r"(?:-(?:preview|exp)(?:-\d{2,4}-\d{2,4})?|-\d{3})?)|(?:pro|flash(?:-lite)?)-latest)"
)
_REROUTED = frozenset({"gemini-2.5-pro", "gemini-2.5-flash", "gemini-3.5-flash", "gemini-3.7-flash"})
_THREE = ("low", "medium", "high")
_FOUR = ("minimal", *_THREE)
# Gemini Developer API thinking guide and GenerateContent reference.
_LEVELS: dict[str, tuple[tuple[GoogleThinking, ...], GoogleThinking]] = {
    "gemini-4-carbon": (_THREE, "medium"),
    "gemini-4-argon": (_THREE, "medium"),
    "gemini-4-neon": ((*_THREE, "xhigh"), "high"),
    "gemini-4-hydrogen": ((*_THREE, "xhigh"), "high"),
    "gemini-3.8-flash": (_THREE, "medium"),
    "gemini-3.6-flash": (_FOUR, "medium"),
    "gemini-3.5-flash-lite": (_FOUR, "minimal"),
    "gemini-3.1-pro-preview": (_THREE, "high"),
    "gemini-3.1-flash-lite": (_FOUR, "minimal"),
    "gemini-3-flash-preview": (_FOUR, "high"),
}
_FLASH_LITE_BUDGETS = {"off": 0, "auto": -1, "low": 1024, "medium": 4096, "high": 8192}


@dataclass(frozen=True)
class GoogleCapability:
    model: GoogleModel
    supports_summary: bool = False

    def resolve(self, effort: GoogleThinking | None) -> tuple[GoogleThinking, GoogleRequestOptions]:
        effort = effort or self.model.default_effort
        if effort not in self.model.efforts:
            raise WorkbenchError(422, "google_thinking_invalid", "所选模型不支持此思考设置")
        mode = self.model.thinking_mode
        limits = {
            "input_token_limit": self.model.input_token_limit,
            "output_token_limit": self.model.output_token_limit,
        }
        if mode == "gemma":
            return effort, GoogleRequestOptions(
                thinking_level={"off": "MINIMAL", "high": "HIGH"}.get(effort),
                thought_text=None if effort == "off" else "full", native_schema=False, **limits,
            )
        if mode == "optional":
            return effort, GoogleRequestOptions(
                thinking_budget=_FLASH_LITE_BUDGETS[effort], thought_text=None if effort == "off" else "summary",
                **limits,
            )
        return effort, GoogleRequestOptions(
            thinking_level=effort.upper() if mode == "required" else None,
            thought_text="summary" if self.supports_summary else None, **limits,
        )


def _positive_int(value: object) -> int | None:
    return value if type(value) is int and value > 0 else None


def supported_models(entries: list[dict]) -> dict[str, GoogleCapability]:
    models: dict[str, GoogleCapability] = {}
    for entry in entries:
        name, methods = entry.get("name"), entry.get("supportedGenerationMethods")
        if not isinstance(name, str) or not name.startswith("models/"):
            continue
        model_id = name.removeprefix("models/")
        if not GOOGLE_MODEL_ID.fullmatch(model_id) or not isinstance(methods, list) or "generateContent" not in methods:
            continue
        label = entry.get("displayName")
        display_name = label if isinstance(label, str) and label.strip() else model_id
        thinking = entry.get("thinking")
        input_limit = _positive_int(entry.get("inputTokenLimit"))
        output_limit = _positive_int(entry.get("outputTokenLimit"))
        if model_id in GEMMA_MODELS:
            model = GoogleModel(id=model_id, display_name=display_name, thinking_mode="gemma",
                                efforts=("default", "off", "high"), default_effort="default",
                                input_token_limit=input_limit, output_token_limit=output_limit)
        elif not _GEMINI_TEXT.fullmatch(model_id) or model_id in _REROUTED:
            continue
        elif thinking is False:
            model = GoogleModel(id=model_id, display_name=display_name, thinking_mode="none",
                                efforts=("default",), default_effort="default",
                                input_token_limit=input_limit, output_token_limit=output_limit)
        elif model_id == "gemini-2.5-flash-lite":
            model = GoogleModel(id=model_id, display_name=display_name, thinking_mode="optional",
                                efforts=tuple(_FLASH_LITE_BUDGETS), default_effort="off",
                                input_token_limit=input_limit, output_token_limit=output_limit)
        elif model_id in _LEVELS:
            efforts, default = _LEVELS[model_id]
            model = GoogleModel(id=model_id, display_name=display_name, thinking_mode="required",
                                efforts=efforts, default_effort=default,
                                input_token_limit=input_limit, output_token_limit=output_limit)
        else:
            model = GoogleModel(id=model_id, display_name=display_name, thinking_mode="default",
                                efforts=("default",), default_effort="default",
                                input_token_limit=input_limit, output_token_limit=output_limit)
        models[model_id] = GoogleCapability(model, model.thinking_mode == "required" or thinking is True)
    return models
