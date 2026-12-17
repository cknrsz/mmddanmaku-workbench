from typing import Annotated

from fastapi import APIRouter, Header, Request, Response

from danmaku.api.workbench import ReadSession, WriteSession
from danmaku.domain.presets import (
    PresetDeactivate, PresetDuplicate, PresetImportPayload, PresetImportPreview, PresetSpec, PresetUpdate,
    PresetVersionView, PresetView,
)
from danmaku.domain.workbench import ErrorResponse, ResourceId

router = APIRouter(responses={
    404: {"model": ErrorResponse},
    409: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
})


@router.get("/presets")
def list_presets(
    request: Request, response: Response, session: ReadSession, include_inactive: bool = False,
) -> list[PresetView]:
    response.headers["Cache-Control"] = "no-store"
    return request.app.state.presets.list(session.principal, include_inactive=include_inactive)


@router.post("/presets", status_code=201)
def create_preset(request: Request, response: Response, session: WriteSession, command: PresetSpec) -> PresetView:
    response.headers["Cache-Control"] = "no-store"
    return request.app.state.presets.create(session.principal, command)


@router.post("/presets/import/preview")
def preview_preset_import(
    request: Request, response: Response, session: WriteSession, command: PresetImportPayload,
) -> PresetImportPreview:
    response.headers["Cache-Control"] = "no-store"
    return request.app.state.presets.preview_import(session.principal, command.content)


@router.post("/presets/import", status_code=201)
def confirm_preset_import(
    request: Request, response: Response, session: WriteSession, command: PresetImportPayload,
    preview_token: Annotated[str, Header(min_length=1, max_length=64)],
) -> PresetView:
    response.headers["Cache-Control"] = "no-store"
    return request.app.state.presets.confirm_import(session.principal, command.content, preview_token)


@router.get("/presets/{preset_id}")
def get_preset(request: Request, response: Response, session: ReadSession, preset_id: ResourceId) -> PresetView:
    response.headers["Cache-Control"] = "no-store"
    return request.app.state.presets.get(session.principal, preset_id)


@router.put("/presets/{preset_id}")
def update_preset(
    request: Request, response: Response, session: WriteSession, preset_id: ResourceId, command: PresetUpdate,
) -> PresetView:
    response.headers["Cache-Control"] = "no-store"
    return request.app.state.presets.update(session.principal, preset_id, command)


@router.get("/presets/{preset_id}/versions")
def list_preset_versions(
    request: Request, response: Response, session: ReadSession, preset_id: ResourceId,
) -> list[PresetVersionView]:
    response.headers["Cache-Control"] = "no-store"
    return request.app.state.presets.versions(session.principal, preset_id)


@router.post("/presets/{preset_id}/duplicate", status_code=201)
def duplicate_preset(
    request: Request, response: Response, session: WriteSession, preset_id: ResourceId,
    command: PresetDuplicate | None = None,
) -> PresetView:
    response.headers["Cache-Control"] = "no-store"
    return request.app.state.presets.duplicate(session.principal, preset_id, command or PresetDuplicate())


@router.post("/presets/{preset_id}/deactivate")
def deactivate_preset(
    request: Request, response: Response, session: WriteSession, preset_id: ResourceId,
    command: PresetDeactivate,
) -> PresetView:
    response.headers["Cache-Control"] = "no-store"
    return request.app.state.presets.deactivate(session.principal, preset_id, command)


@router.delete("/presets/{preset_id}", status_code=204)
def delete_preset(request: Request, session: WriteSession, preset_id: ResourceId) -> None:
    request.app.state.presets.delete(session.principal, preset_id)


@router.get("/presets/{preset_id}/export")
def export_preset(request: Request, response: Response, session: ReadSession, preset_id: ResourceId) -> PresetSpec:
    response.headers["Cache-Control"] = "no-store"
    return request.app.state.presets.export(session.principal, preset_id)
