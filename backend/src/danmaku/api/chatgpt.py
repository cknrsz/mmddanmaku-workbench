from fastapi import APIRouter, Request, Response
from pydantic import BaseModel

from danmaku.api.workbench import ReadSession, WriteSession
from danmaku.domain.chatgpt import ChatGPTCatalog, ChatGPTStatus
from danmaku.domain.workbench import Command, ErrorResponse, ResourceId

router = APIRouter(prefix="/settings/llm/chatgpt", responses={422: {"model": ErrorResponse}})


class LoginStart(Command):
    account_id: ResourceId | None = None
    consent: bool = False
    new_registration: bool = False


class AccountChoice(Command):
    account_id: ResourceId


class LogoutResult(BaseModel):
    status: ChatGPTStatus
    revocation_confirmed: bool


@router.get("/status")
async def status(request: Request, response: Response, session: ReadSession) -> ChatGPTStatus:
    response.headers["Cache-Control"] = "no-store"
    return request.app.state.chatgpt.status(session.principal.id)


@router.post("/login", status_code=202)
async def login(request: Request, response: Response, session: WriteSession, command: LoginStart) -> ChatGPTStatus:
    response.headers["Cache-Control"] = "no-store"
    return await request.app.state.chatgpt.start(
        session.principal.id, command.account_id, command.consent, command.new_registration,
    )


@router.post("/welcome")
async def welcome(request: Request, response: Response, session: WriteSession) -> ChatGPTStatus:
    response.headers["Cache-Control"] = "no-store"
    return await request.app.state.chatgpt.acknowledge(session.principal.id)


@router.delete("/login")
async def cancel(request: Request, response: Response, session: WriteSession) -> ChatGPTStatus:
    response.headers["Cache-Control"] = "no-store"
    return await request.app.state.chatgpt.cancel(session.principal.id)


@router.put("/account")
async def select(request: Request, response: Response, session: WriteSession, command: AccountChoice) -> ChatGPTStatus:
    response.headers["Cache-Control"] = "no-store"
    return await request.app.state.chatgpt.select(session.principal.id, command.account_id)


@router.post("/logout")
async def logout(request: Request, response: Response, session: WriteSession, command: AccountChoice) -> LogoutResult:
    response.headers["Cache-Control"] = "no-store"
    service = request.app.state.chatgpt
    owner = session.principal.id
    confirmed = await service.logout(owner, command.account_id)
    return LogoutResult(status=service.status(owner), revocation_confirmed=confirmed)


@router.get("/models")
async def models(request: Request, response: Response, session: ReadSession) -> ChatGPTCatalog:
    response.headers["Cache-Control"] = "no-store"
    return request.app.state.chatgpt.catalog(session.principal.id)


@router.post("/models", status_code=202)
async def refresh_models(request: Request, response: Response, session: WriteSession) -> ChatGPTCatalog:
    response.headers["Cache-Control"] = "no-store"
    return request.app.state.chatgpt.refresh(session.principal.id)
