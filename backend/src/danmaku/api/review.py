from typing import Annotated

from fastapi import APIRouter, Header, Query, Request, Response
from pydantic import Field

from danmaku.adapters.export_writer import output_text, serialize
from danmaku.api.workbench import ReadSession, WriteSession
from danmaku.application.review.derive import derive
from danmaku.application.review.exports import prepare_export
from danmaku.application.review.local import bulk_text, deduplicate, duplicates
from danmaku.domain.processing import BulkPreview, BulkText, DedupPreview, DuplicatePair, DuplicateQuery, ExportOptions, ExportPreview
from danmaku.domain.review import (
    ReviewBulkChange, ReviewChange, ReviewCommand, ReviewCommit, ReviewFilter, ReviewOffset, ReviewPage, ReviewText,
)
from danmaku.domain.workbench import ErrorResponse, ResourceId, Task

router = APIRouter(responses={400: {"model": ErrorResponse}, 404: {"model": ErrorResponse},
                              409: {"model": ErrorResponse}, 422: {"model": ErrorResponse}})


class ReviewQuery(ReviewFilter):
    run_id: ResourceId
    cursor: str | None = Field(default=None, max_length=1024)
    limit: int = Field(default=100, ge=1, le=500)


@router.get("/projects/{project_id}/review")
def list_review(
    request: Request, session: ReadSession, project_id: ResourceId, query: Annotated[ReviewQuery, Query()],
) -> ReviewPage:
    filters = ReviewFilter.model_validate(query.model_dump(exclude={"run_id", "cursor", "limit"}))
    return request.app.state.review.list(session.principal, project_id, query.run_id, filters, query.cursor, query.limit)


@router.patch("/projects/{project_id}/review")
def update_review(
    request: Request, session: WriteSession, project_id: ResourceId, command: ReviewChange,
) -> ReviewCommit:
    return request.app.state.review.apply(session.principal, project_id, command)


@router.patch("/projects/{project_id}/review/selection")
def update_review_selection(
    request: Request, session: WriteSession, project_id: ResourceId, command: ReviewBulkChange,
) -> ReviewCommit:
    return request.app.state.review.apply_bulk(session.principal, project_id, command)


@router.patch("/projects/{project_id}/review/offset")
def update_review_offset(
    request: Request, session: WriteSession, project_id: ResourceId, command: ReviewOffset,
) -> ReviewCommit:
    return request.app.state.review.set_offset(session.principal, project_id, command)


@router.patch("/projects/{project_id}/review/text")
def update_review_text(
    request: Request, session: WriteSession, project_id: ResourceId, command: ReviewText,
) -> ReviewCommit:
    return request.app.state.review.set_text(session.principal, project_id, command)


@router.post("/projects/{project_id}/review/reset")
def reset_review(
    request: Request, session: WriteSession, project_id: ResourceId, command: ReviewCommand,
) -> ReviewCommit:
    return request.app.state.review.reset(session.principal, project_id, command)


PreviewToken = Annotated[str, Header(min_length=1, max_length=64)]
RequestKey = Annotated[str, Header(pattern=r"^[!-~]{1,128}$")]


@router.post("/projects/{project_id}/exports/preview")
def export_preview(request: Request, session: WriteSession, project_id: ResourceId,
                   command: ExportOptions) -> ExportPreview:
    return prepare_export(request.app.state.review.database, session.principal, project_id, command, output_text, serialize)


@router.post("/projects/{project_id}/exports", response_class=Response,
             responses={200: {"content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}}}})
def export_file(request: Request, session: WriteSession, project_id: ResourceId,
                command: ExportOptions, preview_token: Annotated[str | None, Header(max_length=64)] = None) -> Response:
    content = prepare_export(request.app.state.review.database, session.principal, project_id, command, output_text, serialize, preview_token or "")
    name = "review-report.json" if command.format == "report" else "danmaku." + command.format
    return Response(content, media_type="application/octet-stream",
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


@router.post("/projects/{project_id}/review/bulk-text/preview")
def preview_bulk_text(request: Request, session: WriteSession, project_id: ResourceId, command: BulkText) -> BulkPreview:
    return bulk_text(request.app.state.review.database, session.principal, project_id, command)


@router.patch("/projects/{project_id}/review/bulk-text")
def apply_bulk_text(request: Request, session: WriteSession, project_id: ResourceId, command: BulkText,
                    preview_token: PreviewToken, idempotency_key: RequestKey) -> ReviewCommit:
    return bulk_text(request.app.state.review.database, session.principal, project_id, command,
                     preview_token, idempotency_key)


@router.post("/projects/{project_id}/review/duplicates")
def review_duplicates(request: Request, session: WriteSession, project_id: ResourceId,
                      command: DuplicateQuery) -> list[DuplicatePair]:
    return duplicates(request.app.state.review.database, session.principal, project_id, command)


@router.post("/projects/{project_id}/snapshots/from-review", status_code=202)
def from_review(request: Request, session: WriteSession, project_id: ResourceId, command: ReviewCommand,
                idempotency_key: RequestKey) -> Task:
    return derive(request.app.state.review.database, session.principal, project_id, command, idempotency_key)


@router.post("/projects/{project_id}/review/deduplicate/preview")
def preview_dedup(request: Request, session: WriteSession, project_id: ResourceId,
                  command: DuplicateQuery) -> DedupPreview:
    return deduplicate(request.app.state.review.database, session.principal, project_id, command)


@router.patch("/projects/{project_id}/review/deduplicate")
def apply_dedup(request: Request, session: WriteSession, project_id: ResourceId, command: DuplicateQuery,
                preview_token: PreviewToken, idempotency_key: RequestKey) -> ReviewCommit:
    return deduplicate(request.app.state.review.database, session.principal, project_id, command,
                       preview_token, idempotency_key)
