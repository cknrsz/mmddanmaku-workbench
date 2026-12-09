from datetime import UTC, datetime, timedelta

from danmaku.application.ports import Repository
from danmaku.domain.workbench import Principal, SendCheckpoint, SendRuntime, Task, TaskRecord, WorkbenchError


def require_task(repository: Repository, actor: Principal, task_id: str) -> TaskRecord:
    record = repository.task(task_id, actor.id)
    if record is None:
        raise WorkbenchError(404, "task_not_found", "找不到任务")
    return record


def advance(repository: Repository, record: TaskRecord, **changes) -> Task:
    previous = record.task
    task = previous.model_copy(update={"version": previous.version + 1, **changes})
    if isinstance(previous.checkpoint, SendCheckpoint) and isinstance(task.checkpoint, SendCheckpoint):
        runtime = previous.checkpoint.runtime
        checkpoint = task.checkpoint
        active = (checkpoint.started and checkpoint.publication != "pending" and not checkpoint.waiting_after_priority
                  and (task.state in {"running", "backoff"}
                       or (task.state == "queued" and task.next_attempt_at is not None
                           and (head := repository.send_queue_head(record.created_by)) is not None
                           and head.id == task.id)))
        if active or (runtime is not None and runtime.active_since is not None):
            now = datetime.now(UTC)
            elapsed_ms = runtime.elapsed_ms if runtime is not None else 0
            if runtime is not None and runtime.active_since is not None:
                now = max(now, runtime.active_since)
                elapsed_ms += (now - runtime.active_since) // timedelta(milliseconds=1)
            runtime = SendRuntime(elapsed_ms=elapsed_ms, active_since=now if active else None)
        if runtime != checkpoint.runtime:
            task = task.model_copy(update={"checkpoint": checkpoint.model_copy(update={"runtime": runtime})})
    record.task = task
    repository.save_task(record)
    return task
