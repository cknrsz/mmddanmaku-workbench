from __future__ import annotations

import asyncio
import json
import logging
import re
from urllib.parse import urlsplit

from pydantic import SecretStr, ValidationError

from danmaku.application.classification.console import AnalysisConsoles, ConsoleRun
from danmaku.application.classification.model import (
    ModelFailure, ModelProvider, StreamingModelProvider, SummaryParameterRejected, SummaryStreamingModelProvider,
    TokenCountResult, TokenCountingProvider, UsageTrackingModelProvider, estimate_tokens_local,
)
from danmaku.application.classification.prompts import (
    PROMPTS, build_classify_instructions, build_generic_filter_instructions, subtitle_data,
)
from danmaku.application.classification.settings import Settings, require_config
from danmaku.application.classification.subtitle_track import SubtitleEntry, subtitle_track_hints
from danmaku.application.classification.presets import resolve_preset_snapshot
from danmaku.application.classification.reuse import find_reusable_analysis
from danmaku.application.projects import require_project, require_snapshot
from danmaku.application.tasks.service import BatchError, Tasks
from danmaku.application.tasks.state import require_task
from danmaku.application.classification.token_budget import (
    build_batch_payload, count_input_tokens, estimate_output_for_operation, plan_analysis_batches,
    resolve_model_limits, select_trial_items, slice_subtitles_for_window,
)
from danmaku.diagnostics import event
from danmaku.application.pagination import decode_cursor, encode_cursor, page, valid_creation_cursor
from danmaku.application.ports import UnitOfWork
from danmaku.domain.analysis import (
    ANALYSIS_STOPPED, ANALYSIS_TIMEOUT_SECONDS, PROCESS_PROTOCOL_VERSION, PROMPT_VERSION, AnalysisConsole,
    AnalysisInput, AnalysisOutput, AnalysisPreflightRequest, AnalysisPreflightResponse, AnalysisRun, Categories,
    Category, Classification, ConsoleStatus, FilterDecisions, ModelConfig, Operation, ReasoningSummary, TrialCounts,
    TrialItem, TrialRunResult,
)
from danmaku.domain.inputs import Cue
from danmaku.domain.presets import PresetSnapshot
from danmaku.domain.workbench import (
    AnalysisCheckpoint, ErrorInfo, FirstSample, Page, Principal, Task, TaskRecord, TokenUsage, WorkbenchError,
)
from unicodedata import category as unicode_category


# Prompt constants & builders are imported from prompts.py.

FAILURES = {
    "llm_invalid_response": "模型返回的分类格式或条目对应关系无效，未保存分类结果",
    "llm_context_limit": "所选字幕和弹幕超出模型的输入或输出上限，请选用容量更大的模型",
    "llm_credential_rejected": "模型服务拒绝 API 密钥，请更新该端点的密钥后恢复",
    "llm_request_rejected": "模型服务拒绝请求，请核对模型与端点",
    "llm_rate_limited": "模型服务限流",
    "llm_network": "无法连接模型服务",
    "llm_dns": "无法解析模型 API 的域名",
    "llm_connection_refused": "模型 API 拒绝了网络连接，请核对端口和服务状态",
    "llm_connect_timeout": "连接模型 API 超时",
    "llm_connection_interrupted": "与模型 API 的连接中断或返回了无效的 HTTP 响应",
    "llm_tls": "与模型 API 建立 TLS 连接失败",
    "llm_tls_certificate": "模型 API 的 TLS 证书验证失败",
    "llm_timeout": "等待完整分类结果超时",
    "llm_unavailable": "模型服务暂不可用",
    "chatgpt_reconnect": "请重新登录此分析所用的 ChatGPT 账户，再继续分析",
    "chatgpt_token_rejected": "ChatGPT 未接受当前授权，请重新登录后继续分析",
    "chatgpt_usage_limit": "已达到 ChatGPT 用量限制，请在 ChatGPT 中管理用量后继续分析",
    "chatgpt_temporary": "ChatGPT 订阅推理暂不可用",
    "chatgpt_ineligible": "当前 ChatGPT 账户或工作区无法使用订阅进行分析",
    "chatgpt_permission": "ChatGPT 拒绝了订阅请求，请检查账户权限和所在地区",
    "chatgpt_unsupported": "所选 ChatGPT 模型不支持此分析请求",
    "chatgpt_model_unavailable": "所选 ChatGPT 模型已不可用，请保存新模型后发起分析",
    "google_model_unavailable": "所选 Google AI Studio 模型已不可用，请保存新模型后发起分析",
}


def _model_failure_message(message: str, failure: ModelFailure) -> str:
    if failure.http_status is not None:
        message = f"{message}（HTTP {failure.http_status}）"
    if failure.detail:
        message = f"{message}\n{failure.detail}"
    return message


# _build_generic_filter_instructions moved to prompts.py.


def _filter_decisions(response: object, keys: dict[str, str], cue_ids: set[str]) -> list[Classification]:
    try:
        parsed = FilterDecisions.model_validate(response)
        parsed.model_dump_json()
    except (ValidationError, ValueError):
        raise ModelFailure("llm_invalid_response") from None
    seen = set()
    results = []
    for item in parsed.items:
        if item.id not in keys or item.id in seen:
            raise ModelFailure("llm_invalid_response")
        citations = item.cue_ids
        if len(set(citations)) != len(citations) or not cue_ids.issuperset(citations):
            raise ModelFailure("llm_invalid_response")
        seen.add(item.id)
        results.append(Classification(
            id=keys[item.id],
            result_kind="generic_filter",
            protocol_version=PROCESS_PROTOCOL_VERSION,
            decision=item.decision,
            reason=item.reason,
            cue_ids=citations,
            diagnostic="needs_review" if item.decision == "review" else None,
        ))
    if len(seen) != len(keys):
        raise ModelFailure("llm_invalid_response")
    return results


def _categories(
    response: object, keys: dict[str, str], cue_ids: set[str], punctuation_ids: set[str],
    track_hints: dict[str, str], *, allow_uncertain_cue_cleanup: bool,
) -> list[Classification]:
    if isinstance(response, dict) and response.keys() == {"type", "items"} and response["type"] == "json_object":
        response = {"items": response["items"]}
    try:
        parsed = Categories.model_validate(response)
        parsed.model_dump_json()
    except (ValidationError, ValueError):
        raise ModelFailure("llm_invalid_response") from None
    seen = set()
    results = []
    for item in parsed.items:
        if item.id not in keys or item.id in seen:
            raise ModelFailure("llm_invalid_response")
        uncertain = item.evidence == "insufficient"
        citations = item.cue_ids
        if allow_uncertain_cue_cleanup and uncertain and item.id not in punctuation_ids:
            citations = list(dict.fromkeys(cue for cue in citations if cue in cue_ids))
        elif len(set(citations)) != len(citations) or not cue_ids.issuperset(citations):
            raise ModelFailure("llm_invalid_response")
        seen.add(item.id)
        if item.id in punctuation_ids:
            results.append(Classification(id=keys[item.id], category="other"))
            continue
        if (item.translation_request or item.subtitle_or_translation_topic) and (item.category != "other" or uncertain):
            raise ModelFailure("llm_invalid_response")
        if item.category == "translation" and not uncertain and not citations:
            raise ModelFailure("llm_invalid_response")
        diagnostic = "needs_review" if uncertain else None
        if item.translation_request:
            diagnostic = "translation_request"
        if item.subtitle_or_translation_topic:
            diagnostic = "subtitle_or_translation_topic"
        reason = item.reason
        if track_cue := track_hints.get(item.id):
            if item.category == "other" and diagnostic is None:
                diagnostic = "needs_review"
                reason = "同样式弹幕与同期字幕逐句吻合，模型判为其他" + (f"。模型理由：{reason}" if reason else "")
                citations = [track_cue, *(cue for cue in citations if cue != track_cue)][:60]
            elif uncertain and not citations:
                citations = [track_cue]
        results.append(Classification(
            id=keys[item.id], category="other" if uncertain else item.category,
            reason=reason, cue_ids=citations, diagnostic=diagnostic,
        ))
    if len(seen) != len(keys):
        raise ModelFailure("llm_invalid_response")
    return results


def _punctuation_only(text: str) -> bool:
    return bool(text.strip()) and all(
        character.isspace() or unicode_category(character).startswith("P") for character in text
    )


_subtitle_data = subtitle_data


class Analyze:
    def __init__(self, database: UnitOfWork, settings: Settings, providers: dict[str, ModelProvider], tasks: Tasks):
        self.database = database
        self.settings = settings
        self.providers = providers
        self.tasks = tasks
        self.consoles = AnalysisConsoles()
        self.running: dict[str, asyncio.Task[AnalysisOutput]] = {}
        self._provider_locks: dict[str, asyncio.Semaphore] = {}
        self._preflight_cache: dict[str, tuple[int, str]] = {}

    def _provider_semaphore(self, config: ModelConfig) -> asyncio.Semaphore:
        if config.provider == "mock":
            key, limit = "mock", 8
        elif config.provider == "openai_compatible":
            host = urlsplit(config.base_url).hostname if config.base_url else ""
            key, limit = f"openai_compatible:{host or ''}", 2
        elif config.provider == "chatgpt_subscription":
            key, limit = f"chatgpt_subscription:{config.chatgpt_account_id or ''}", 2
        else:
            key, limit = config.provider, 2
        semaphore = self._provider_locks.get(key)
        if semaphore is None:
            semaphore = self._provider_locks[key] = asyncio.Semaphore(limit)
        return semaphore

    @staticmethod
    def _preflight_cache_key(
        owner_id: str, snapshot_id: str, subtitle_id: str | None, foreign_id: str | None,
        config_version: int, preset_id: str | None, preset_version: int | None,
        run_requirements: str, sample_key: str,
    ) -> str:
        return json.dumps([
            owner_id, snapshot_id, subtitle_id, foreign_id, config_version,
            preset_id, preset_version, run_requirements, sample_key,
        ], separators=(",", ":"))

    async def preflight(
        self, actor: Principal, project_id: str, command: AnalysisPreflightRequest,
    ) -> AnalysisPreflightResponse:
        def load_inputs():
            with self.database() as repository:
                require_project(repository, actor, project_id)
                snapshot = require_snapshot(repository, project_id, command.snapshot_id)
                if snapshot.state != "complete":
                    raise WorkbenchError(409, "snapshot_incomplete", "弹幕快照尚未完成")
                preset = (
                    resolve_preset_snapshot(repository, actor.id, command.preset_id, command.preset_version)
                    if command.preset_id is not None else None
                )
                policy = preset.subtitle_policy if preset is not None else "required"
                chinese_id = None if policy == "none" else command.subtitle_version_id
                foreign_id = None if policy == "none" else command.foreign_subtitle_version_id
                if policy == "required" and chinese_id is None and foreign_id is None:
                    raise WorkbenchError(422, "subtitle_required", "请至少选择一份中文或外语字幕")
                if chinese_id is not None and chinese_id == foreign_id:
                    raise WorkbenchError(422, "subtitle_versions_match", "请选择不同的外语原文和中文字幕")
                for version_id in (chinese_id, foreign_id):
                    if version_id is None:
                        continue
                    subtitle = repository.subtitle(project_id, version_id)
                    if subtitle is None:
                        raise WorkbenchError(404, "subtitle_not_found", "找不到字幕版本")
                    if not subtitle.cue_count:
                        raise WorkbenchError(422, "subtitle_empty", "所选字幕需要包含对白")
                config = require_config(repository, actor.id, command.llm_config_version)
                if command.reasoning_effort is not None:
                    if not config.supports_reasoning_effort:
                        raise WorkbenchError(422, "reasoning_effort_unsupported", "当前模型配置无法设置思考强度")
                    config = config.model_copy(update={"reasoning_effort": command.reasoning_effort})

                items = repository.analysis_source_items(snapshot.id)
                sample_record = None
                if command.trial:
                    items, sample_record = select_trial_items(items, command.sample)
                    if not items:
                        raise WorkbenchError(422, "sample_empty", "当前抽样范围内没有可试运行的弹幕")

                generic_filter = preset is not None and preset.engine == "generic"
                allow_subtitles = not generic_filter or (preset is not None and preset.subtitle_policy != "none")
                foreign = (
                    _subtitle_data(repository.cues(foreign_id), "ja")
                    if allow_subtitles and foreign_id else []
                )
                chinese = []
                if allow_subtitles and chinese_id:
                    chinese_version = repository.subtitle(project_id, chinese_id)
                    assert chinese_version is not None
                    chinese = _subtitle_data(
                        repository.cues(chinese_id), "zh", deduplicate=chinese_version.format in ("ass", "txt"),
                    )
                return config, preset, generic_filter, items, foreign, chinese, chinese_id, foreign_id, sample_record

        config, preset, generic_filter, items, foreign, chinese, chinese_id, foreign_id, sample_record = (
            await asyncio.to_thread(load_inputs)
        )
        operation: Operation = "process" if generic_filter else "classify"
        if config.provider == "chatgpt_subscription":
            secret = await self.settings.chatgpt_secret(actor.id, config)
        else:
            secret = await asyncio.to_thread(self.settings.secret, actor.id, config)

        provider = self.providers[config.provider]
        google_limits = None
        if config.provider == "google_ai_studio":
            opts = config.google_options
            if (opts is None or opts.input_token_limit is None or opts.output_token_limit is None) and secret is not None:
                getter = getattr(provider, "get_model_limits", None)
                if callable(getter):
                    google_limits = await getter(secret, config.model)
        chatgpt_model = None
        if config.provider == "chatgpt_subscription":
            chatgpt_model = next(
                (entry for entry in self.settings.chatgpt.catalog(actor.id).models if entry.slug == config.model),
                None,
            )
        limits = resolve_model_limits(config, google_limits=google_limits, chatgpt_model=chatgpt_model)

        track_hints = {} if generic_filter else subtitle_track_hints(chinese, items)
        payload, _, cue_ids = build_batch_payload(items, foreign, chinese, track_hints, generic_filter=generic_filter)
        run_requirements = command.run_requirements or ""
        if generic_filter:
            assert preset is not None
            instructions = build_generic_filter_instructions(preset, run_requirements, bool(cue_ids))
            extra_len = len(preset.instructions) + len(run_requirements)
        else:
            instructions = build_classify_instructions(PROMPT_VERSION, config, run_requirements)
            extra_len = len(config.extra_requirements) + len(run_requirements)

        try:
            input_count = await count_input_tokens(provider, config, secret, operation, instructions, payload)
        except ModelFailure as exc:
            if config.provider == "chatgpt_subscription" and exc.code == "chatgpt_token_rejected":
                secret = await self.settings.chatgpt_secret(actor.id, config, secret)
                input_count = await count_input_tokens(provider, config, secret, operation, instructions, payload)
            else:
                serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
                input_count = TokenCountResult(
                    tokens=estimate_tokens_local(instructions) + estimate_tokens_local(serialized),
                    source="local_estimate",
                )

        if not command.trial:
            cache_key = self._preflight_cache_key(
                actor.id, command.snapshot_id, chinese_id, foreign_id, config.version,
                preset.preset_id if preset else None, preset.version if preset else None,
                run_requirements, "",
            )
            if len(self._preflight_cache) >= 64:
                self._preflight_cache.pop(next(iter(self._preflight_cache)))
            self._preflight_cache[cache_key] = (input_count.tokens, input_count.source)

        output_est = await estimate_output_for_operation(
            provider, config, secret, operation, len(items),
            has_subtitles=bool(cue_ids), extra_requirements_len=extra_len,
        )
        total_est = input_count.tokens + output_est.total_output_tokens
        exceeds_context = total_est > int(limits.input_token_limit * 0.90)
        exceeds_output = output_est.total_output_tokens > int(limits.output_token_limit * 0.80)
        would_exceed = bool(items) and (exceeds_context or exceeds_output)

        batches = plan_analysis_batches(
            items, foreign, chinese, track_hints, instructions, limits, output_est,
            generic_filter=generic_filter,
        ) if items else []
        recommended_batch_count = max(1, len(batches))
        recommended_batch_item_limit = max((len(batch.item_keys) for batch in batches), default=None)

        warnings: list[str] = []
        if exceeds_output:
            warnings.append(
                f"预计单次输出（含推理预留）约 {output_est.total_output_tokens:,} tokens，"
                f"接近或超过当前模型单次输出上限（{limits.output_token_limit:,} tokens），可能发生输出截断。"
            )
        if exceeds_context:
            warnings.append(
                f"预计总上下文（输入 + 输出）约 {total_est:,} tokens，"
                f"接近或超过当前模型上下文窗口（{limits.input_token_limit:,} tokens）。"
            )
        if limits.source == "conservative_default":
            warnings.append(
                f"当前兼容端点未提供容量参数，已按保守上限（上下文 {limits.input_token_limit:,} / "
                f"输出 {limits.output_token_limit:,}）进行评估。"
            )
        if input_count.source == "local_estimate":
            warnings.append("当前模型未提供在线计数接口（或计数接口暂不可用），输入 Token 为本地校准估算值。")

        return AnalysisPreflightResponse(
            item_count=len(items),
            model=config.model,
            provider=config.provider,
            operation=operation,
            input_tokens=input_count.tokens,
            input_source=input_count.source,
            estimated_json_output_tokens=output_est.json_tokens,
            estimated_thinking_tokens=output_est.thinking_tokens,
            estimated_output_tokens=output_est.total_output_tokens,
            estimated_total_tokens=total_est,
            context_limit=limits.input_token_limit,
            output_limit=limits.output_token_limit,
            limit_source=limits.source,
            exceeds_output_limit=exceeds_output,
            exceeds_context_limit=exceeds_context,
            would_exceed=would_exceed,
            recommended_batch_count=recommended_batch_count,
            recommended_batch_item_limit=recommended_batch_item_limit,
            warnings=warnings,
        )

    async def stop(self, actor: Principal, task_id: str) -> Task:
        task = await asyncio.to_thread(self.tasks.stop_analysis, actor, task_id)
        if task.error == ANALYSIS_STOPPED:
            work = self.running.get(task_id)
            if work is not None:
                if not work.cancelling():
                    work.cancel()
                await asyncio.wait({work})
        return task

    def list(
        self, actor: Principal, project_id: str, cursor: str | None, limit: int, *, reviewable: bool = False,
    ) -> Page[AnalysisRun]:
        with self.database() as repository:
            require_project(repository, actor, project_id)
            if not reviewable:
                scope = ["runs", actor.id, project_id]
                results = repository.runs(project_id, decode_cursor(scope, cursor), limit + 1)
                return page(scope, results, limit)

            scope = ["reviewable-runs-by-creation", actor.id, project_id]
            after = decode_cursor(scope, cursor, valid_id=valid_creation_cursor)
            runs = repository.reviewable_runs(project_id, int(after) if after else None, limit + 1)
        next_cursor = encode_cursor(scope, str(runs[limit - 1][0])) if len(runs) > limit else None
        return Page(items=[run for _, run in runs[:limit]], next_cursor=next_cursor)

    def reusable(self, actor: Principal, project_id: str, snapshot_id: str):
        with self.database() as repository:
            require_project(repository, actor, project_id)
            snapshot = require_snapshot(repository, project_id, snapshot_id)
            reuse = find_reusable_analysis(repository, actor.id, snapshot)
            return reuse.candidate if reuse else None

    def get(self, actor: Principal, project_id: str, run_id: str) -> AnalysisRun:
        with self.database() as repository:
            require_project(repository, actor, project_id)
            run = repository.run(project_id, run_id)
            if run is None:
                raise WorkbenchError(404, "run_not_found", "找不到分析运行")
        return run

    def trial_items(self, actor: Principal, project_id: str, run_id: str) -> TrialRunResult:
        with self.database() as repository:
            require_project(repository, actor, project_id)
            run = repository.run(project_id, run_id)
            if run is None:
                raise WorkbenchError(404, "run_not_found", "找不到分析运行")
            if not run.trial:
                raise WorkbenchError(409, "not_trial_run", "该运行不是试运行")
            snapshot = repository.snapshot(project_id, run.snapshot_id)
            items = repository.analysis_source_items(run.snapshot_id)
            allowed = set(run.sample.item_ids) if run.sample is not None else None
            if allowed is not None:
                items = [item for item in items if item.source_key in allowed]
            raw_results = repository.classification_data(run.id)
            cues_by_id: dict[str, Cue] = {}
            if run.subtitle_version_id:
                for cue in repository.cues(run.subtitle_version_id):
                    prefix = "zh:" if (
                        run.foreign_subtitle_version_id or run.strategy in {"single_subtitle", "skipped", "generic_filter"}
                    ) else ""
                    cues_by_id[f"{prefix}{cue.id}"] = cue.model_copy(update={"id": f"{prefix}{cue.id}"})
            if run.foreign_subtitle_version_id:
                for cue in repository.cues(run.foreign_subtitle_version_id):
                    cid = f"ja:{cue.id}"
                    cues_by_id[cid] = cue.model_copy(update={"id": cid})
        counts = TrialCounts(total=len(items))
        trial_rows: list[TrialItem] = []
        for item in items:
            raw = raw_results.get(item.source_key)
            classification = Classification.model_validate(raw) if raw else None
            if classification is not None:
                if classification.result_kind == "generic_filter":
                    if classification.decision == "keep":
                        counts.keep += 1
                    elif classification.decision == "exclude":
                        counts.exclude += 1
                    elif classification.decision == "review":
                        counts.review += 1
                        counts.needs_review += 1
                else:
                    if classification.diagnostic == "needs_review":
                        counts.needs_review += 1
                    elif classification.category == "translation":
                        counts.translation += 1
                    elif classification.category == "other":
                        counts.other += 1
            evidence = [
                cues_by_id[cid] for cid in (classification.cue_ids if classification else []) if cid in cues_by_id
            ]
            trial_rows.append(TrialItem(
                item_id=item.source_key,
                time_ms=item.time_ms,
                text=item.text,
                color_rgb=item.color_rgb,
                font_size=item.font_size,
                mode=item.mode,
                source_name=snapshot.item_origin(item.source_key) if snapshot else None,
                classification=classification,
                evidence_cues=evidence,
            ))
        return TrialRunResult(run=run, counts=counts, items=trial_rows)

    def results(
        self, actor: Principal, project_id: str, run_id: str, cursor: str | None, limit: int,
    ) -> Page[Classification]:
        scope = ["classifications", actor.id, project_id, run_id]
        with self.database() as repository:
            require_project(repository, actor, project_id)
            if repository.run(project_id, run_id) is None:
                raise WorkbenchError(404, "run_not_found", "找不到分析运行")
            after = decode_cursor(
                scope, cursor, valid_id=lambda key: bool(re.match(r"(?:[0-9a-f]{32}:)?(?:id|segment):", key)),
            )
            results = repository.classifications(run_id, after, limit + 1)
        return page(scope, results, limit)

    def _prepare(
        self, run_id: str, batch_index: int | None = None,
    ) -> tuple[AnalysisInput, dict, dict[str, str], set[str]]:
        with self.database() as repository:
            record = repository.task(run_id)
            if record is None or record.task.error == ANALYSIS_STOPPED:
                raise BatchError(ANALYSIS_STOPPED)
            run = repository.analysis_input(run_id)
            generic_filter = run.strategy == "generic_filter"
            if not generic_filter and run.prompt_version not in PROMPTS:
                raise BatchError(ErrorInfo(code="llm_legacy_run", message="此任务使用旧版分析，请选择字幕后重新分析"))
            foreign = []
            chinese = []
            allow_subtitles = not generic_filter or (run.preset is not None and run.preset.subtitle_policy != "none")
            if allow_subtitles and run.foreign_subtitle_version_id:
                foreign = _subtitle_data(repository.cues(run.foreign_subtitle_version_id), "ja")
            if allow_subtitles and run.subtitle_version_id:
                chinese_version = repository.subtitle(run.project_id, run.subtitle_version_id)
                assert chinese_version is not None  # Validated when the run is created.
                chinese = _subtitle_data(
                    repository.cues(run.subtitle_version_id), "zh", deduplicate=chinese_version.format in ("ass", "txt"),
                )
            batch_spec = repository.analysis_batch(run_id, batch_index) if batch_index is not None else None
            if batch_spec is not None:
                items = repository.analysis_source_items_by_keys(run.snapshot_id, batch_spec["item_keys"])
                track_hints = batch_spec.get("track_hints") or {}
                required_ids = set(track_hints.values())
                foreign = slice_subtitles_for_window(
                    foreign, batch_spec["subtitle_start_ms"], batch_spec["subtitle_end_ms"], required_ids,
                )
                chinese = slice_subtitles_for_window(
                    chinese, batch_spec["subtitle_start_ms"], batch_spec["subtitle_end_ms"], required_ids,
                )
            else:
                items = repository.analysis_source_items(run.snapshot_id)
                if run.trial and run.sample is not None:
                    allowed = set(run.sample.item_ids)
                    items = [item for item in items if item.source_key in allowed]
                track_hints = {} if generic_filter else (
                    subtitle_track_hints(chinese, items) if run.prompt_version == "6" else {}
                )

        payload, keys, cue_ids = build_batch_payload(
            items, foreign, chinese, track_hints, generic_filter=generic_filter,
        )
        return run, payload, keys, cue_ids

    def _latest_console_internal(self, run_id: str) -> AnalysisConsole | None:
        with self.database() as repository:
            return repository.latest_console(run_id)

    async def execute(self, record: TaskRecord) -> AnalysisOutput:
        task_id = record.task.id
        console = self.consoles.begin(task_id)
        work = asyncio.create_task(self._execute(record, console))
        self.running[task_id] = work
        try:
            return await asyncio.shield(work)
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                if not work.done() and not work.cancelling():
                    work.cancel()
                await asyncio.wait({work})
                raise
            raise BatchError(ANALYSIS_STOPPED) from None
        finally:
            del self.running[task_id]
            self.consoles.finish(task_id)

    async def _execute(self, record: TaskRecord, console: ConsoleRun) -> AnalysisOutput:
        checkpoint = record.task.checkpoint
        assert isinstance(checkpoint, AnalysisCheckpoint)
        batch_index = checkpoint.completed_batches
        is_batched = checkpoint.total_batches > 1
        run, data, keys, cue_ids = await asyncio.to_thread(
            self._prepare, checkpoint.run_id, batch_index if is_batched else None,
        )
        is_batched = is_batched or run.batch_mode == "auto"
        if not keys:
            return AnalysisOutput(batch_index=batch_index if is_batched else None)
        assert run.config is not None and (run.prompt_version is not None or run.strategy == "generic_filter")
        try:
            if run.config.provider == "chatgpt_subscription":
                secret = await self.settings.chatgpt_secret(record.created_by, run.config)
            else:
                secret = await asyncio.to_thread(self.settings.secret, record.created_by, run.config)
        except WorkbenchError as exc:
            raise BatchError(exc.info) from None

        if batch_index > 0:
            prior_console = await asyncio.to_thread(self._latest_console_internal, run.id)
            if prior_console is not None:
                if prior_console.reasoning:
                    console.reasoning.write(prior_console.reasoning)
                if prior_console.output:
                    console.output.write(prior_console.output)
                console.trim_for_next_batch(
                    f"--- 第 {batch_index + 1}/{checkpoint.total_batches} 批 ---\n"
                    if is_batched else ""
                )
        elif is_batched:
            console.publish("output", f"--- 第 1/{checkpoint.total_batches} 批 ---\n")

        prior_usage = checkpoint.token_usage
        prior_input = (
            prior_usage.cumulative_input_tokens
            if prior_usage and prior_usage.cumulative_input_tokens is not None else 0
        )
        prior_output = (
            prior_usage.cumulative_output_tokens
            if prior_usage and prior_usage.cumulative_output_tokens is not None else 0
        )

        reservation = asyncio.create_task(self._console_transaction(self._start_console, run.id, run.config.model))
        status: ConsoleStatus = "failed"

        try:
            console.attempt_id = await asyncio.shield(reservation)
            if run.strategy == "generic_filter":
                assert run.preset is not None
                operation: Operation = "process"
                instructions = build_generic_filter_instructions(run.preset, run.run_requirements, bool(cue_ids))
            else:
                operation = "classify"
                instructions = build_classify_instructions(run.prompt_version, run.config, run.run_requirements)

            cached_input = None
            if not is_batched and not run.trial:
                cache_key = self._preflight_cache_key(
                    record.created_by, run.snapshot_id, run.subtitle_version_id, run.foreign_subtitle_version_id,
                    run.config.version, run.preset.preset_id if run.preset else None,
                    run.preset.version if run.preset else None, run.run_requirements, "",
                )
                cached_input = self._preflight_cache.get(cache_key)
            if cached_input is not None:
                known_input_tokens, known_input_source = cached_input
            else:
                serialized_in = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
                known_input_tokens = estimate_tokens_local(instructions) + estimate_tokens_local(serialized_in)
                known_input_source = "local_estimate"

            console.publish_usage(TokenUsage(
                input_tokens=known_input_tokens,
                input_source=known_input_source,  # type: ignore[arg-type]
                batch_index=(batch_index + 1) if is_batched else None,
                batch_count=checkpoint.total_batches if is_batched else None,
                cumulative_input_tokens=prior_input + known_input_tokens,
                cumulative_output_tokens=prior_output,
                estimated=known_input_source == "local_estimate",
            ))

            async with asyncio.timeout(ANALYSIS_TIMEOUT_SECONDS):
                response = await self._request_classifications(
                    record.created_by, run.config, secret, operation, instructions, data, console,
                    known_input_tokens=known_input_tokens, known_input_source=known_input_source,
                    batch_index=(batch_index + 1) if is_batched else None,
                    batch_count=checkpoint.total_batches if is_batched else None,
                    prior_input=prior_input, prior_output=prior_output,
                )

            if run.strategy == "generic_filter":
                classifications = _filter_decisions(response, keys, cue_ids)
            else:
                modern_template = run.prompt_version in ("4", "5", "6")
                punctuation_ids = {
                    item["id"] for item in data["items"] if _punctuation_only(item["text"])
                } if modern_template else set()
                track_hints = {
                    item["id"]: item["subtitle_track_cue_id"] for item in data["items"] if "subtitle_track_cue_id" in item
                }
                classifications = _categories(
                    response, keys, cue_ids, punctuation_ids, track_hints, allow_uncertain_cue_cleanup=modern_template,
                )
                if modern_template:
                    missing_cue_count = sum(row.diagnostic == "needs_review" and not row.cue_ids for row in classifications)
                    if missing_cue_count:
                        event("analysis", "review_cues_missing", logging.WARNING,
                              run_id=run.id, attempt_id=console.attempt_id, missing_cue_count=missing_cue_count)

            if console.usage is None or console.usage.output_tokens is None:
                serialized_out = json.dumps(response, ensure_ascii=False, separators=(",", ":"))
                est_out = estimate_tokens_local(serialized_out)
                inp_tok = (console.usage.input_tokens if console.usage and console.usage.input_tokens is not None
                           else known_input_tokens)
                console.publish_usage(TokenUsage(
                    input_tokens=inp_tok,
                    output_tokens=est_out,
                    reasoning_tokens=0,
                    context_tokens=inp_tok + est_out,
                    estimated=True,
                    input_source=known_input_source,  # type: ignore[arg-type]
                    batch_index=(batch_index + 1) if is_batched else None,
                    batch_count=checkpoint.total_batches if is_batched else None,
                    cumulative_input_tokens=prior_input + inp_tok,
                    cumulative_output_tokens=prior_output + est_out,
                ))

            result = AnalysisOutput(
                classifications=classifications,
                batch_index=batch_index if is_batched else None,
                usage=console.usage,
            )
            status = "succeeded"
            return result

        except asyncio.CancelledError:
            status = "cancelled"
            if console.attempt_id is None:
                console.attempt_id = await reservation
            raise

        except TimeoutError:
            raise BatchError(ErrorInfo(code="llm_timeout", message=FAILURES["llm_timeout"])) from None
        except WorkbenchError as exc:
            raise BatchError(exc.info) from None
        except ModelFailure as exc:
            message = _model_failure_message(FAILURES.get(exc.code, "模型请求失败"), exc)
            raise BatchError(ErrorInfo(code=exc.code, message=message)) from None

        finally:
            console.publish_summary(None)
            if console.attempt_id is not None:
                await self._finalize_console(run.id, console.attempt_id, console, status)

    async def _request_classifications(
        self, owner_id: str, config: ModelConfig, secret: SecretStr | None, operation: Operation,
        instructions: str, data: dict, console: ConsoleRun,
        *, known_input_tokens: int, known_input_source: str,
        batch_index: int | None, batch_count: int | None,
        prior_input: int, prior_output: int,
    ) -> object:
        provider = self.providers[config.provider]

        def on_usage(usage: TokenUsage) -> None:
            inp = usage.input_tokens if usage.input_tokens is not None else known_input_tokens
            out = usage.output_tokens
            ctx = usage.context_tokens if usage.context_tokens is not None else (
                (inp + out) if out is not None else None
            )
            console.publish_usage(TokenUsage(
                input_tokens=inp,
                output_tokens=out,
                reasoning_tokens=usage.reasoning_tokens,
                context_tokens=ctx,
                estimated=usage.estimated,
                input_source="provider_api" if (not usage.estimated and usage.input_tokens is not None and config.provider != "mock") else known_input_source,  # type: ignore[arg-type]
                batch_index=batch_index,
                batch_count=batch_count,
                cumulative_input_tokens=prior_input + inp,
                cumulative_output_tokens=prior_output + (out or 0),
            ))

        async with self._provider_semaphore(config):
            if isinstance(provider, UsageTrackingModelProvider):
                summary_enabled = True
                refreshed = False
                while True:
                    try:
                        if not summary_enabled and isinstance(provider, StreamingModelProvider):
                            return await provider.generate_stream(
                                config, secret, operation, instructions, data, console.publish,
                            )
                        return await provider.generate_tracked(
                            config, secret, operation, instructions, data,
                            console.publish, console.publish_summary, on_usage,
                        )
                    except ModelFailure as error:
                        if config.provider != "chatgpt_subscription" or console.has_model_output:
                            raise
                        if summary_enabled and isinstance(error, SummaryParameterRejected):
                            summary_enabled = False
                            continue
                        if refreshed or error.http_status != 401 or error.code != "chatgpt_token_rejected":
                            raise
                        refreshed = True
                        try:
                            secret = await self.settings.chatgpt_secret(owner_id, config, secret)
                        except WorkbenchError as exc:
                            message = _model_failure_message(exc.info.message, error)
                            raise BatchError(exc.info.model_copy(update={"message": message})) from None

            if not isinstance(provider, StreamingModelProvider):
                response = await provider.generate(config, secret, operation, instructions, data)
                console.publish("output", json.dumps(response, ensure_ascii=True))
                return response

            summary_provider = provider if isinstance(provider, SummaryStreamingModelProvider) else None
            refreshed = False
            while True:
                try:
                    if summary_provider is not None:
                        return await summary_provider.generate_summary_stream(
                            config, secret, operation, instructions, data, console.publish, console.publish_summary,
                        )
                    return await provider.generate_stream(config, secret, operation, instructions, data, console.publish)
                except ModelFailure as error:
                    if config.provider != "chatgpt_subscription" or console.has_model_output:
                        raise
                    if summary_provider is not None and isinstance(error, SummaryParameterRejected):
                        summary_provider = None
                        continue
                    if refreshed or error.http_status != 401 or error.code != "chatgpt_token_rejected":
                        raise
                    refreshed = True
                    try:
                        secret = await self.settings.chatgpt_secret(owner_id, config, secret)
                    except WorkbenchError as exc:
                        message = _model_failure_message(exc.info.message, error)
                        raise BatchError(exc.info.model_copy(update={"message": message})) from None

    async def _finalize_console(
        self, run_id: str, attempt_id: int, console: ConsoleRun, status: ConsoleStatus,
    ) -> None:
        finalization = asyncio.create_task(self._console_transaction(
            self._save_console,
            run_id,
            attempt_id,
            console.reasoning.getvalue(),
            console.output.getvalue(),
            status,
            console.summary_parts,
            console.usage,
        ))
        cancelled = None
        try:
            await asyncio.wait({finalization})
        except asyncio.CancelledError as exc:
            cancelled = exc
            await asyncio.wait({finalization})
        if (error := finalization.exception()) is not None:
            event("analysis", "console_persistence_failed", logging.ERROR, error=error,
                  run_id=run_id, attempt_id=attempt_id)
            if status == "succeeded" and cancelled is None:
                raise BatchError(ErrorInfo(code="llm_console_persistence", message="分析文本保存失败"))
        if cancelled is not None:
            raise cancelled

    async def _console_transaction(self, action, *args):
        while True:
            try:
                return await asyncio.to_thread(action, *args)
            except WorkbenchError as exc:
                if exc.info.code != "database_busy":
                    raise
                await asyncio.sleep(0.2)

    def _start_console(self, run_id: str, model: str) -> int:
        with self.database(write=True) as repository:
            record = repository.task(run_id)
            if record is None or record.task.error == ANALYSIS_STOPPED:
                raise BatchError(ANALYSIS_STOPPED)
            return repository.start_console(run_id, model)

    def _save_console(
        self,
        run_id: str,
        attempt_id: int,
        reasoning: str,
        output: str,
        status: ConsoleStatus,
        summaries: list[ReasoningSummary] | None,
        usage: TokenUsage | None = None,
    ) -> None:
        with self.database(write=True) as repository:
            record = repository.task(run_id)
            if record is not None:
                if record.task.error == ANALYSIS_STOPPED:
                    status = "cancelled"
                repository.save_console(attempt_id, reasoning, output, status, summaries, usage)

    def latest_console(
        self, actor: Principal, task_id: str,
    ) -> AnalysisConsole | None:
        with self.database() as repository:
            task = require_task(repository, actor, task_id).task
            if task.kind != "classify":
                raise WorkbenchError(404, "analysis_not_found", "找不到分析任务")
            return repository.latest_console(task_id)
