"""Browser presence and orderly shutdown for the frozen Windows app."""

import asyncio
from contextlib import contextmanager, suppress
from hmac import digest
import logging
from threading import Event
from time import monotonic

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse, Response, StreamingResponse
from starlette.concurrency import run_in_threadpool

from danmaku.api.workbench import ReadSession
from danmaku.diagnostics import event
from danmaku.domain.workbench import WorkbenchError


def instance_proof(secret: str, challenge: bytes) -> bytes:
    return digest(bytes.fromhex(secret), challenge, "sha256").hex().encode()


class PortableLifecycle:
    def __init__(self, instance_id: str, *, follow_browser: bool, windows_exit: Event, request_exit,
                 startup_grace: float = 60, disconnect_grace: float = 15, clock=monotonic):
        self.instance_id = instance_id
        self.follow_browser = follow_browser
        self.windows_exit = windows_exit
        self.request_exit = request_exit
        self.startup_grace = startup_grace
        self.disconnect_grace = disconnect_grace
        self.clock = clock
        self.deadline = clock() + startup_grace
        self.pages = 0
        self.stopping = False

    @contextmanager
    def page(self):
        self.pages += 1
        try:
            yield
        finally:
            self.pages -= 1
            if not self.pages:
                self.deadline = self.clock() + self.disconnect_grace

    def exit_due(self) -> bool:
        return self.windows_exit.is_set() or (
            self.follow_browser and self.pages == 0 and self.clock() >= self.deadline
        )

    async def run(self, worker, tasks, publications) -> None:
        self.deadline = self.clock() + self.startup_grace
        while not self.exit_due():
            await asyncio.sleep(0.25)
        self.stopping = True
        worker.stopping.set()
        publications.cancel()
        try:
            await run_in_threadpool(tasks.pause_send_queue_for_shutdown)
        except Exception as exc:
            event("launcher", "pause_on_exit_failed", logging.ERROR, error=exc)
        try:
            with suppress(TimeoutError):
                await asyncio.wait_for(worker.sends_drained.wait(), timeout=12)
        finally:
            self.request_exit()

    def install(self, app: FastAPI) -> None:
        @app.get("/api/v1/portable/instance", include_in_schema=False)
        async def instance(request: Request):
            challenge = request.headers.get("x-danmaku-challenge", "").encode()
            worker = getattr(app.state, "worker", None)
            if len(challenge) != 64:
                return Response(status_code=404)
            if self.stopping or worker is None or worker.done() or worker.cancelling():
                return Response(status_code=503)
            return PlainTextResponse(instance_proof(self.instance_id, challenge),
                                     headers={"Cache-Control": "no-store"})

        @app.get("/api/v1/portable/page", include_in_schema=False)
        async def page(request: Request, session: ReadSession):
            if request.headers.get("sec-fetch-site") != "same-origin":
                return Response(status_code=403)
            if self.stopping:
                return Response(status_code=503)

            async def stream():
                with self.page():
                    previous = None
                    while not self.stopping:
                        try:
                            active = await run_in_threadpool(
                                app.state.tasks.has_active_delivery, session.principal.id,
                            )
                        except WorkbenchError as exc:
                            if exc.info.code != "database_busy":
                                raise
                            active = previous
                        if active is not None and active != previous:
                            yield "data: true\n\n" if active else "data: false\n\n"
                            previous = active
                        else:
                            yield ": heartbeat\n\n"
                        await asyncio.sleep(0.5)

            return StreamingResponse(stream(), media_type="text/event-stream",
                                     headers={"Cache-Control": "no-store"})
