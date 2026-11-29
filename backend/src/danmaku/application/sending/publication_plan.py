from dataclasses import dataclass

from danmaku.application.ports import Repository
from danmaku.application.tasks.state import require_task
from danmaku.domain.publication import Publication
from danmaku.domain.workbench import (
    TERMINAL_STATES, Principal, SendReplacement, Task, TaskRecord, WorkbenchError,
)

UPLOADER_RECONFIRMATION_REQUIRED = "send_uploader_reconfirmation_required"


@dataclass(frozen=True)
class PublicationRecovery:
    batch_id: str
    plan: Publication | None


def publication_for_send(
    repository: Repository, project_id: str, recovery: PublicationRecovery | None,
) -> Publication | None:
    plan = repository.publication(project_id)
    if plan is not None:
        return plan
    batch_id = repository.unpublished_batch(project_id)
    if recovery is not None and batch_id == recovery.batch_id:
        return recovery.plan
    if batch_id is not None or recovery is not None:
        raise WorkbenchError(409, "publication_queue_changed", "预装弹幕计划已更新，请重试", True)
    return None


def require_send_reconfirmation(
    repository: Repository, actor: Principal, replacement: SendReplacement,
) -> TaskRecord:
    record = require_task(repository, actor, replacement.task_id)
    task = record.task
    if (task.kind == "send" and task.version == replacement.expected_version
            and not repository.has_send_attempts(task.id)):
        plan = repository.publication(task.project_id)
        if (plan and plan.task_id == task.id and plan.overdue and task.state in {"queued", "paused"}
                or plan is None and task.state == "paused" and task.error is not None
                and task.error.code == UPLOADER_RECONFIRMATION_REQUIRED):
            return record
    raise WorkbenchError(409, "publication_queue_changed", "原投递批次已更新，请刷新后重新确认", True)


def may_reattach_publication(repository: Repository, task: Task) -> bool:
    return (task.state in TERMINAL_STATES and task.checkpoint.publication not in {"dispatch", "returned"}
            and not repository.publication_released(task.id))
