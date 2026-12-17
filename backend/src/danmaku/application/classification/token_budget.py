from __future__ import annotations

import json
import math
import random
import secrets
from dataclasses import dataclass
from urllib.parse import urlsplit

from pydantic import SecretStr

from danmaku.application.classification.model import (
    ModelLimits, ModelProvider, TokenCountResult, TokenCountingProvider, estimate_tokens_local,
)
from danmaku.domain.analysis import ModelConfig, Operation
from danmaku.domain.chatgpt import ChatGPTModel
from danmaku.domain.inputs import NormalizedItem
from danmaku.domain.workbench import FirstSample, SampleRecord, SampleSelection

SUBTITLE_WINDOW_PADDING_MS = 60_000
FULL_SUBTITLE_CUE_THRESHOLD = 250
MIN_BATCH_ITEMS = 10


def select_trial_items(items: list[NormalizedItem], sample: SampleSelection | None) -> tuple[list[NormalizedItem], SampleRecord]:
    spec = sample or FirstSample()
    seed = None
    if spec.mode == "first":
        chosen = items[:spec.count]
    elif spec.mode == "random":
        seed = spec.seed if spec.seed is not None else secrets.randbelow(2**31 - 1)
        selected_keys = {item.source_key for item in random.Random(seed).sample(items, min(spec.count, len(items)))}
        chosen = [item for item in items if item.source_key in selected_keys]
    else:
        chosen = [item for item in items if spec.start_ms <= item.time_ms <= spec.end_ms][:spec.max_count]
    record = SampleRecord(
        mode=spec.mode,
        count=getattr(spec, "count", None),
        seed=seed,
        start_ms=getattr(spec, "start_ms", None),
        end_ms=getattr(spec, "end_ms", None),
        max_count=getattr(spec, "max_count", None),
        total_items=len(items),
        sampled_count=len(chosen),
        item_ids=[item.source_key for item in chosen],
    )
    return chosen, record


@dataclass(frozen=True)
class OutputFormatProfile:
    sample_items: list[dict]
    thinking_base: dict[str, int]
    thinking_per_item: dict[str, float]


OUTPUT_FORMAT_PROFILES: dict[Operation, OutputFormatProfile] = {
    "classify": OutputFormatProfile(
        sample_items=[
            {"id": "d1", "category": "other", "evidence": "sufficient"},
            {"id": "d2", "category": "other", "evidence": "sufficient"},
            {"id": "d3", "category": "other", "evidence": "sufficient"},
            {"id": "d4", "category": "other", "evidence": "sufficient"},
            {"id": "d5", "category": "other", "evidence": "sufficient"},
            {"id": "d6", "category": "other", "evidence": "sufficient", "subtitle_or_translation_topic": True},
            {"id": "d7", "category": "translation", "cue_ids": ["zh:c1"], "evidence": "sufficient"},
            {"id": "d8", "category": "translation", "cue_ids": ["ja:c2", "zh:c2"], "evidence": "sufficient"},
            {"id": "d9", "category": "translation", "cue_ids": ["zh:c3"], "evidence": "sufficient", "reason": "意译对应台词"},
            {"id": "d10", "category": "other", "cue_ids": ["zh:c4"], "evidence": "insufficient", "reason": "同期台词与观众吐槽均有一定对应"},
        ],
        thinking_base={"minimal": 400, "low": 900, "medium": 1400, "high": 2000, "xhigh": 3000, "max": 3500},
        thinking_per_item={"minimal": 2.0, "low": 6.0, "medium": 9.0, "high": 12.0, "xhigh": 18.0, "max": 22.0},
    ),
    "process": OutputFormatProfile(
        sample_items=[
            {"id": "d1", "decision": "keep"},
            {"id": "d2", "decision": "keep"},
            {"id": "d3", "decision": "keep"},
            {"id": "d4", "decision": "keep"},
            {"id": "d5", "decision": "keep"},
            {"id": "d6", "decision": "keep"},
            {"id": "d7", "decision": "exclude", "reason": "命中预设排除条件，属于广告或无关引流内容"},
            {"id": "d8", "decision": "exclude", "reason": "与规定筛选标准不符", "cue_ids": ["zh:c1"]},
            {"id": "d9", "decision": "review", "reason": "语义存在歧义，建议人工结合上下文核对", "cue_ids": ["zh:c2"]},
            {"id": "d10", "decision": "exclude", "reason": "符合排除规则"},
        ],
        thinking_base={"minimal": 400, "low": 800, "medium": 1200, "high": 1800, "xhigh": 2600, "max": 3000},
        thinking_per_item={"minimal": 2.0, "low": 5.0, "medium": 8.0, "high": 11.0, "xhigh": 16.0, "max": 20.0},
    ),
}


def resolve_model_limits(
    config: ModelConfig,
    *,
    google_limits: tuple[int | None, int | None] | None = None,
    chatgpt_model: ChatGPTModel | None = None,
) -> ModelLimits:
    if config.provider == "mock":
        return ModelLimits(input_token_limit=128_000, output_token_limit=16_384, source="known_model")

    if config.provider == "google_ai_studio":
        options = config.google_options
        inp = (options.input_token_limit if options else None) or (google_limits[0] if google_limits else None)
        out = (options.output_token_limit if options else None) or (google_limits[1] if google_limits else None)
        if inp and out:
            return ModelLimits(input_token_limit=inp, output_token_limit=out, source="provider_catalog")
        if config.model.startswith("gemma-"):
            return ModelLimits(input_token_limit=inp or 131_072, output_token_limit=out or 8_192, source="known_model")
        return ModelLimits(input_token_limit=inp or 1_048_576, output_token_limit=out or 65_536, source="known_model")

    if config.provider == "chatgpt_subscription":
        if chatgpt_model and chatgpt_model.context_length and chatgpt_model.max_output_tokens:
            return ModelLimits(
                input_token_limit=chatgpt_model.context_length,
                output_token_limit=chatgpt_model.max_output_tokens,
                source="provider_catalog",
            )
        if config.model.startswith(("gpt-6", "gpt-5")):
            return ModelLimits(
                input_token_limit=(chatgpt_model.context_length if chatgpt_model and chatgpt_model.context_length else 400_000),
                output_token_limit=(chatgpt_model.max_output_tokens if chatgpt_model and chatgpt_model.max_output_tokens else 128_000),
                source="known_model",
            )
        return ModelLimits(input_token_limit=128_000, output_token_limit=32_000, source="conservative_default")

    host = urlsplit(config.base_url).hostname if config.base_url else None
    if host == "api.deepseek.com" and config.model == "deepseek-flash":
        if not config.thinking_enabled:
            out_limit = 8_192
        elif config.reasoning_effort == "max":
            out_limit = 128_000
        else:
            out_limit = 64_000
        return ModelLimits(input_token_limit=1_000_000, output_token_limit=out_limit, source="known_model")

    return ModelLimits(input_token_limit=128_000, output_token_limit=8_192, source="conservative_default")


def _thinking_effort_key(config: ModelConfig) -> tuple[str | None, int | None]:
    if config.provider == "mock":
        return None, None
    if config.provider == "google_ai_studio":
        options = config.google_options
        if options is None:
            return ("high" if config.thinking_enabled else None), None
        if options.thinking_budget is not None:
            if options.thinking_budget == 0:
                return None, None
            if options.thinking_budget > 0:
                return "budget", options.thinking_budget
            return "medium", None
        if options.thought_text is None and options.thinking_level is None:
            return None, None
        level = (options.thinking_level or "HIGH").lower()
        return level, None
    if config.provider == "chatgpt_subscription":
        if config.chatgpt_effort in (None, "none"):
            return None, None
        return config.chatgpt_effort, None
    if not config.thinking_enabled:
        return None, None
    return config.reasoning_effort, None


@dataclass(frozen=True)
class OutputEstimate:
    per_item_json_tokens: float
    wrapper_tokens: int
    thinking_base: int
    thinking_per_item: float
    fixed_thinking_budget: int | None
    json_tokens: int
    thinking_tokens: int
    total_output_tokens: int


def _estimate_output_from_samples(
    sample_items: list[dict],
    sample_tokens: int,
    wrapper_tokens: int,
    config: ModelConfig,
    operation: Operation,
    item_count: int,
    *,
    extra_requirements_len: int = 0,
) -> OutputEstimate:
    profile = OUTPUT_FORMAT_PROFILES[operation]
    per_item_json = max(12.0, (sample_tokens - wrapper_tokens) / max(1, len(sample_items)))
    if extra_requirements_len > 200:
        per_item_json *= 1.10

    effort_key, fixed_budget = _thinking_effort_key(config)
    if fixed_budget is not None:
        thinking_base = fixed_budget
        thinking_per_item = 0.0
        thinking_tokens = fixed_budget if item_count > 0 else 0
    elif effort_key is None:
        thinking_base = 0
        thinking_per_item = 0.0
        thinking_tokens = 0
    else:
        thinking_base = profile.thinking_base.get(effort_key, 1500)
        thinking_per_item = profile.thinking_per_item.get(effort_key, 10.0)
        thinking_tokens = int(math.ceil(thinking_base + thinking_per_item * item_count)) if item_count > 0 else 0

    json_tokens = int(math.ceil((wrapper_tokens + per_item_json * item_count) * 1.20)) if item_count > 0 else wrapper_tokens
    return OutputEstimate(
        per_item_json_tokens=per_item_json,
        wrapper_tokens=wrapper_tokens,
        thinking_base=thinking_base,
        thinking_per_item=thinking_per_item,
        fixed_thinking_budget=fixed_budget,
        json_tokens=json_tokens,
        thinking_tokens=thinking_tokens,
        total_output_tokens=json_tokens + thinking_tokens,
    )


def estimate_output_local(
    config: ModelConfig,
    operation: Operation,
    item_count: int,
    *,
    has_subtitles: bool,
    extra_requirements_len: int = 0,
) -> OutputEstimate:
    profile = OUTPUT_FORMAT_PROFILES[operation]
    sample_items = [
        {k: v for k, v in item.items() if has_subtitles or k != "cue_ids"}
        for item in profile.sample_items
    ]
    sample_payload = {"items": sample_items}
    wrapper_payload = {"items": []}
    sample_tokens = estimate_tokens_local(json.dumps(sample_payload, ensure_ascii=False, separators=(",", ":")))
    wrapper_tokens = estimate_tokens_local(json.dumps(wrapper_payload, ensure_ascii=False, separators=(",", ":")))
    return _estimate_output_from_samples(
        sample_items, sample_tokens, wrapper_tokens, config, operation, item_count,
        extra_requirements_len=extra_requirements_len,
    )


async def estimate_output_for_operation(
    provider: ModelProvider,
    config: ModelConfig,
    secret: SecretStr | None,
    operation: Operation,
    item_count: int,
    *,
    has_subtitles: bool,
    extra_requirements_len: int = 0,
) -> OutputEstimate:
    profile = OUTPUT_FORMAT_PROFILES[operation]
    sample_items = [
        {k: v for k, v in item.items() if has_subtitles or k != "cue_ids"}
        for item in profile.sample_items
    ]
    sample_payload = {"items": sample_items}
    wrapper_payload = {"items": []}

    sample_tokens: int | None = None
    wrapper_tokens: int | None = None
    if isinstance(provider, TokenCountingProvider):
        counted = await provider.count_input_tokens(config, secret, operation, "", sample_payload)
        if counted is not None:
            sample_tokens = counted.tokens
            wrapper_counted = await provider.count_input_tokens(config, secret, operation, "", wrapper_payload)
            wrapper_tokens = wrapper_counted.tokens if wrapper_counted is not None else 4

    if sample_tokens is None:
        sample_tokens = estimate_tokens_local(json.dumps(sample_payload, ensure_ascii=False, separators=(",", ":")))
    if wrapper_tokens is None:
        wrapper_tokens = estimate_tokens_local(json.dumps(wrapper_payload, ensure_ascii=False, separators=(",", ":")))

    return _estimate_output_from_samples(
        sample_items, sample_tokens, wrapper_tokens, config, operation, item_count,
        extra_requirements_len=extra_requirements_len,
    )


async def count_input_tokens(
    provider: ModelProvider,
    config: ModelConfig,
    secret: SecretStr | None,
    operation: Operation,
    instructions: str,
    data: dict,
) -> TokenCountResult:
    if isinstance(provider, TokenCountingProvider):
        counted = await provider.count_input_tokens(config, secret, operation, instructions, data)
        if counted is not None:
            return counted
    serialized = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return TokenCountResult(
        tokens=estimate_tokens_local(instructions) + estimate_tokens_local(serialized),
        source="local_estimate",
    )


@dataclass(frozen=True)
class PlannedBatch:
    batch_index: int
    item_keys: list[str]
    subtitle_start_ms: int | None
    subtitle_end_ms: int | None
    track_hints: dict[str, str] | None
    estimated_input_tokens: int


def slice_subtitles_for_window(
    cues: list[dict],
    start_ms: int | None,
    end_ms: int | None,
    required_ids: set[str],
) -> list[dict]:
    if start_ms is None or end_ms is None:
        return cues
    return [
        cue for cue in cues
        if cue["id"] in required_ids or (cue["end_ms"] >= start_ms and cue["start_ms"] <= end_ms)
    ]


def build_batch_payload(
    items: list[NormalizedItem],
    foreign_cues: list[dict],
    chinese_cues: list[dict],
    track_hints: dict[str, str],
    *,
    generic_filter: bool,
) -> tuple[dict, dict[str, str], set[str]]:
    keys: dict[str, str] = {}
    # Current prompt versions expect these model-facing subtitle keys.
    if generic_filter:
        payload: dict = {"items": []}
        if foreign_cues:
            payload["japanese_subtitles"] = foreign_cues
        if chinese_cues:
            payload["chinese_subtitles"] = chinese_cues
    else:
        payload = {"japanese_subtitles": foreign_cues, "chinese_subtitles": chinese_cues, "items": []}

    for index, item in enumerate(items, start=1):
        alias = f"d{index}"
        keys[alias] = item.source_key
        entry: dict = {"id": alias, "time_ms": item.time_ms, "text": item.text}
        if not generic_filter and (track_cue := track_hints.get(item.source_key)):
            entry["subtitle_track_cue_id"] = track_cue
        payload["items"].append(entry)
    cue_ids = {cue["id"] for cue in foreign_cues + chinese_cues}
    return payload, keys, cue_ids


def plan_analysis_batches(
    items: list[NormalizedItem],
    foreign_cues: list[dict],
    chinese_cues: list[dict],
    track_hints: dict[str, str],
    instructions: str,
    limits: ModelLimits,
    output_estimate: OutputEstimate,
    *,
    generic_filter: bool,
) -> list[PlannedBatch]:
    if not items:
        return []

    safe_output_cap = max(512, int(limits.output_token_limit * 0.70))
    safe_context_cap = max(1024, int(limits.input_token_limit * 0.80))
    thinking_reserve = output_estimate.fixed_thinking_budget or output_estimate.thinking_base
    available_output = max(256, safe_output_cap - thinking_reserve - output_estimate.wrapper_tokens)
    per_item_output = (
        output_estimate.per_item_json_tokens * 1.20
        + (0.0 if output_estimate.fixed_thinking_budget is not None else output_estimate.thinking_per_item)
    )
    max_items = max(MIN_BATCH_ITEMS, int(available_output / max(1.0, per_item_output)))

    instruction_tokens = estimate_tokens_local(instructions)
    total_cues = len(foreign_cues) + len(chinese_cues)
    all_cues_tokens = (
        estimate_tokens_local(json.dumps(foreign_cues, ensure_ascii=False, separators=(",", ":")))
        + estimate_tokens_local(json.dumps(chinese_cues, ensure_ascii=False, separators=(",", ":")))
    )
    keep_full_subtitles = total_cues <= FULL_SUBTITLE_CUE_THRESHOLD and all_cues_tokens <= int(safe_context_cap * 0.25)

    batches: list[PlannedBatch] = []
    start = 0
    total = len(items)
    while start < total:
        size = min(max_items, total - start)
        while True:
            chunk = items[start:start + size]
            if keep_full_subtitles:
                sub_start = None
                sub_end = None
                ja_slice = foreign_cues
                zh_slice = chinese_cues
            else:
                min_t = min(item.time_ms for item in chunk)
                max_t = max(item.time_ms for item in chunk)
                sub_start = max(0, min_t - SUBTITLE_WINDOW_PADDING_MS)
                sub_end = max_t + SUBTITLE_WINDOW_PADDING_MS
                required_ids = {
                    track_hints[item.source_key] for item in chunk if item.source_key in track_hints
                }
                ja_slice = slice_subtitles_for_window(foreign_cues, sub_start, sub_end, required_ids)
                zh_slice = slice_subtitles_for_window(chinese_cues, sub_start, sub_end, required_ids)

            chunk_hints = {
                item.source_key: track_hints[item.source_key]
                for item in chunk if item.source_key in track_hints
            }
            payload, _, _ = build_batch_payload(
                chunk, ja_slice, zh_slice, chunk_hints, generic_filter=generic_filter,
            )
            est_input = instruction_tokens + estimate_tokens_local(
                json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            )
            est_json_out = int(math.ceil((output_estimate.wrapper_tokens + output_estimate.per_item_json_tokens * size) * 1.20))
            est_think = (
                output_estimate.fixed_thinking_budget
                if output_estimate.fixed_thinking_budget is not None
                else int(math.ceil(output_estimate.thinking_base + output_estimate.thinking_per_item * size))
            )
            est_out = est_json_out + est_think
            fits = est_input + est_out <= safe_context_cap and est_out <= int(limits.output_token_limit * 0.78)
            if fits or size <= MIN_BATCH_ITEMS:
                batches.append(PlannedBatch(
                    batch_index=len(batches),
                    item_keys=[item.source_key for item in chunk],
                    subtitle_start_ms=sub_start,
                    subtitle_end_ms=sub_end,
                    track_hints=chunk_hints or None,
                    estimated_input_tokens=est_input,
                ))
                start += size
                break
            size = max(MIN_BATCH_ITEMS, size // 2)
    return batches
