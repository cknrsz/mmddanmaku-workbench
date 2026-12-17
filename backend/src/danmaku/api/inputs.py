from typing import Annotated

from fastapi import APIRouter, Header, Query, Request, Response
from starlette.concurrency import run_in_threadpool

from danmaku.adapters.export_writer import serialize
from danmaku.api.workbench import Cursor, Limit, ReadSession, WriteSession
from danmaku.domain.imports import ImportOptions, ImportPreview, ImportResult, MAX_BYTES
from danmaku.domain.inputs import (
    MAX_SUBTITLE_BYTES, DownloadMode, ManualSnapshotCreate, ProjectInputs, ReviewReady, Snapshot,
    SnapshotExportOptions, SnapshotItemPage, SnapshotMerge, SnapshotPreviewPage, SnapshotSelection,
    SubtitleFormat, SubtitleLanguage, SubtitleVersion, VideoPart, Workflow,
)
from danmaku.domain.processing import public_danmaku_record
from danmaku.domain.workbench import Bvid, ErrorResponse, ResourceId, WorkbenchError

router = APIRouter(responses={422: {"model": ErrorResponse}})


IMPORT_BODY = {"requestBody": {"required": True, "content": {
    "application/octet-stream": {"schema": {"type": "string", "format": "binary"}},
}}}


async def import_body(request: Request, session: WriteSession, project_id: str) -> bytes:
    await run_in_threadpool(request.app.state.projects.require, session.principal, project_id)
    if request.headers.get("content-type", "").split(";", 1)[0].strip() != "application/octet-stream":
        raise WorkbenchError(415, "import_content_type", "请上传文件或文本字节")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > MAX_BYTES:
            raise WorkbenchError(413, "import_size", "导入内容超过 10 MiB")
        data.extend(chunk)
    return bytes(data)


@router.post("/projects/{project_id}/imports/preview", openapi_extra=IMPORT_BODY)
async def preview_import(request: Request, session: WriteSession, project_id: ResourceId,
                         options: Annotated[ImportOptions, Query()]) -> ImportPreview:
    data = await import_body(request, session, project_id)
    return await run_in_threadpool(request.app.state.imports.process, session.principal, project_id, data, options)


@router.post("/projects/{project_id}/imports", openapi_extra=IMPORT_BODY, responses={409: {"model": ErrorResponse}})
async def confirm_import(
    request: Request, session: WriteSession, project_id: ResourceId, options: Annotated[ImportOptions, Query()],
    idempotency_key: Annotated[str, Header(pattern=r"^[!-~]{1,128}$")],
    preview_token: Annotated[str, Header(max_length=64)],
    independent: Annotated[bool, Header()] = False, accept_possible: Annotated[bool, Header()] = False,
) -> ImportResult:
    data = await import_body(request, session, project_id)
    return await run_in_threadpool(request.app.state.imports.process, session.principal, project_id, data, options,
                                   idempotency_key, preview_token, independent, accept_possible)


@router.get("/videos/{bvid}/parts")
async def video_parts(
    request: Request, _session: ReadSession, bvid: Bvid, source: DownloadMode = "mock",
) -> list[VideoPart]:
    return await request.app.state.download.parts(source, bvid)


@router.get("/projects/{project_id}/inputs")
def project_inputs(request: Request, session: ReadSession, project_id: ResourceId) -> ProjectInputs:
    return request.app.state.projects.inputs(session.principal, project_id)


@router.get("/projects/{project_id}/snapshots/{snapshot_id}/items")
def snapshot_items(
    request: Request, session: ReadSession, project_id: ResourceId, snapshot_id: ResourceId,
    cursor: Cursor = None, limit: Limit = 100, page: Annotated[int | None, Query(ge=1)] = None,
) -> SnapshotItemPage:
    return request.app.state.projects.snapshot_items(session.principal, project_id, snapshot_id, cursor, limit, page)


@router.get("/projects/{project_id}/snapshots/preview")
def snapshot_preview(
    request: Request, session: ReadSession, project_id: ResourceId,
    snapshot_ids: Annotated[list[ResourceId], Query(min_length=1)],
    limit: Limit = 100, page: Annotated[int | None, Query(ge=1)] = None,
) -> SnapshotPreviewPage:
    return request.app.state.projects.snapshot_preview(session.principal, project_id, snapshot_ids, limit, page)


@router.post("/projects/{project_id}/snapshots/manual", status_code=201, responses={409: {"model": ErrorResponse}})
def create_manual_snapshot(
    request: Request, session: WriteSession, project_id: ResourceId, command: ManualSnapshotCreate,
    idempotency_key: Annotated[str, Header(pattern=r"^[!-~]{1,128}$")],
) -> Snapshot:
    return request.app.state.projects.create_manual_snapshot(session.principal, project_id, command, idempotency_key)


@router.post("/projects/{project_id}/snapshots/export", response_class=Response,
             responses={200: {"content": {
                 "application/octet-stream": {"schema": {"type": "string", "format": "binary"}},
             }}})
def export_snapshots(
    request: Request, session: WriteSession, project_id: ResourceId, command: SnapshotExportOptions,
) -> Response:
    items = request.app.state.projects.export_snapshot_items(session.principal, project_id, command)
    records = [public_danmaku_record(
        time_ms=item.time_ms, text=item.text, color_rgb=item.color_rgb,
        font_size=item.font_size, mode=item.mode,
    ) for item in items]
    content = serialize(command.format, records)
    name = f"snapshot-danmaku.{command.format}"
    return Response(content, media_type="application/octet-stream",
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


@router.post("/projects/{project_id}/snapshots/merge", responses={409: {"model": ErrorResponse}})
def merge_snapshots(request: Request, session: WriteSession, project_id: ResourceId, command: SnapshotMerge) -> Snapshot:
    return request.app.state.projects.merge_snapshots(session.principal, project_id, command)


@router.put("/projects/{project_id}/workflow/snapshot")
def select_snapshot(
    request: Request, session: WriteSession, project_id: ResourceId, command: SnapshotSelection,
) -> Workflow:
    return request.app.state.projects.select_snapshot(session.principal, project_id, command.snapshot_id)


@router.put("/projects/{project_id}/workflow/review", responses={409: {"model": ErrorResponse}})
def mark_review_ready(request: Request, session: WriteSession, project_id: ResourceId, command: ReviewReady) -> Workflow:
    return request.app.state.projects.mark_review_ready(session.principal, project_id, command)


@router.delete("/projects/{project_id}/workflow/subtitles/{language}")
def clear_subtitle_language(
    request: Request, session: WriteSession, project_id: ResourceId, language: SubtitleLanguage,
) -> Workflow:
    return request.app.state.subtitles.clear_language(session.principal, project_id, language)


@router.post(
    "/projects/{project_id}/subtitles", status_code=201,
    openapi_extra={"requestBody": {"required": True, "content": {
        "application/octet-stream": {"schema": {"type": "string", "format": "binary"}},
    }}},
)
async def upload_subtitle(
    request: Request, session: WriteSession, project_id: ResourceId,
    format: Annotated[SubtitleFormat, Query()],
    filename: Annotated[str | None, Query(max_length=255)] = None,
    language: SubtitleLanguage | None = None,
) -> SubtitleVersion:
    if request.headers.get("content-type", "").split(";", 1)[0].strip() != "application/octet-stream":
        raise WorkbenchError(415, "subtitle_content_type", "请上传 ASS、SRT 或 TXT 文件字节")
    await run_in_threadpool(request.app.state.projects.require, session.principal, project_id)
    content = bytearray()
    async for chunk in request.stream():
        if len(content) + len(chunk) > MAX_SUBTITLE_BYTES:
            raise WorkbenchError(413, "subtitle_too_large", "字幕文件超过 2 MiB")
        content.extend(chunk)
    return await run_in_threadpool(
        request.app.state.subtitles.upload, session.principal, project_id, bytes(content), format, filename,
        language,
    )


@router.delete("/projects/{project_id}/subtitles/{version_id}", status_code=204, responses={
    404: {"model": ErrorResponse}, 409: {"model": ErrorResponse},
})
def delete_subtitle(request: Request, session: WriteSession, project_id: ResourceId, version_id: ResourceId) -> None:
    request.app.state.subtitles.delete(session.principal, project_id, version_id)
