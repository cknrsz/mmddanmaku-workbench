from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import random
from random import uniform
import secrets
from typing import Literal
from uuid import UUID, uuid4

from danmaku.application.classification.presets import resolve_preset_snapshot
from danmaku.application.classification.prompts import (
    build_classify_instructions, build_generic_filter_instructions, subtitle_data,
)
from danmaku.application.classification.reuse import find_reusable_analysis
from danmaku.application.classification.settings import require_config
from danmaku.application.classification.subtitle_track import subtitle_track_hints
from danmaku.application.classification.token_budget import (
    estimate_output_local, plan_analysis_batches, resolve_model_limits, select_trial_items,
)
from danmaku.application.imports import save_import_chunk
from danmaku.application.download.normalize import normalize
from danmaku.domain.analysis import (
    ANALYSIS_STOPPED, PROCESS_PROTOCOL_VERSION, PROMPT_VERSION, AnalysisInput, AnalysisOutput, Operation,
)
from danmaku.domain.inputs import SEGMENT_MS, Snapshot, SourceBatch, VideoPart, Workflow
from danmaku.application.pagination import decode_cursor, encode_cursor, valid_creation_cursor
from danmaku.application.ports import Repository, UnitOfWork
from danmaku.application.projects import require_project
from danmaku.application.sending.publication_plan import (
    PublicationRecovery, publication_for_send, require_send_reconfirmation,
)
from danmaku.application.sending.service import FAILED_REVIEW, UNKNOWN, Sending, awaiting_failure_decision
from danmaku.application.tasks.state import advance, require_task
from danmaku.domain.sending import BilibiliAccount, BilibiliAccountRole, SendResult, SendWork
from danmaku.domain.workbench import (
    AnalysisCheckpoint, ClassifyCreate, DownloadCheckpoint, DownloadSource, ErrorInfo, FirstSample, Page, Principal,
    SampleRecord, SendAccountProgress, SendCheckpoint, SendCreate, Task, TaskCommand, TaskProgress, TaskCreate,
    TaskKind, TaskRecord, TaskState, TaskView, TERMINAL_STATES, TokenUsage, WorkbenchError,
)

MOCK_BATCHES = 10
ITEMS_PER_BATCH = 5
MAX_ATTEMPTS = 4
CREDENTIAL_BLOCKS = {
    "llm_credential_missing", "llm_credential_rejected", "chatgpt_reconnect", "chatgpt_token_rejected",
    "chatgpt_usage_limit",
}
INTERRUPTED = ErrorInfo(code="interrupted", message="服务中断，恢复后从已保存进度继续")
BatchResult = SourceBatch | AnalysisOutput | SendResult | None
BatchWork = TaskRecord | SendWork


def _valid_task_cursor(value: str) -> bool:
    if value.isascii() and value.isdecimal() and len(value) <= 19:
        return valid_creation_cursor(value)
    return UUID(value).hex == value


class BatchError(Exception):
    """Sanitized failure for one batch. A retry repeats the same uncommitted batch."""

    def __init__(self, info: ErrorInfo, *, retry_after: timedelta | None = None):
        super().__init__(info.code)
        self.info = info
        self.retry_after = retry_after


class Tasks:
    def __init__(
        self, database: UnitOfWork, clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        *, mock_part: Callable[[str, int], VideoPart] | None = None,
        has_saved_credential: Callable[[BilibiliAccount], bool] | None = None,
        primary_logout_in_progress: Callable[[str], bool] | None = None,
    ):
        self.database = database
        self.clock = clock
        self.sending = Sending(database, clock, mock_part, has_saved_credential=has_saved_credential)
        self.primary_logout_in_progress = primary_logout_in_progress

    def create(
        self, actor: Principal, project_id: str, key: str, command: TaskCommand,
        *, recovery: PublicationRecovery | None = None,
    ) -> Task:
        with self.database(write=True) as repository:
            project = require_project(repository, actor, project_id)
            existing = repository.by_key(actor.id, project_id, key)
            if not existing and (repository.import_request(project_id, key) or repository.bulk_receipt(project_id, key)):
                raise WorkbenchError(409, "idempotency_conflict", "幂等键已用于其他请求")
            if existing:
                if existing.inputs != command or (
                    isinstance(command, SendCreate) and not self._same_send_confirmation(repository, existing, command)
                ):
                    raise WorkbenchError(409, "idempotency_conflict", "幂等键已用于其他请求")
                return existing.task
            task_id = uuid4().hex
            run = None
            reused_results = None
            send_batch = None
            publication = None
            skipped = failed = 0
            if isinstance(command, ClassifyCreate):
                snapshot = repository.snapshot(project_id, command.snapshot_id)
                if snapshot is None:
                    raise WorkbenchError(404, "snapshot_not_found", "找不到弹幕快照")
                if snapshot.state != "complete":
                    raise WorkbenchError(409, "snapshot_incomplete", "弹幕快照尚未完成")
                if command.reuse_run_id is None:
                    run = self._prepare_analysis(repository, actor, project_id, task_id, snapshot, command)
                else:
                    run, reused_results = self._prepare_reused_analysis(
                        repository, actor, project_id, task_id, snapshot, command.reuse_run_id,
                    )
                checkpoint = AnalysisCheckpoint(
                    run_id=task_id, analysis_skipped=command.skip_analysis, analysis_reused=reused_results is not None,
                    completed_batches=int(reused_results is not None), trial=run.trial,
                )
                total = run.sample.sampled_count if run.trial and run.sample is not None else snapshot.item_count
            elif isinstance(command, SendCreate):
                if command.replaces is not None:
                    prior = require_send_reconfirmation(repository, actor, command.replaces)
                    if prior.task.project_id != project_id or repository.send_batch(prior.task.id).run_id != command.run_id:
                        raise WorkbenchError(409, "publication_queue_changed", "原批次与当前投递预览不符")
                    self.sending.withdraw(repository, prior)
                publication = publication_for_send(repository, project_id, recovery)
                send_batch, deliveries = self.sending.prepare(repository, actor, project_id, task_id, command, publication)
                roles = {row.item.account_role for row in deliveries if row.status == "pending"}
                checkpoint = SendCheckpoint(batch_id=task_id, publication="pending" if publication else None, accounts={
                    role: SendAccountProgress(state="ready" if role in roles else "finished")
                    for role in send_batch.accounts()
                } if send_batch.secondary_account_id is not None else {})
                total = len(deliveries)
                skipped = sum(delivery.status == "skipped" for delivery in deliveries)
                failed = sum(delivery.status == "failed" for delivery in deliveries)
            else:
                if not (command.source_cid or command.source_bvid or project.source_bvid):
                    raise WorkbenchError(422, "source_required", "请输入源视频 CID，或选择 BV 号和分 P")
                checkpoint = DownloadCheckpoint()
                total = MOCK_BATCHES * ITEMS_PER_BATCH if command.mode == "mock" else None
            source_bvid = project.source_bvid if isinstance(command, TaskCreate) else None
            source_page = project.source_page if isinstance(command, TaskCreate) else None
            if isinstance(command, TaskCreate) and command.source_bvid is not None and command.source_page is not None:
                source_bvid, source_page = command.source_bvid, command.source_page
            if isinstance(command, TaskCreate) and command.mode == "bilibili":
                source = (DownloadSource(source_cid=command.source_cid) if command.source_cid is not None
                          else DownloadSource(source_bvid=source_bvid, source_page=source_page))
                checkpoint = DownloadCheckpoint(source=source)
            immediate = run is not None and (run.strategy == "skipped" or reused_results is not None)
            task = Task(
                id=task_id, project_id=project.id, creation_order=0, kind=command.kind, version=1,
                state="succeeded" if immediate else "queued",
                progress=TaskProgress(total=total, done=(total or 0) if immediate else skipped + failed,
                                      skipped=skipped, failed=failed),
                checkpoint=checkpoint,
            )
            task = repository.save_task(TaskRecord(
                task=task, inputs=command, created_by=actor.id, idempotency_key=key,
                source_bvid=source_bvid, source_page=source_page,
            ))
            if run is not None:
                assert isinstance(command, ClassifyCreate)
                self._save_created_analysis(repository, project_id, run, command, reused_results)
            if send_batch is not None:
                repository.add_send_batch(send_batch, deliveries)
                if publication is not None:
                    repository.save_publication(replace(publication, task_id=task.id))
            return task

    @staticmethod
    def _same_send_confirmation(repository: Repository, existing: TaskRecord, command: SendCreate) -> bool:
        explicit = command.confirmation.explicit_secondary
        assert isinstance(existing.inputs, SendCreate)
        saved = existing.inputs.confirmation
        if ("primary_level" in saved.model_fields_set) != ("primary_level" in command.confirmation.model_fields_set):
            return False
        if existing.secondary_confirmation_explicit is not None:
            return explicit == existing.secondary_confirmation_explicit
        if saved.secondary_account_id is not None or saved.secondary_level is not None:
            return explicit
        if not explicit:
            return True
        # Legacy rows serialized omitted secondary fields as null. The creation event is
        # immutable, while subsequent dual-account upgrades can change the batch accounts.
        initial = repository.events(existing.task.id, 0, 1)
        return bool(initial and initial[0].version == 1 and isinstance(initial[0].checkpoint, SendCheckpoint)
                    and "secondary" not in initial[0].checkpoint.accounts)

    def _prepare_reused_analysis(
        self, repository: Repository, actor: Principal, project_id: str, task_id: str, snapshot: Snapshot,
        reuse_run_id: str,
    ) -> tuple[AnalysisInput, list[dict]]:
        self._require_analysis_slot(repository, project_id)
        reuse = find_reusable_analysis(repository, actor.id, snapshot, reuse_run_id)
        if reuse is None:
            raise WorkbenchError(409, "analysis_reuse_unavailable", "该分析结果已不可复用，请刷新后重试")
        source = reuse.run
        run = source.model_copy(update={
            "id": task_id, "project_id": project_id, "snapshot_id": snapshot.id,
            "subtitle_version_id": repository.copy_subtitle(
                source.project_id, project_id, source.subtitle_version_id,
            ),
            "foreign_subtitle_version_id": repository.copy_subtitle(
                source.project_id, project_id, source.foreign_subtitle_version_id,
            ),
            "reused_from_run_id": source.id,
        })
        return run, reuse.classifications

    @staticmethod
    def _save_created_analysis(
        repository: Repository, project_id: str, run: AnalysisInput, command: ClassifyCreate,
        reused_results: list[dict] | None,
    ) -> None:
        repository.add_run(run)
        if reused_results is not None:
            repository.copy_classifications(run, reused_results)
        if run.trial:
            return
        workflow = repository.workflow(project_id) or Workflow()
        repository.save_workflow(project_id, Workflow(
            snapshot_id=run.snapshot_id, chinese_subtitle_id=run.subtitle_version_id,
            foreign_subtitle_id=run.foreign_subtitle_version_id, analysis_id=run.id,
            # Compatibility for clients that still use the deprecated project override.
            reasoning_effort=(command.reasoning_effort if reused_results is None and run.config
                              and run.config.supports_reasoning_effort else workflow.reasoning_effort),
        ))

    @staticmethod
    def _require_analysis_slot(repository: Repository, project_id: str) -> None:
        if repository.has_active_project_tasks(project_id, "classify"):
            raise WorkbenchError(409, "analysis_active", "当前项目已有分析任务正在处理")

    @staticmethod
    def _prepare_analysis(
        repository: Repository, actor: Principal, project_id: str, task_id: str, snapshot: Snapshot,
        command: ClassifyCreate,
    ) -> AnalysisInput:
        preset = (
            resolve_preset_snapshot(repository, actor.id, command.preset_id, command.preset_version)
            if command.preset_id is not None else None
        )
        chinese = command.subtitle_version_id
        foreign = command.foreign_subtitle_version_id
        if not command.skip_analysis:
            policy = preset.subtitle_policy if preset is not None else "required"
            if policy == "none":
                chinese = None
                foreign = None
            elif policy == "required" and chinese is None and foreign is None:
                raise WorkbenchError(422, "subtitle_required", "请至少选择一份中文或外语字幕")
        if chinese is not None and chinese == foreign:
            raise WorkbenchError(422, "subtitle_versions_match", "请选择不同的外语原文和中文字幕")
        for version_id in (chinese, foreign):
            if version_id is None:
                continue
            subtitle = repository.subtitle(project_id, version_id)
            if subtitle is None:
                raise WorkbenchError(404, "subtitle_not_found", "找不到字幕版本")
            if not command.skip_analysis and not subtitle.cue_count:
                raise WorkbenchError(422, "subtitle_empty", "所选字幕需要包含对白")
        Tasks._require_analysis_slot(repository, project_id)
        config, prompt_version, strategy = None, None, "skipped"
        output_protocol_version = None
        if not command.skip_analysis:
            assert command.llm_config_version is not None
            config = require_config(repository, actor.id, command.llm_config_version)
            # Compatibility for clients that still send the deprecated task override.
            if command.reasoning_effort is not None:
                if not config.supports_reasoning_effort:
                    raise WorkbenchError(422, "reasoning_effort_unsupported", "当前模型配置无法设置思考强度")
                config = config.model_copy(update={"reasoning_effort": command.reasoning_effort})
            if preset is not None and preset.engine == "generic":
                strategy = "generic_filter"
                output_protocol_version = PROCESS_PROTOCOL_VERSION
            else:
                prompt_version = PROMPT_VERSION
                strategy = "bilingual" if chinese and foreign else "single_subtitle"
        sample_record = None
        if command.trial:
            items = repository.analysis_source_items(snapshot.id)
            chosen, sample_record = select_trial_items(items, command.sample)
            if not chosen:
                raise WorkbenchError(422, "sample_empty", "当前抽样范围内没有可试运行的弹幕")
        return AnalysisInput(
            id=task_id, project_id=project_id, snapshot_id=snapshot.id,
            subtitle_version_id=chinese, foreign_subtitle_version_id=foreign,
            config=config, prompt_version=prompt_version, strategy=strategy,
            preset=preset, run_requirements=command.run_requirements or "",
            output_protocol_version=output_protocol_version,
            trial=command.trial, sample=sample_record,
            batch_mode="single" if command.skip_analysis else command.batch_mode,
            force_single_batch=False if command.skip_analysis else command.force_single_batch,
        )

    def get(self, actor: Principal, task_id: str) -> Task:
        with self.database() as repository:
            return require_task(repository, actor, task_id).task

    def stop_analysis(self, actor: Principal, task_id: str) -> Task:
        with self.database(write=True) as repository:
            record = require_task(repository, actor, task_id)
            task = record.task
            if not isinstance(task.checkpoint, AnalysisCheckpoint):
                raise WorkbenchError(404, "analysis_not_found", "找不到分析任务")
            if task.state in TERMINAL_STATES or task.checkpoint.completed_batches >= task.checkpoint.total_batches:
                return task
            return advance(repository, record, state="failed", error=ANALYSIS_STOPPED, next_attempt_at=None)

    def delete(self, actor: Principal, task_id: str) -> None:
        with self.database(write=True) as repository:
            task = require_task(repository, actor, task_id).task
            if task.state in {"running", "pausing", "cancelling"}:
                raise WorkbenchError(409, "task_active", "请先暂停任务，或等待任务结束后再删除")
            if repository.task_in_use(task):
                message = ("请先删除引用此快照的拉取记录或分析任务" if task.kind in {"download", "import"}
                           else "请先删除引用此分析结果的投递任务")
                raise WorkbenchError(409, "task_in_use", message)
            repository.delete_task(task)

    def list(
        self, actor: Principal, project_id: str, cursor: str | None, limit: int,
        state: TaskState | None, kind: str | None, view: TaskView | None = None,
    ) -> Page[Task]:
        scope = ["tasks-by-creation", actor.id, project_id, state or "", kind or ""]
        if view is not None:
            scope.append(view)
        with self.database() as repository:
            require_project(repository, actor, project_id)
            after = decode_cursor(scope, cursor, valid_id=_valid_task_cursor)
            tasks = repository.tasks(project_id, after, limit + 1, state, kind, view)
        next_cursor = encode_cursor(scope, str(tasks[limit - 1].creation_order)) if len(tasks) > limit else None
        return Page(items=tasks[:limit], next_cursor=next_cursor)

    def control(
        self, actor: Principal, task_id: str, expected_version: int, action: Literal["pause", "resume"],
    ) -> Task:
        with self.database(write=True) as repository:
            record = require_task(repository, actor, task_id)
            state = record.task.state
            if action == "pause" and state in {"pausing", "paused"}:
                return record.task
            if action == "resume" and (state == "queued" or (state == "backoff" and record.task.kind == "send")):
                if self.sending.waiting_for_publication_receipt(record.task):
                    raise WorkbenchError(409, UNKNOWN.code, UNKNOWN.message)
                return record.task
            if record.task.version != expected_version:
                raise WorkbenchError(409, "version_conflict", "任务版本已更新")
            if action == "pause":
                if state == "running":
                    return advance(repository, record, state="pausing")
                if state in {"queued", "backoff"}:
                    return advance(repository, record, state="paused")
            if action == "resume" and state == "paused":
                if record.task.kind == "classify" and repository.has_active_project_tasks(record.task.project_id, "classify"):
                    raise WorkbenchError(409, "analysis_active", "当前项目已有分析任务正在处理")
                if awaiting_failure_decision(record.task):
                    raise WorkbenchError(409, FAILED_REVIEW.code, FAILED_REVIEW.message)
                if record.task.kind == "send":
                    return self.sending.resume(repository, record)
                error = record.task.error if record.terminal_batch_error else None
                deadline = None if record.task.kind == "classify" else record.task.next_attempt_at
                return advance(repository, record, state="queued", error=error, next_attempt_at=deadline)
            raise WorkbenchError(409, "invalid_transition", "当前任务状态不支持此操作")

    @staticmethod
    def _interrupted_sends(repository: Repository, actor: Principal) -> list[tuple[TaskRecord, Task]]:
        return [
            (record, before_pause)
            for record, before_pause in repository.paused_sends_with_history(actor.id, INTERRUPTED.code)
            if (before_pause.state in {"queued", "running", "backoff"}
                and not Sending.waiting_for_publication_receipt(record.task))
        ]

    def interrupted_send_count(self, actor: Principal) -> int:
        with self.database() as repository:
            return len(self._interrupted_sends(repository, actor))

    @staticmethod
    def _manually_paused_send_head(repository: Repository, actor: Principal) -> Task | None:
        head = repository.send_queue_head(actor.id)
        if head and head.state == "paused" and (
            head.error is None or head.error.retryable or head.error.code == UNKNOWN.code
        ):
            return head
        return None

    def paused_send_head(self, actor: Principal) -> tuple[Task, str] | None:
        with self.database() as repository:
            head = self._manually_paused_send_head(repository, actor)
            if head is not None:
                return head, require_project(repository, actor, head.project_id).name
        return None

    def resume_interrupted_sends(
        self, actor: Principal, confirmed_head: tuple[str, int] | None = None,
    ) -> int:
        with self.database(write=True) as repository:
            interrupted = self._interrupted_sends(repository, actor)
            resumed_head = 0
            if confirmed_head is not None:
                head = self._manually_paused_send_head(repository, actor)
                if head is not None and (head.id, head.version) == confirmed_head:
                    record = require_task(repository, actor, head.id)
                    self.sending.resume(repository, record)
                    resumed_head = 1
                else:
                    raise WorkbenchError(409, "version_conflict", "队首任务已更新，请重新点击恢复所有任务")
            for record, before_pause in interrupted:
                state = "backoff" if before_pause.state == "backoff" else "queued"
                advance(repository, record, state=state, error=before_pause.error)
            return len(interrupted) + resumed_head

    def has_active_delivery(self, owner_id: str) -> bool:
        with self.database() as repository:
            return repository.has_active_delivery(owner_id)

    def pause_send_queue_for_shutdown(self) -> None:
        with self.database(write=True) as repository:
            for record in repository.interrupted():
                task = record.task
                if task.kind != "send" or task.checkpoint.publication == "pending":
                    continue
                if task.state in {"queued", "backoff", "running"}:
                    if repository.count_deliveries(task.id, "in_flight"):
                        advance(repository, record, state="pausing")
                    else:
                        advance(repository, record, state="paused", error=task.error or INTERRUPTED)

    def recover(self) -> None:
        with self.database(write=True) as repository:
            legacy_receipts = repository.legacy_publication_receipts()
            for record, delivery_id, _ in legacy_receipts:
                if delivery_id is None:
                    self.sending.restore_legacy_publication_checkpoint(repository, record, None, error=record.task.error)
            send_owners = set()
            for record in repository.interrupted():
                if record.task.kind == "send":
                    checkpoint = record.task.checkpoint
                    assert isinstance(checkpoint, SendCheckpoint)
                    if checkpoint.publication == "pending":
                        continue
                    if checkpoint.runtime is not None and checkpoint.runtime.active_since is not None:
                        # The last saved total is the last known running time after an unexpected stop.
                        runtime = checkpoint.runtime.model_copy(update={"active_since": None})
                        record.task = record.task.model_copy(update={
                            "checkpoint": checkpoint.model_copy(update={"runtime": runtime}),
                        })
                    send_owners.add(record.created_by)
                    if self.sending.recover(repository, record):
                        continue
                    if record.task.state == "pausing":
                        advance(repository, record, state="paused")
                        continue
                if record.task.kind == "classify" and record.task.state in {"queued", "backoff"}:
                    error = record.task.error
                    assert error is not None
                    advance(repository, record, state="failed", next_attempt_at=None,
                            error=error.model_copy(update={"retryable": False}))
                    continue
                error = INTERRUPTED
                if record.task.kind == "classify":
                    checkpoint = record.task.checkpoint
                    assert isinstance(checkpoint, AnalysisCheckpoint)
                    if checkpoint.total_batches > 1:
                        batch_num = checkpoint.completed_batches + 1
                        if checkpoint.in_flight_batch is not None:
                            message = (
                                f"服务中断，第 {batch_num}/{checkpoint.total_batches} 批请求已发出但结果未保存，"
                                "恢复后将重新请求该批并可能产生额外用量"
                            )
                        else:
                            message = f"服务中断，恢复后将从第 {batch_num}/{checkpoint.total_batches} 批继续分析"
                        error = error.model_copy(update={"message": message})
                    else:
                        error = error.model_copy(update={"message": "服务中断，恢复后会重新请求完整分析"})
                advance(repository, record, state="paused", error=record.task.error if record.terminal_batch_error else error)
            for previous, delivery_id, was_pausing in legacy_receipts:
                if delivery_id is None:
                    continue
                record = repository.task(previous.task.id)
                if record is None or record.task.state != "paused":
                    continue
                error = record.task.error
                if error and error.code in {UNKNOWN.code, INTERRUPTED.code}:
                    error = None if was_pausing else UNKNOWN
                self.sending.restore_legacy_publication_checkpoint(repository, record, delivery_id, error=error)
            for owner_id in send_owners:
                self.sending.apply_queue_upgrades(repository, owner_id)

    def claim(self, kind: TaskKind | None = None) -> TaskRecord | None:
        # Idle polling shares a read lock. Recheck after acquiring the write lock.
        with self.database() as repository:
            if repository.due(self.clock(), kind=kind) is None:
                return None
        with self.database(write=True) as repository:
            record = repository.due(self.clock(), kind=kind)
            if record is None:
                return None
            if record.task.state == "backoff":
                advance(repository, record, state="queued", next_attempt_at=None)
                return None
            error = record.task.error if record.terminal_batch_error else None
            advance(repository, record, state="running", next_attempt_at=None, error=error)
            return record

    def next_send_work(self, active: tuple[SendWork, ...]) -> SendWork | None:
        with self.database() as repository:
            queue = repository.send_dispatch_records()
            if not queue or queue[0].task.state in {"paused", "cancelling"}:
                return None
            head = queue[0]
            if not self._send_account_available(repository, head.created_by):
                return None
            if self.sending.waiting_for_publication_receipt(head.task):
                return None
            checkpoint = head.task.checkpoint
            assert isinstance(checkpoint, SendCheckpoint)
            active_here = any(work.task_id == head.task.id for work in active)
            if active_here and "secondary" not in checkpoint.accounts:
                return None
            cooling_down = head.task.state in {"queued", "backoff"} and not self._send_due(repository, head)
            if cooling_down and (
                checkpoint.primary_only or not any(state.state == "finished" for state in checkpoint.accounts.values())
            ):
                return None
            awaiting_receipt = (
                active_here and head.task.state == "running"
                and all(state.state in {"sending", "finished"} for state in checkpoint.accounts.values())
                and not self.sending.needs_primary_fallback(repository, head)
            )
            # With no following batch, only a possible handoff can make progress while waiting.
            if len(queue) == 1 and (cooling_down or awaiting_receipt):
                batch = repository.send_batch(head.task.id)
                idle = self.sending.idle_dual_role(repository, head, batch)
                if idle is None or not self.sending.pending_share(repository, head, batch, idle):
                    return None
        with self.database(write=True) as repository:
            queue = repository.send_dispatch_records()
            if not queue:
                return None
            head = queue[0]
            if not self._send_account_available(repository, head.created_by):
                return None
            if head.task.state == "pausing" and not repository.count_deliveries(head.task.id, "in_flight"):
                advance(repository, head, state="paused")
                return None
            if head.task.state not in {"queued", "running", "backoff"}:
                return None
            if self.sending.waiting_for_publication_receipt(head.task):
                return None
            # A settlement may have committed while its worker is still returning the receipt.
            if head.task.state != "running" and any(work.task_id == head.task.id for work in active):
                return None
            batch = repository.send_batch(head.task.id)
            if self.sending.pause_unverified_uploader_batch(repository, head, batch):
                return None
            idle = (self.sending.idle_dual_role(repository, head, batch)
                    if head.task.state in {"running", "backoff"} else None)
            if head.task.state == "queued" and self._send_due(repository, head):
                self._claim_send(repository, head)
                idle = self.sending.idle_dual_role(repository, head, batch)
            if idle is not None and self.sending.share_pending(repository, head, batch, idle):
                idle = None
            if head.task.state == "backoff" and self._send_due(repository, head):
                self._claim_send(repository, head)
            if head.task.state == "running":
                if head.terminal_batch_error:
                    advance(repository, head, state="failed")
                    return None
                work = self.sending.start(repository, head, active=active)
                if work is not None:
                    return work
            if len(queue) == 2 and idle is not None and head.task.state in {"running", "backoff"}:
                return self._start_send_ahead(repository, head, queue[1], idle, batch.accounts()[idle], active)
            return None

    def _send_account_available(self, repository: Repository, owner_id: str) -> bool:
        return (not (self.primary_logout_in_progress and self.primary_logout_in_progress(owner_id))
                and repository.bilibili_account(owner_id) is not None)

    def _send_due(self, repository: Repository, record: TaskRecord) -> bool:
        deadline = record.task.next_attempt_at
        return deadline is None or deadline <= self.clock() or self.sending.needs_primary_fallback(repository, record)

    @staticmethod
    def _claim_send(repository: Repository, record: TaskRecord) -> None:
        checkpoint = record.task.checkpoint
        assert isinstance(checkpoint, SendCheckpoint)
        advance(repository, record, state="running", next_attempt_at=None, error=record.task.error
                if record.terminal_batch_error else None, checkpoint=checkpoint.model_copy(
                    update={"started": True, "waiting_after_priority": False},
                ))

    def _start_send_ahead(
        self, repository: Repository, head: TaskRecord, following: TaskRecord, role: BilibiliAccountRole,
        account_id: str, active: tuple[SendWork, ...],
    ) -> SendWork | None:
        task = following.task
        checkpoint = task.checkpoint
        assert isinstance(checkpoint, SendCheckpoint)
        if (following.created_by != head.created_by or task.state != "queued" or checkpoint.secondary_upgrade_id
                or checkpoint.publication == "dispatch" or head.task.checkpoint.publication == "dispatch"
                or any(work.account_id == account_id for work in active)):
            return None
        batch = repository.send_batch(task.id)
        if batch.accounts().get(role) != account_id:
            return None
        if role == "secondary" and (checkpoint.primary_only or self.sending.needs_primary_fallback(repository, following)):
            return None
        cooldown = repository.live_cooldown(account_id)
        if cooldown is not None and cooldown.deadline > self.clock():
            return None
        if self.sending.pause_unverified_uploader_batch(repository, following, batch):
            return None
        return self.sending.start(repository, following, only_role=role, active=active)

    def next_batch(self, task_id: str) -> BatchWork | None:
        with self.database(write=True) as repository:
            record = repository.task(task_id)
            if record is None:
                return None
            if record.task.state == "pausing":
                if record.task.kind != "send" or not repository.count_deliveries(task_id, "in_flight"):
                    advance(repository, record, state="paused")
                return None
            if record.task.state != "running":
                return None
            if record.terminal_batch_error:
                advance(repository, record, state="failed")
                return None
            if record.task.kind == "send":
                return self.sending.start(repository, record)
            if isinstance(record.task.checkpoint, AnalysisCheckpoint):
                checkpoint = record.task.checkpoint
                run = repository.analysis_input(checkpoint.run_id)
                if run.batch_mode == "auto":
                    batches = repository.analysis_batches(run.id)
                    if not batches:
                        planned = self._plan_run_batches(repository, run)
                        if not planned:
                            advance(repository, record, state="succeeded", error=None)
                            return None
                        repository.save_analysis_batches(run.id, planned)
                        batches = repository.analysis_batches(run.id)
                        checkpoint = checkpoint.model_copy(update={"total_batches": len(batches)})
                    if checkpoint.completed_batches >= checkpoint.total_batches:
                        advance(repository, record, state="succeeded", error=None)
                        return None
                    current = batches[checkpoint.completed_batches]
                    repository.mark_analysis_batch_in_flight(run.id, checkpoint.completed_batches)
                    prior_usage = checkpoint.token_usage
                    current_usage = current.get("usage")
                    batch_usage = TokenUsage(
                        input_tokens=current_usage.input_tokens if current_usage else None,
                        input_source=current_usage.input_source if current_usage else "local_estimate",
                        batch_index=checkpoint.completed_batches + 1,
                        batch_count=checkpoint.total_batches,
                        cumulative_input_tokens=(
                            prior_usage.cumulative_input_tokens if prior_usage else 0
                        ),
                        cumulative_output_tokens=(
                            prior_usage.cumulative_output_tokens if prior_usage else 0
                        ),
                    )
                    checkpoint = checkpoint.model_copy(update={
                        "in_flight_batch": checkpoint.completed_batches,
                        "token_usage": batch_usage,
                    })
                    advance(repository, record, checkpoint=checkpoint)
                    return record
                if run.strategy in {"bilingual", "single_subtitle", "generic_filter"} and checkpoint.completed_batches >= checkpoint.total_batches:
                    advance(repository, record, state="succeeded", error=None)
                    return None
                return record
            if record.task.kind == "import":
                return record
            snapshot = repository.snapshot(record.task.project_id, task_id)
            if (snapshot is not None and snapshot.state == "complete") or (
                snapshot is None and record.inputs.mode == "mock"
                and record.task.checkpoint.completed_batches == MOCK_BATCHES
            ):
                advance(repository, record, state="succeeded")
                return None
            return record

    def settle(
        self, claimed: BatchWork, failure: BatchError | None, result: BatchResult = None,
    ) -> Task | None:
        with self.database(write=True) as repository:
            task_id = claimed.task_id if isinstance(claimed, SendWork) else claimed.task.id
            record = repository.task(task_id)
            if not isinstance(claimed, SendWork) and claimed.task.kind == "classify":
                if record is None or record.task.error == ANALYSIS_STOPPED:
                    return None
            assert record is not None
            if isinstance(claimed, SendWork):
                assert record.task.state in {"running", "pausing", "cancelling"}
                outcome = result if failure is None and isinstance(result, SendResult) else SendResult(outcome="unknown")
                self.sending.settle(repository, record, claimed, outcome)
                self.sending.apply_queue_upgrades(repository, record.created_by, record)
                return record.task
            assert record.task.state in {"running", "pausing"}
            assert record.task.checkpoint == claimed.task.checkpoint
            if failure is not None:
                return self._settle_failure(repository, record, failure)
            if record.task.kind == "import":
                return save_import_chunk(repository, record)
            if isinstance(result, AnalysisOutput):
                return self._save_analysis(repository, record, result)
            if isinstance(result, SourceBatch):
                return self._save_download(repository, record, result)
            completed = record.task.checkpoint.completed_batches + 1
            record.attempts = 0
            state: TaskState = record.task.state
            if state == "pausing":
                state = "paused"
            elif completed == MOCK_BATCHES:
                state = "succeeded"
            return advance(
                repository, record, state=state, error=None,
                checkpoint=DownloadCheckpoint(completed_batches=completed),
                progress=record.task.progress.model_copy(update={"done": completed * ITEMS_PER_BATCH}),
            )

    def recover_settlement(self, claimed: BatchWork, result: BatchResult) -> Task | None:
        with self.database(write=True) as repository:
            task_id = claimed.task_id if isinstance(claimed, SendWork) else claimed.task.id
            record = repository.task(task_id)
            if record is None:
                return None
            task = record.task
            if isinstance(claimed, SendWork):
                delivery = repository.delivery(task_id, claimed.delivery_id)
                if delivery is None or delivery.status != "in_flight":
                    return task
                if delivery.attempts[-1].number != claimed.attempt:
                    return task
                send_result = result if isinstance(result, SendResult) else None
                if send_result is not None and send_result.outcome == "limited":
                    self.sending.preserve_rate_limit_wait(repository, record.created_by, claimed, delivery, send_result)
                if send_result is None or send_result.outcome not in {"deferred", "not_sent"}:
                    send_result = SendResult(
                        outcome="unknown", post_attempted=send_result is None or send_result.post_attempted,
                    )
                self.sending.settle(repository, record, claimed, send_result)
                self.sending.apply_queue_upgrades(repository, record.created_by, record)
                return record.task
            if task.state not in {"running", "pausing"} or task.checkpoint != claimed.task.checkpoint:
                return task
            return advance(repository, record, state="paused", next_attempt_at=None, error=ErrorInfo(
                code="task_settlement_failed", message="任务进度保存失败，可从上次保存的位置继续", retryable=True,
            ))

    def _save_download(self, repository: Repository, record: TaskRecord, result: SourceBatch) -> Task:
        task = record.task
        snapshot = repository.snapshot(task.project_id, task.id)
        if snapshot is None:
            snapshot = Snapshot(
                id=task.id, mode=record.inputs.mode, part=result.part, segment_count=result.segment_count,
                range_kind="synthetic" if record.inputs.mode == "mock" else "current_segments",
            )
            repository.save_snapshot(snapshot)
        source_snapshot_id = None
        assert result.part == snapshot.part and result.segment_count == snapshot.segment_count
        if result.segment is not None:
            assert result.segment == snapshot.completed_segments < snapshot.segment_count
            snapshot.item_count += repository.add_source_items(task.id, normalize(result))
            snapshot.completed_segments += 1
            coverage = snapshot.completed_segments * SEGMENT_MS
            duration = snapshot.part.duration_ms
            snapshot.covered_until_ms = coverage if duration is None else min(duration, coverage)
            if snapshot.completed_segments == snapshot.segment_count:
                snapshot.state = "complete"
            if snapshot.state == "complete" and snapshot.mode == "bilibili":
                source_snapshot_id = repository.finish_source_pull(
                    snapshot, task.project_id, record.created_by, self.clock(),
                )
            else:
                if snapshot.state == "complete":
                    snapshot.sequence = repository.next_snapshot_sequence(task.project_id)
                    snapshot.content_hash = repository.snapshot_content_hash(snapshot.id)
                repository.save_snapshot(snapshot)
        record.attempts = 0
        state: TaskState = "running"
        if snapshot.state == "complete":
            state = "succeeded"
        elif task.state == "pausing":
            state = "paused"
        updated = advance(
            repository, record, state=state, error=None,
            checkpoint=task.checkpoint.model_copy(update={
                "completed_batches": snapshot.completed_segments, "source_snapshot_id": source_snapshot_id,
            }),
            progress=TaskProgress(done=snapshot.item_count, total=(
                snapshot.item_count if snapshot.state == "complete" else task.progress.total
            )),
        )
        return updated

    @staticmethod
    def _plan_run_batches(repository: Repository, run: AnalysisInput) -> list[dict]:
        assert run.config is not None
        items = repository.analysis_source_items(run.snapshot_id)
        if run.trial and run.sample is not None:
            allowed = set(run.sample.item_ids)
            items = [item for item in items if item.source_key in allowed]
        if not items:
            return []
        generic_filter = run.strategy == "generic_filter"
        allow_subtitles = not generic_filter or (run.preset is not None and run.preset.subtitle_policy != "none")
        foreign = (
            subtitle_data(repository.cues(run.foreign_subtitle_version_id), "ja")
            if allow_subtitles and run.foreign_subtitle_version_id else []
        )
        chinese = []
        if allow_subtitles and run.subtitle_version_id:
            chinese_version = repository.subtitle(run.project_id, run.subtitle_version_id)
            assert chinese_version is not None
            chinese = subtitle_data(
                repository.cues(run.subtitle_version_id), "zh", deduplicate=chinese_version.format in ("ass", "txt"),
            )
        has_subtitles = bool(foreign or chinese)
        if generic_filter:
            assert run.preset is not None
            operation: Operation = "process"
            instructions = build_generic_filter_instructions(run.preset, run.run_requirements, has_subtitles)
            extra_len = len(run.preset.instructions) + len(run.run_requirements)
            track_hints: dict[str, str] = {}
        else:
            operation = "classify"
            assert run.prompt_version is not None
            instructions = build_classify_instructions(run.prompt_version, run.config, run.run_requirements)
            extra_len = len(run.config.extra_requirements) + len(run.run_requirements)
            track_hints = subtitle_track_hints(chinese, items) if run.prompt_version == "6" else {}

        limits = resolve_model_limits(run.config)
        output_est = estimate_output_local(
            run.config, operation, len(items), has_subtitles=has_subtitles, extra_requirements_len=extra_len,
        )
        planned = plan_analysis_batches(
            items, foreign, chinese, track_hints, instructions, limits, output_est, generic_filter=generic_filter,
        )
        return [
            {
                "batch_index": batch.batch_index,
                "status": "pending",
                "item_keys": batch.item_keys,
                "subtitle_start_ms": batch.subtitle_start_ms,
                "subtitle_end_ms": batch.subtitle_end_ms,
                "track_hints": batch.track_hints,
                "usage": {
                    "input_tokens": batch.estimated_input_tokens,
                    "input_source": "local_estimate",
                },
            }
            for batch in planned
        ]

    def _save_analysis(
        self, repository: Repository, record: TaskRecord, result: AnalysisOutput,
    ) -> Task:
        task = record.task
        checkpoint = task.checkpoint
        assert isinstance(checkpoint, AnalysisCheckpoint)
        run = repository.analysis_input(checkpoint.run_id)
        record.attempts = 0
        repository.save_classifications(run, result.classifications)
        if run.batch_mode == "auto":
            batch_index = result.batch_index if result.batch_index is not None else checkpoint.completed_batches
            repository.complete_analysis_batch(run.id, batch_index, result.usage)
            completed = batch_index + 1
            done = task.progress.done + len(result.classifications)
            if completed >= checkpoint.total_batches:
                state: TaskState = "succeeded"
            elif task.state == "pausing":
                state = "paused"
            else:
                state = "running"
            return advance(
                repository, record, state=state, error=None,
                checkpoint=checkpoint.model_copy(update={
                    "completed_batches": completed,
                    "in_flight_batch": None,
                    "token_usage": result.usage or checkpoint.token_usage,
                }),
                progress=task.progress.model_copy(update={"done": done}),
            )
        state = "paused" if task.state == "pausing" else "succeeded"
        return advance(
            repository, record, state=state, error=None,
            checkpoint=AnalysisCheckpoint(
                run_id=run.id, completed_batches=1, trial=run.trial,
                token_usage=result.usage,
            ),
            progress=task.progress.model_copy(update={"done": len(result.classifications)}),
        )

    def _settle_failure(self, repository: Repository, record: TaskRecord, failure: BatchError) -> Task:
        if failure.info.code in CREDENTIAL_BLOCKS:
            return advance(repository, record, state="paused", error=failure.info)
        if record.task.kind == "classify":
            checkpoint = record.task.checkpoint
            assert isinstance(checkpoint, AnalysisCheckpoint)
            if checkpoint.total_batches > 1:
                error = failure.info.model_copy(update={"retryable": True})
                return advance(repository, record, state="paused", error=error, next_attempt_at=None)
            error = failure.info.model_copy(update={"retryable": False})
            return advance(repository, record, state="failed", error=error, next_attempt_at=None)
        record.attempts += 1
        if not failure.info.retryable or record.attempts >= MAX_ATTEMPTS:
            error = failure.info.model_copy(update={"retryable": False})
            if record.task.state == "pausing":
                record.terminal_batch_error = True
                return advance(repository, record, state="paused", error=error)
            return advance(repository, record, state="failed", error=error)
        delay = failure.retry_after
        if delay is None:
            delay = timedelta(seconds=min(30, 2**record.attempts + uniform(0, 1)))
        state = "paused" if record.task.state == "pausing" else "backoff"
        return advance(repository, record, state=state, error=failure.info,
                       next_attempt_at=self.clock() + delay)

    def replay(self, actor: Principal, task_id: str, after: int) -> tuple[Task, list[Task]]:
        with self.database() as repository:
            latest = require_task(repository, actor, task_id).task
            return latest, repository.events(task_id, after, 100)

