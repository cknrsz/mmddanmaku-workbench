from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field

from danmaku.domain.inputs import VideoPart, Workflow
from danmaku.domain.workbench import Bvid, Command, NumericId, PageNumber, ResourceId, SendReplacement, Task, TaskControl


@dataclass(frozen=True)
class ArchivePublication:
    publish_at: int
    published: bool = False


@dataclass(frozen=True)
class Publication:
    project_id: str
    account_id: str
    publish_at: int
    task_id: str | None = None
    check_after: float = 0
    checks: int = 0
    overdue: bool = False
    checking: bool = False
    due_observed: bool = False
    time_checked: bool = False
    release_state: Literal["awaiting_decision", "ready"] | None = None


class PreloadPart(BaseModel):
    part: VideoPart
    publish_at: int
    already_created: bool = False


class PreloadProject(Command):
    bvid: Bvid
    page: PageNumber


class OverduePublicationDetails(BaseModel):
    task: SendReplacement
    project_id: str
    account_id: NumericId


class SendReconfirmation(BaseModel):
    task: SendReplacement
    project_id: str
    workflow: Workflow


class OverduePublication(Command):
    task_id: ResourceId
    send: bool = Field(strict=True)


class PublicationRefresh(BaseModel):
    task: Task
    publish_at: int
    outcome: Literal["unchanged", "rescheduled", "published"]


class PublicationDecision(TaskControl):
    send: bool = Field(strict=True)
