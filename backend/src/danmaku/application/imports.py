from collections.abc import Callable
from hashlib import sha256
from json import dumps
from pathlib import PureWindowsPath
from uuid import uuid4

from danmaku.application.ports import Repository, UnitOfWork
from danmaku.application.projects import require_project
from danmaku.application.tasks.state import advance
from danmaku.domain.imports import ImportOptions, ImportPreview, ImportResult, ParsedImport
from danmaku.domain.inputs import LocalPart, NormalizedItem, Snapshot, SourceItem, Workflow
from danmaku.domain.workbench import (
    DownloadCheckpoint, ImportOrigin, Principal, Task, TaskProgress, TaskRecord, WorkbenchError,
)

CHUNK_SIZE = 500


def digest(value: object) -> str:
    return sha256(dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def select_input(repository: Repository, project_id: str, sid: str) -> None:
    workflow = repository.workflow(project_id) or Workflow()
    if workflow.snapshot_id != sid:
        repository.save_workflow(project_id, workflow.with_inputs(snapshot_id=sid))


class Imports:
    def __init__(self, database: UnitOfWork, parse: Callable[[bytes, ImportOptions], ParsedImport]):
        self.database = database
        self.parse = parse

    def process(self, actor: Principal, project_id: str, raw: bytes, options: ImportOptions,
                key: str | None = None, token: str | None = None, independent: bool = False,
                accept_possible: bool = False) -> ImportPreview | ImportResult:
        title = PureWindowsPath(options.filename).name if options.filename else "导入文件"
        if not title.strip() or any(ord(char) < 32 for char in title):
            raise WorkbenchError(422, "invalid_filename", "文件名无效")
        parsed = self.parse(raw, options)
        hashes = [digest(i.model_dump()) for i in parsed.items]
        fingerprint = digest(hashes)
        unordered = digest(sorted(hashes))
        preview_key = digest([project_id, actor.id, options.model_dump(), sha256(raw).hexdigest(), 1])
        request_hash = digest([preview_key, independent, accept_possible])
        with self.database(write=key is not None) as repo:
            require_project(repo, actor, project_id)
            if key is not None:
                saved = repo.import_request(project_id, key)
                if saved and saved[0] == request_hash:
                    if saved[2]:
                        return ImportResult(snapshot=repo.snapshot(project_id, saved[1]))
                    return ImportResult(task=repo.task(saved[1]).task)
                if saved or repo.by_key(actor.id, project_id, key) or repo.bulk_receipt(project_id, key):
                    raise WorkbenchError(409, "idempotency_conflict", "幂等键已用于其他请求")
                if parsed.errors or not parsed.items:
                    raise WorkbenchError(422, "import_invalid", "请修正导入错误后重试")
            parts = repo.video_parts(project_id)
            if not parts:
                raise WorkbenchError(409, "target_part_missing", "请先解析目标分 P")
            outside = sum(i.time_ms >= parts.target.duration_ms for i in parsed.items)
            local = [s for s in repo.snapshots(project_id) if s.range_kind == "imported"
                     and (s.state == "complete" or repo.task(s.id).task.state not in {"failed", "cancelled"})]
            exact = [s for s in local if s.part.fingerprint == fingerprint]
            match = next((s for s in exact if s.state == "complete"), exact[0] if exact else None)
            others = [s for s in local if s.part.fingerprint != fingerprint]
            overlaps = repo.overlapping_imports([s.id for s in others], {bytes.fromhex(h) for h in hashes})
            possible = [s for s in others if s.part.unordered_hash == unordered or s.id in overlaps
                        or (options.filename and s.part.kind == "file" and s.part.title == title)]
            scope = [preview_key, parts.target.duration_ms, [s.id for s in possible]]
            expected = digest([scope, match.id if match else None])
            if key is None:
                return ImportPreview(
                    token=expected, fingerprint=fingerprint, total=len(hashes) + len(parsed.errors),
                    valid=len(hashes), outside_count=outside, errors=parsed.errors, blank_count=parsed.blank_count,
                    sample=parsed.items[:10], format=parsed.format, encoding=parsed.encoding,
                    duplicate=match.name if match else None,
                    possible=[s.name for s in possible],
                )
            # A concurrent default import can turn a new material into a reusable one.
            concurrent_reuse = match and not independent and token == digest([scope, None])
            if expected != token and not concurrent_reuse:
                raise WorkbenchError(409, "preview_changed", "材料、选项或来源已变化，请重新预览")
            if match and not independent:
                reused = match.state == "complete"
                repo.remember_import(project_id, key, request_hash, match.id, reused)
                if reused:
                    select_input(repo, project_id, match.id)
                    return ImportResult(snapshot=match)
                return ImportResult(task=repo.task(match.id).task)
            if possible and not accept_possible:
                raise WorkbenchError(409, "possible_duplicate", "可能包含已导入的弹幕，请确认另存")
            sid = uuid4().hex
            assert parsed.format is not None
            task = repo.save_task(TaskRecord(
                task=Task(id=sid, project_id=project_id, creation_order=0, kind="import", state="queued",
                          version=1, progress=TaskProgress(total=len(hashes)), checkpoint=DownloadCheckpoint()),
                inputs=ImportOrigin(kind="import", title=title), created_by=actor.id,
                idempotency_key=key, source_bvid=None, source_page=None,
            ))
            part = LocalPart(kind="file" if options.filename else "paste", title=title, format=parsed.format,
                             source_id=sid, fingerprint=fingerprint, unordered_hash=unordered)
            repo.save_snapshot(Snapshot(id=sid, mode="local", range_kind="imported", part=part,
                                        segment_count=0, outside_count=outside))
            for start in range(0, len(hashes), CHUNK_SIZE):
                repo.stage_items(sid, start, parsed.items[start:start + CHUNK_SIZE])
            repo.remember_import(project_id, key, request_hash, sid, False)
            return ImportResult(task=task)


def save_import_chunk(repo: Repository, record: TaskRecord) -> Task:
    task = record.task
    snapshot = repo.snapshot(task.project_id, task.id)
    assert snapshot is not None and snapshot.state == "draft"
    items = []
    if snapshot.range_kind == "derived":
        for item in repo.take_derived(task.id, task.progress.done):
            raw = SourceItem(text=item.text, time_ms=item.time_ms, font_size=item.font_size, mode=item.mode,
                             color=item.color_rgb if item.color_rgb is not None else "special")
            items.append((raw, item))
    else:
        rows = repo.take_items(task.id, task.progress.done)
        for index, row in enumerate(rows, task.progress.done + 1):
            key = f"local:{task.id}:{index:05d}"
            color_rgb = row.color if isinstance(row.color, int) else None
            items.append((row, NormalizedItem(source_key=key, delivery_key=key, time_ms=row.time_ms,
                                              text=row.text, color_rgb=color_rgb, font_size=row.font_size, mode=row.mode,
                                              diagnostic="unsupported_color" if color_rgb is None else None)))
    if repo.add_source_items(task.id, items) != len(items):
        raise ValueError("Inconsistent import checkpoint")
    snapshot.item_count += len(items)
    snapshot.covered_until_ms = max(snapshot.covered_until_ms, max(i.time_ms for _, i in items) + 1)
    state = "paused" if task.state == "pausing" else "running"
    if snapshot.item_count == task.progress.total:
        snapshot.state = "complete"
        snapshot.sequence = repo.next_snapshot_sequence(task.project_id)
        snapshot.content_hash = repo.snapshot_content_hash(task.id)
        select_input(repo, task.project_id, task.id)
        state = "succeeded"
    repo.save_snapshot(snapshot)
    if snapshot.state == "complete" and snapshot.mode == "bilibili":
        notice = repo.project_repost_notice_text(task.project_id)
        if notice is not None:
            repo.add_repost_notice(task.id, notice)
    return advance(repo, record, state=state, progress=TaskProgress(done=snapshot.item_count, total=task.progress.total),
                   checkpoint=DownloadCheckpoint(completed_batches=task.checkpoint.completed_batches + 1))
