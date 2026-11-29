from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

router = APIRouter()


class Health(BaseModel):
    status: Literal["ok"] = "ok"
    api_version: Literal["v1"] = "v1"


@router.get("/health", response_model=Health, responses={503: {"description": "Worker unavailable"}})
async def health(request: Request) -> Health:
    worker = getattr(request.app.state, "worker", None)
    if worker is None or worker.done() or worker.cancelling():
        raise HTTPException(503, "后台任务处理不可用")
    return Health()
