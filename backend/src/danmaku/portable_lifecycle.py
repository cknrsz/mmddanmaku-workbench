"""Orderly shutdown for the single native desktop window."""

import asyncio
from contextlib import suppress
import logging
from threading import Event

from fastapi import FastAPI
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool

from danmaku.diagnostics import event


class PortableLifecycle:
    """Pause outgoing work, drain accepted sends, then stop Uvicorn."""

    def __init__(self, *, windows_exit: Event, request_exit, allow_internal_shutdown: bool = False):
        self.windows_exit = windows_exit
        self.request_exit = request_exit
        self.allow_internal_shutdown = allow_internal_shutdown
        self.stopping = False
        self._window_exit = Event()

    def request_stop(self) -> None:
        """Stop immediately for a native window close; no browser grace applies."""

        self._window_exit.set()

    def exit_due(self) -> bool:
        return self._window_exit.is_set() or self.windows_exit.is_set()

    async def run(self, worker, tasks, publications) -> None:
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
        if not self.allow_internal_shutdown:
            return

        @app.post("/api/v1/portable/shutdown", status_code=204, include_in_schema=False)
        async def internal_shutdown() -> Response:
            self.request_stop()
            return Response(status_code=204, headers={"Cache-Control": "no-store"})
