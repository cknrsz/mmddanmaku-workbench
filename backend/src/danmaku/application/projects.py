from hashlib import sha256
from itertools import batched
from json import dumps, loads
from time import time
from uuid import uuid4

from danmaku.application.ports import Repository, UnitOfWork
from danmaku.application.pagination import decode_cursor, encode_cursor, valid_creation_cursor
from danmaku.domain.analysis import REVIEWABLE_RUN_STATES
from danmaku.domain.inputs import (
    ManualPart, ManualSnapshotCreate, NormalizedItem, ProjectInputs, ProjectParts, ReviewConfirmation, ReviewReady,
    Snapshot, SnapshotExportOptions, SnapshotItem, SnapshotItemPage, SnapshotMerge, SnapshotPreviewItem,
    SnapshotPreviewPage, SourceItem, SourcePart, VideoPart, Workflow,
)
from danmaku.domain.publication import Publication
from danmaku.domain.workbench import (
    TERMINAL_STATES, DownloadCheckpoint, ImportOrigin, Page, Principal, Project, ProjectActivity, ProjectCompletion, ProjectCreate, ProjectDetail,
    ProjectRename, ProjectTaskState, Task, TaskCreate, TaskKind, TaskProgress, TaskRecord, WorkbenchError,
)

ACTIVE_STATES = {"queued", "backoff", "running", "pausing", "cancelling"}


def _digest(value: object) -> str:
    return sha256(dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def require_project(repository: Repository, actor: Principal, project_id: str) -> Project:
    result = repository.project(actor.id, project_id)
    if result is None:
        raise WorkbenchError(404, "project_not_found", "找不到项目")
    return result


def require_snapshot(repository: Repository, project_id: str, snapshot_id: str) -> Snapshot:
    snapshot = repository.snapshot(project_id, snapshot_id)
    if snapshot is None:
        raise WorkbenchError(404, "snapshot_not_found", "找不到弹幕快照")
    if snapshot.state != "complete":
        raise WorkbenchError(409, "snapshot_incomplete", "弹幕快照尚未完成")
    return snapshot


def _valid_item_cursor(value: str) -> bool:
    time, key = loads(value)
    return type(time) is int and time >= 0 and isinstance(key, str) and bool(key)


def _format_duration(milliseconds: int) -> str:
    minutes, seconds = divmod((milliseconds + 999) // 1000, 60)
    return f"{minutes}分{seconds}秒"


def duration_mismatch_message(source: SourcePart, target: VideoPart) -> str | None:
    if source.duration_ms is None:
        return None
    difference_ms = abs(source.duration_ms - target.duration_ms)
    if difference_ms <= 1000:
        return None
    return (
        f"源视频分 P 时长 {_format_duration(source.duration_ms)}，目标视频分 P 时长 "
        f"{_format_duration(target.duration_ms)}，相差约 {_format_duration(difference_ms)}。"
    )


def project_activity(states: set[ProjectTaskState], review_ready: bool) -> ProjectActivity:
    """Summarize persisted tasks and the current review confirmation."""
    stages: tuple[TaskKind, ...] = ("send", "classify", "import", "download")
    active = any(task.state in ACTIVE_STATES for task in states)
    running_stages = {
        task.kind for task in states
        if (task.send_started and not task.send_complete and not task.send_needs_review and task.state not in TERMINAL_STATES)
        or (task.kind != "send" and task.state in {"running", "pausing"})
    }
    waiting_stages = {task.kind for task in states if task.state in {"queued", "backoff", "paused"}}
    for relevant_stages, running in ((running_stages, True), (waiting_stages, False)):
        for stage in stages:
            if stage in relevant_stages:
                return ProjectActivity(stage=stage, running=running, active=active)

    latest_delivery_step = max(
        (task for task in states if task.kind == "send" or
         (task.kind == "classify" and not task.analysis_trial and task.state in REVIEWABLE_RUN_STATES)),
        key=lambda task: task.creation_order, default=None,
    )
    if review_ready or (latest_delivery_step and latest_delivery_step.kind == "send"):
        return ProjectActivity(stage="send", active=active)
    if latest_delivery_step:
        return ProjectActivity(stage="review", active=active)
    if any((task.kind == "classify" and not task.analysis_trial)
           or (task.kind in {"download", "import"} and task.state == "succeeded") for task in states):
        return ProjectActivity(stage="classify", active=active)
    return ProjectActivity(active=active)


def with_project_status(repository: Repository, projects: list[Project]) -> list[Project]:
    if not projects:
        return []
    ids = [project.id for project in projects]
    overrides = repository.completion_overrides(ids)
    states_by_project = repository.project_task_states(ids)
    ready_projects = repository.projects_with_current_review(ids)
    queue_by_project = repository.project_send_queue(ids)
    publications = repository.project_publications(ids)
    queued_publications = repository.projects_waiting_for_first_send(ids)
    now = time()
    results = []
    for project in projects:
        states = states_by_project.get(project.id, set())
        send_tasks = [task for task in states if task.kind == "send" and task.state != "cancelled"]
        needs_review = any(task.send_needs_review for task in states)
        publication = publications.get(project.id)
        publication_status = "blocked" if project.id in queued_publications else None
        if publication is not None and publication.task_id is not None:
            publication_status = (
                "awaiting_decision" if publication.release_state == "awaiting_decision" else
                "blocked" if publication.release_state == "ready" else
                "checking" if publication.checking and not publication.overdue else
                "waiting" if publication.publish_at > now or publication.time_checked and not publication.overdue
                else "blocked"
            )
        results.append(project.model_copy(update={
            "completed": overrides.get(
                project.id, bool(send_tasks) and not needs_review and all(task.send_complete for task in send_tasks),
            ),
            "send_needs_review": needs_review,
            "send_partial_failure": any(task.send_partial_failure for task in send_tasks),
            "activity": project_activity(states, project.id in ready_projects),
            "send_queue": queue_by_project.get(project.id),
            "publication_status": publication_status,
            "preload_publish_at": publication.publish_at if publication is not None else None,
        }))
    return results


class Projects:
    def __init__(self, database: UnitOfWork):
        self.database = database

    def create(
        self, actor: Principal, command: ProjectCreate, parts: ProjectParts | None = None,
        *, confirm_duration_mismatch: bool = False, target_part_count: int | None = None,
        preload: tuple[str, int] | None = None,
    ) -> Project:
        if parts is not None and parts.source is not None and not confirm_duration_mismatch:
            message = duration_mismatch_message(parts.source, parts.target)
            if message is not None:
                raise WorkbenchError(409, "project_duration_mismatch", message)
        name = command.name
        if not name:
            video_title = command.target_bvid
            part_title = f"P{command.target_page}"
            if parts is not None:
                video_title = (parts.target.video_title or "").strip() or video_title
                part_title = parts.target.title.strip() or part_title
            name = video_title if target_part_count == 1 else f"{video_title} - {part_title}"
        project = Project(id=uuid4().hex, name=name, **command.model_dump(exclude={"name"}))
        with self.database(write=True) as repository:
            if preload is not None:
                account_id, publish_at = preload
                account = repository.bilibili_account(actor.id)
                if account is None or account.account_id != account_id:
                    raise WorkbenchError(409, "bilibili_account_changed", "主账号已变更，请重新读取稿件")
                if (command.target_bvid, command.target_page) in repository.existing_target_parts(
                    actor.id, {command.target_bvid},
                ):
                    raise WorkbenchError(409, "preload_project_exists", "项目已创建")
            settings = repository.sending_settings(actor.id)
            notice_text = settings.repost_notice_text if settings.repost_notice_enabled else None
            project = repository.add_project(actor.id, project, repost_notice_text=notice_text)
            if parts:
                repository.save_video_parts(project.id, parts)
            if preload is not None:
                repository.save_publication(Publication(project.id, account_id, publish_at))
        return project.model_copy(update={"preload_publish_at": publish_at}) if preload is not None else project

    def require(self, actor: Principal, project_id: str) -> None:
        with self.database() as repository:
            require_project(repository, actor, project_id)

    def delete(self, actor: Principal, project_id: str) -> None:
        with self.database(write=True) as repository:
            require_project(repository, actor, project_id)
            if repository.has_active_project_tasks(project_id):
                raise WorkbenchError(409, "project_tasks_active", "请先暂停项目中的活动任务，或等待任务结束")
            repository.delete_project(project_id)

    def inputs(self, actor: Principal, project_id: str) -> ProjectInputs:
        with self.database() as repository:
            require_project(repository, actor, project_id)
            workflow = repository.workflow(project_id)
            snapshots = repository.snapshots(project_id)
            subtitles = repository.subtitles(project_id)
            if workflow is not None:
                if workflow.snapshot_id is not None and all(s.id != workflow.snapshot_id for s in snapshots):
                    workflow.snapshot_id = None
                subtitle_ids = {subtitle.subtitle_version_id for subtitle in subtitles}
                if workflow.foreign_subtitle_id not in subtitle_ids:
                    workflow.foreign_subtitle_id = None
                if workflow.chinese_subtitle_id not in subtitle_ids:
                    workflow.chinese_subtitle_id = None
                if workflow.analysis_id is not None and repository.run(project_id, workflow.analysis_id) is None:
                    workflow.analysis_id = None
                if workflow.review is not None and project_id not in repository.projects_with_current_review([project_id]):
                    workflow.review = None
            return ProjectInputs(
                parts=repository.video_parts(project_id),
                snapshots=snapshots,
                merge_snapshot_ids=[snapshot.id for snapshot in repository.merge_sources(project_id, snapshots)],
                subtitles=subtitles,
                send_in_queue=repository.has_project_send_in_queue(project_id),
                workflow=workflow,
            )

    def snapshot_items(
        self, actor: Principal, project_id: str, snapshot_id: str, cursor: str | None, limit: int,
        page_number: int | None = None,
    ) -> SnapshotItemPage:
        if cursor is not None and page_number is not None:
            raise WorkbenchError(422, "invalid_pagination", "不能同时指定页码和游标")
        scope = ["snapshot-items", project_id, snapshot_id]
        after = decode_cursor(scope, cursor, valid_id=_valid_item_cursor)
        with self.database() as repository:
            require_project(repository, actor, project_id)
            snapshot = require_snapshot(repository, project_id, snapshot_id)
            total = repository.snapshot_item_count(snapshot.id)
            last_page = max(1, (total + limit - 1) // limit)
            offset = (min(page_number or 1, last_page) - 1) * limit
            items = repository.snapshot_items(snapshot.id, tuple(loads(after)) if after else None, limit + 1,
                                              offset=offset)
        shown = items[:limit]
        for item in shown:
            item.source_name = snapshot.item_origin(item.id)
        next_cursor = encode_cursor(scope, dumps([shown[-1].time_ms, shown[-1].id])) if len(items) > limit else None
        return SnapshotItemPage(items=shown, next_cursor=next_cursor, total_count=total)

    def snapshot_preview(
        self, actor: Principal, project_id: str, snapshot_ids: list[str], limit: int,
        page_number: int | None = None,
    ) -> SnapshotPreviewPage:
        ids = sorted(set(snapshot_ids))
        with self.database() as repository:
            require_project(repository, actor, project_id)
            snapshots = {snapshot.id: snapshot for snapshot in repository.snapshots(project_id)}
            selected = [snapshots.get(snapshot_id) for snapshot_id in ids]
            if any(snapshot is None for snapshot in selected):
                raise WorkbenchError(404, "snapshot_not_found", "找不到弹幕快照")
            if any(snapshot.state != "complete" for snapshot in selected if snapshot is not None):
                raise WorkbenchError(409, "snapshot_incomplete", "弹幕快照尚未完成")
            total = sum(repository.snapshot_item_count(snapshot_id) for snapshot_id in ids)
            last_page = max(1, (total + limit - 1) // limit)
            offset = (min(page_number or 1, last_page) - 1) * limit
            rows = repository.snapshot_preview_items(ids, limit, offset=offset)
        by_id = {snapshot.id: snapshot for snapshot in selected if snapshot is not None}
        items = []
        for snapshot_id, preview_key, item in rows:
            snapshot = by_id[snapshot_id]
            item.source_name = snapshot.item_origin(item.id)
            data = item.model_dump()
            data["id"] = preview_key
            items.append(SnapshotPreviewItem(**data, snapshot_id=snapshot_id, snapshot_name=snapshot.name))
        return SnapshotPreviewPage(items=items, next_cursor=None, total_count=total)

    def export_snapshot_items(
        self, actor: Principal, project_id: str, command: SnapshotExportOptions,
    ) -> list[SnapshotItem]:
        ids = list(dict.fromkeys(command.snapshot_ids))
        with self.database() as repository:
            require_project(repository, actor, project_id)
            for snapshot_id in ids:
                require_snapshot(repository, project_id, snapshot_id)
            return repository.snapshot_export_items(ids)

    def create_manual_snapshot(
        self, actor: Principal, project_id: str, command: ManualSnapshotCreate, key: str,
    ) -> Snapshot:
        request_hash = _digest(command.model_dump(mode="json"))
        with self.database(write=True) as repository:
            require_project(repository, actor, project_id)
            saved = repository.import_request(project_id, key)
            if saved is not None:
                if saved[0] != request_hash:
                    raise WorkbenchError(409, "idempotency_conflict", "幂等键已用于其他请求")
                snapshot = repository.snapshot(project_id, saved[1])
                if snapshot is None:
                    raise WorkbenchError(409, "idempotency_conflict", "幂等键对应的快照已不存在")
                return snapshot
            if repository.by_key(actor.id, project_id, key) or repository.bulk_receipt(project_id, key):
                raise WorkbenchError(409, "idempotency_conflict", "幂等键已用于其他请求")
            parts = repository.video_parts(project_id)
            if parts is None:
                raise WorkbenchError(409, "target_part_missing", "请先解析目标分 P")
            sid = uuid4().hex
            title = "手动添加弹幕"
            count = len(command.items)
            outside = sum(item.time_ms >= parts.target.duration_ms for item in command.items)
            repository.save_task(TaskRecord(
                task=Task(id=sid, project_id=project_id, creation_order=0, kind="import", state="succeeded",
                          version=1, progress=TaskProgress(done=count, total=count),
                          checkpoint=DownloadCheckpoint()),
                inputs=ImportOrigin(kind="import", title=title), created_by=actor.id,
                idempotency_key=key, source_bvid=None, source_page=None,
            ))
            snapshot = Snapshot(
                id=sid, mode="local", part=ManualPart(title=title, source_id=sid), range_kind="imported",
                state="draft", segment_count=0, item_count=0, outside_count=outside,
            )
            repository.save_snapshot(snapshot)
            entries = []
            for index, row in enumerate(command.items, 1):
                source_key = f"manual:{sid}:{index:05d}"
                raw = SourceItem(text=row.text, time_ms=row.time_ms, color=int(row.color[1:], 16),
                                 font_size=row.font_size, mode=row.mode)
                normalized = NormalizedItem(
                    source_key=source_key, delivery_key=source_key, time_ms=row.time_ms, text=row.text,
                    color_rgb=raw.color, font_size=row.font_size, mode=row.mode,
                )
                entries.append((raw, normalized))
            for start in range(0, count, 500):
                if repository.add_source_items(sid, entries[start:start + 500]) != len(entries[start:start + 500]):
                    raise RuntimeError("Could not persist manual snapshot items")
            snapshot.item_count = count
            snapshot.covered_until_ms = max(row.time_ms for row in command.items) + 1
            snapshot.state = "complete"
            snapshot.sequence = repository.next_snapshot_sequence(project_id)
            snapshot.content_hash = repository.snapshot_content_hash(sid)
            repository.save_snapshot(snapshot)
            workflow = repository.workflow(project_id) or Workflow()
            repository.save_workflow(project_id, workflow.with_inputs(snapshot_id=sid))
            repository.remember_import(project_id, key, request_hash, sid, True)
            return snapshot

    def merge_snapshots(self, actor: Principal, project_id: str, command: SnapshotMerge) -> Snapshot:
        with self.database(write=True) as repository:
            project = require_project(repository, actor, project_id)
            snapshots = repository.snapshots(project_id)
            if command.selection == "selected":
                ids = set(command.snapshot_ids)
                sources = sorted((s for s in snapshots if s.id in ids and s.state == "complete"
                                  and s.range_kind != "merged"), key=lambda s: s.sequence or 0)
            else:
                sources = repository.merge_sources(project_id, snapshots)
            members = [snapshot.id for snapshot in sources]
            if len(command.snapshot_ids) != len(members) or set(command.snapshot_ids) != set(members):
                raise WorkbenchError(409, "snapshot_set_changed", "可合并的原始快照已更新，请刷新后重试")
            for snapshot in snapshots:
                if snapshot.members == members:
                    return snapshot
            known = [source for source in sources if source.part.duration_ms is not None]
            unknown = [source for source in sources if source.part.duration_ms is None]
            shortest = min(known, key=lambda snapshot: snapshot.part.duration_ms, default=None)
            longest = max(known, key=lambda snapshot: snapshot.part.duration_ms, default=None)
            difference = longest.part.duration_ms - shortest.part.duration_ms if known else 0
            if difference > 1000 and not command.confirm_duration_mismatch:
                raise WorkbenchError(409, "snapshot_duration_mismatch", (
                    f"「{shortest.name}」时长 {_format_duration(shortest.part.duration_ms)}，"
                    f"「{longest.name}」时长 {_format_duration(longest.part.duration_ms)}，"
                    f"相差约 {_format_duration(difference)}。"
                ))
            task_id = uuid4().hex
            count = sum(snapshot.item_count for snapshot in sources)
            modes = {s.mode for s in sources}
            mode = "bilibili" if "bilibili" in modes else "local" if "local" in modes else "mock"
            representative = max(unknown, key=lambda snapshot: snapshot.covered_until_ms) if unknown else longest
            coverage = max(source.covered_until_ms for source in sources)
            snapshot = Snapshot(
                id=task_id, mode=mode, part=representative.part, range_kind="merged", state="complete",
                merged_name="合并" + "+".join(f"{source.sequence:02d}" for source in sources),
                member_names={source.id: source.name for source in sources},
                origin_names={f"{source.id}:{prefix}": name for source in sources
                              for prefix, name in source.origins.items()},
                outside_count=sum(s.outside_count for s in sources),
                members=members, member_parts={source.id: source.part for source in sources},
                segment_count=0, item_count=count, covered_until_ms=coverage,
            )
            local = "local" in modes or any(s.range_kind == "derived" for s in sources)
            repository.save_task(TaskRecord(
                task=Task(id=task_id, project_id=project_id, creation_order=0, kind="import" if local else "download", state="succeeded",
                          version=1, progress=TaskProgress(done=count, total=count), checkpoint=DownloadCheckpoint()),
                inputs=ImportOrigin(kind="import", title=snapshot.name) if local else TaskCreate(kind="download", mode=mode),
                created_by=actor.id, idempotency_key=f"merge:{task_id}",
                source_bvid=None if local else longest.part.bvid if longest else project.target_bvid,
                source_page=None if local else longest.part.page if longest else project.target_page,
            ))
            repository.save_snapshot(snapshot)
            for source in sources:
                repository.copy_snapshot_items(snapshot.id, source.id)
            snapshot.content_hash = repository.snapshot_content_hash(snapshot.id)
            repository.save_snapshot(snapshot)
            if mode == "bilibili":
                notice_text = repository.project_repost_notice_text(project_id)
                if notice_text is not None:
                    repository.add_repost_notice(snapshot.id, notice_text)
            return snapshot

    def select_snapshot(self, actor: Principal, project_id: str, snapshot_id: str) -> Workflow:
        with self.database(write=True) as repository:
            require_project(repository, actor, project_id)
            snapshot_id = require_snapshot(repository, project_id, snapshot_id).id
            workflow = repository.workflow(project_id) or Workflow()
            if workflow.snapshot_id != snapshot_id:
                workflow = workflow.with_inputs(snapshot_id=snapshot_id)
                repository.save_workflow(project_id, workflow)
            return workflow

    def mark_review_ready(self, actor: Principal, project_id: str, ready: ReviewReady) -> Workflow:
        with self.database(write=True) as repository:
            return self.confirm_review(repository, actor, project_id, ready)

    @staticmethod
    def confirm_review(repository: Repository, actor: Principal, project_id: str, ready: ReviewReady) -> Workflow:
        require_project(repository, actor, project_id)
        run = repository.run(project_id, ready.run_id)
        if run is None or run.state not in REVIEWABLE_RUN_STATES:
            raise WorkbenchError(409, "analysis_required", "请先完成分析")
        if run.trial:
            raise WorkbenchError(409, "trial_run_not_reviewable", "试运行结果不能提交发送")
        review = ReviewConfirmation(run_id=ready.run_id, token=uuid4().hex)
        workflow = (repository.workflow(project_id) or Workflow()).model_copy(update={"review": review})
        repository.save_workflow(project_id, workflow)
        return workflow

    def get(self, actor: Principal, project_id: str) -> ProjectDetail:
        with self.database() as repository:
            (project,) = with_project_status(repository, [require_project(repository, actor, project_id)])
            return ProjectDetail(
                **project.model_dump(),
                snapshot_ids=[snapshot.id for snapshot in repository.snapshots(project_id)],
                subtitle_version_ids=[version.subtitle_version_id for version in repository.subtitles(project_id)],
                run_ids=repository.run_ids(project_id),
            )

    def rename(self, actor: Principal, project_id: str, command: ProjectRename) -> Project:
        with self.database(write=True) as repository:
            project = require_project(repository, actor, project_id)
            repository.rename_project(project_id, command.name)
            (updated,) = with_project_status(repository, [project.model_copy(update={"name": command.name})])
        return updated

    def set_completion(self, actor: Principal, project_id: str, command: ProjectCompletion) -> Project:
        with self.database(write=True) as repository:
            project = require_project(repository, actor, project_id)
            if command.completed and repository.has_active_project_tasks(project_id):
                raise WorkbenchError(409, "project_tasks_active", "请等待当前任务结束后再标记为完成")
            repository.set_completion_override(project_id, command.completed)
            (updated,) = with_project_status(repository, [project])
        return updated

    def list(self, actor: Principal, cursor: str | None, limit: int) -> Page[Project]:
        scope = ["projects-by-creation", actor.id]
        after = decode_cursor(scope, cursor, valid_id=valid_creation_cursor)
        before = int(after) if after else None
        with self.database() as repository:
            projects = with_project_status(repository, repository.projects(actor.id, before, limit + 1))
        next_cursor = encode_cursor(scope, str(projects[limit - 1].creation_order)) if len(projects) > limit else None
        return Page(items=projects[:limit], next_cursor=next_cursor)

