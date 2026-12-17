from uuid import uuid4

from danmaku.application.imports import CHUNK_SIZE, digest
from danmaku.application.projects import require_project
from danmaku.application.review.service import _require_review_write
from danmaku.domain.inputs import ReviewPart, Snapshot
from danmaku.domain.review import ReviewCommand, ReviewFilter
from danmaku.domain.workbench import DownloadCheckpoint, ImportOrigin, Task, TaskProgress, TaskRecord, WorkbenchError


def derive(database, actor, project_id: str, command: ReviewCommand, key: str) -> Task:
    request_hash = digest(["from-review", actor.id, command.model_dump()])
    with database(write=True) as repo:
        require_project(repo, actor, project_id)
        saved = repo.import_request(project_id, key)
        if saved and saved[0] == request_hash:
            return repo.task(saved[1]).task
        if saved or repo.by_key(actor.id, project_id, key) or repo.bulk_receipt(project_id, key):
            raise WorkbenchError(409, "idempotency_conflict", "请求键已用于其他操作")
        run = _require_review_write(repo, actor, project_id, command.run_id)
        parent = repo.snapshot(project_id, run.snapshot_id)
        parts = repo.video_parts(project_id)
        rows = repo.reviewed_items(run, parent, ReviewFilter(selected=True))
        items = []
        origins = set()
        for row in rows:
            item = row.original
            if item.checkbox_type:
                continue
            if not 0 <= row.time_ms <= 9007199254740991:
                raise WorkbenchError(422, "invalid_time", "请先修正负时间或过大的偏移")
            origins.add(row.source)
            items.append(row.effective.model_copy(update={
                "time_ms": row.time_ms, "delivery_key": item.delivery_key or item.source_key,
            }))
        if not items:
            raise WorkbenchError(422, "empty_snapshot", "请至少勾选一条普通弹幕")
        sid = uuid4().hex
        part = ReviewPart(title=f"审核另存 · {parent.sequence or parent.name}",
                          run_id=run.id, snapshot_id=parent.id)
        task = repo.save_task(TaskRecord(
            task=Task(id=sid, project_id=project_id, creation_order=0, kind="import", state="queued",
                      version=1, progress=TaskProgress(total=len(items)), checkpoint=DownloadCheckpoint()),
            inputs=ImportOrigin(kind="import", title=part.title), created_by=actor.id, idempotency_key=key,
            source_bvid=None, source_page=None,
        ))
        repo.save_snapshot(Snapshot(
            id=sid, mode=parent.mode, part=part, range_kind="derived", segment_count=0,
            origin_names={prefix: name for prefix, name in parent.origins.items() if name in origins},
            outside_count=sum(i.time_ms >= parts.target.duration_ms for i in items) if parts else 0,
        ))
        for start in range(0, len(items), CHUNK_SIZE):
            repo.stage_derived(sid, start, items[start:start + CHUNK_SIZE])
        repo.remember_import(project_id, key, request_hash, sid, False)
        return task
