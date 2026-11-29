from fastapi import APIRouter, Request, Response

from danmaku.api.workbench import ReadSession, WriteSession
from danmaku.domain.publication import (
    OverduePublication, OverduePublicationDetails, PreloadPart, PreloadProject, PublicationDecision,
    PublicationRefresh, SendReconfirmation,
)
from danmaku.domain.workbench import ErrorResponse, Project, ResourceId, SendReplacement, Task, TaskControl

router = APIRouter(responses={422: {"model": ErrorResponse}})


@router.get("/preload/parts")
async def preload_parts(request: Request, session: ReadSession, response: Response) -> list[PreloadPart]:
    response.headers["Cache-Control"] = "no-store"
    return await request.app.state.preload.candidates(session.principal)


@router.post("/preload/projects", status_code=201)
async def preload_project(request: Request, session: WriteSession, command: PreloadProject) -> Project:
    return await request.app.state.preload.create(session.principal, command)


@router.get("/preload/overdue")
def overdue_publication(request: Request, session: ReadSession, response: Response) -> str | None:
    response.headers["Cache-Control"] = "no-store"
    return request.app.state.preload.overdue(session.principal)


@router.get("/preload/overdue-details")
def overdue_publication_details(
    request: Request, session: ReadSession, response: Response,
) -> OverduePublicationDetails | None:
    response.headers["Cache-Control"] = "no-store"
    return request.app.state.preload.overdue_details(session.principal)


@router.post("/tasks/{task_id}/send-reconfirmation")
def reconfirm_send(
    request: Request, session: WriteSession, task_id: ResourceId, command: TaskControl,
) -> SendReconfirmation:
    replacement = SendReplacement(task_id=task_id, expected_version=command.expected_version)
    return request.app.state.preload.reconfirm(session.principal, replacement)


@router.post("/tasks/{task_id}/publication-refresh")
async def refresh_publication(
    request: Request, session: WriteSession, task_id: ResourceId, command: TaskControl,
) -> PublicationRefresh:
    return await request.app.state.preload.refresh(session.principal, task_id, command)


@router.post("/tasks/{task_id}/publication-decision")
async def decide_publication_refresh(
    request: Request, session: WriteSession, task_id: ResourceId, command: PublicationDecision,
) -> Task:
    return await request.app.state.preload.decide_refresh(session.principal, task_id, command)


@router.post("/preload/overdue", status_code=204)
async def decide_publication(request: Request, session: WriteSession, command: OverduePublication) -> Response:
    await request.app.state.preload.decide(session.principal, command)
    return Response(status_code=204)
