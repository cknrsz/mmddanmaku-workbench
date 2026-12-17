import asyncio
from contextlib import asynccontextmanager, nullcontext, suppress
from functools import partial
import json
import logging
import os
from pathlib import Path
import stat
import sys

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

import pysubs2

from danmaku.adapters.bilibili import BilibiliSession, BilibiliSource
from danmaku.adapters.bilibili_connection import probe_bilibili
from danmaku.adapters.bilibili_login import BilibiliPassport
from danmaku.adapters.bilibili_publication import BilibiliPublication
from danmaku.adapters.bilibili_sender import BilibiliGateway, BilibiliSender
from danmaku.adapters.chatgpt_oauth import Authorization, OAuth
from danmaku.adapters.chatgpt_responses import ChatGPTResponses
from danmaku.adapters.chatgpt_storage import WindowsTokenProtection, session_lock
from danmaku.adapters.credentials import MemoryCredentialStore
from danmaku.adapters.google_ai import GoogleAI
from danmaku.adapters.https import HttpsClient
from danmaku.adapters.instance_lock import data_directory_lock
from danmaku.adapters.llm import ChatCompletions, SyntheticModel
from danmaku.adapters.import_parser import parse_import
from danmaku.application.imports import Imports
from danmaku.adapters.subtitle_parser import parse
from danmaku.adapters.synthetic import SyntheticSource, synthetic_download_batch, synthetic_part
from danmaku.adapters.windows_credentials import WindowsCredentialStore
from danmaku.application.bilibili_login import BilibiliLogin
from danmaku.application.classification.chatgpt import ChatGPTSessions
from danmaku.application.classification.model import ModelProvider
from danmaku.application.classification.presets import PresetService
from danmaku.application.classification.service import Analyze
from danmaku.application.classification.settings import Settings
from danmaku.application.download.ports import DownloadSource
from danmaku.application.download.service import Download
from danmaku.application.subtitles.service import Subtitles
from danmaku.api.analysis import router as analysis_router
from danmaku.api.bilibili_login import router as bilibili_login_router
from danmaku.api.chatgpt import router as chatgpt_router
from danmaku.api.diagnostics import BrowserRate, RequestDiagnostics, request_fields, router as diagnostics_router
from danmaku.api.presets import router as presets_router
from danmaku.api.publication import router as publication_router
from danmaku.api.review import router as review_router
from danmaku.api.sending import router as sending_router
from danmaku.api.settings import router as settings_router
from danmaku.application.review.service import ReviewService
from danmaku.application.sending.connection import ConnectionProbe, SendConnection
from danmaku.application.sending.publication import Preload
from danmaku.application.sending.service import Sender, execute_send
from danmaku.application.sending.settings import BilibiliSettings
from danmaku.application.settings import WorkbenchSettings
from danmaku.api.inputs import router as inputs_router
from danmaku.api.health import router as health_router
from danmaku.api.workbench import router as workbench_router
from danmaku.application.projects import Projects
from danmaku.application.ports import CredentialStore
from danmaku.application.sessions import LOCAL_OWNER_ID, LocalSessions
from danmaku.application.tasks.service import BatchWork, Tasks
from danmaku.application.tasks.worker import BatchExecutor, Worker
from danmaku.domain.sending import SendWork
from danmaku.domain.workbench import WorkbenchError
from danmaku.diagnostics import context, event, identifier, observe_task, open_log, reported
from danmaku.persistence.database import Database
from danmaku.desktop_window import DesktopWindowToken, WINDOW_COOKIE_NAME
from danmaku.portable_lifecycle import PortableLifecycle


class OptionalStaticFiles(StaticFiles):
    async def check_config(self) -> None:
        assert self.directory is not None
        try:
            directory = await run_in_threadpool(os.stat, self.directory)
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(directory.st_mode):
            raise RuntimeError(f"StaticFiles path '{self.directory}' is not a directory.")


def create_app(
    *,
    data_dir: Path | None = None,
    sessions: LocalSessions | None = None,
    execute_batch: BatchExecutor | None = None,
    live_source: DownloadSource | None = None,
    model_providers: dict[str, ModelProvider] | None = None,
    credential_store: CredentialStore | None = None,
    live_sender: Sender | None = None,
    bilibili_transport: httpx.AsyncBaseTransport | None = None,
    bilibili_download_transport: httpx.AsyncBaseTransport | None = None,
    chatgpt_transport: httpx.AsyncBaseTransport | None = None,
    google_ai_transport: httpx.AsyncBaseTransport | None = None,
    static_dir: Path | None = None,
    poll_interval: float = 0.2,
    connection_probe: ConnectionProbe | None = None,
    local_ports: tuple[int, ...] = (8000, 5173),
    diagnostic_log=None,
    portable: PortableLifecycle | None = None,
    lifecycle: PortableLifecycle | None = None,
    desktop_window_token: DesktopWindowToken | None = None,
    yukkuri_dir: Path | None = None,
) -> FastAPI:
    root = data_dir if data_dir is not None else Path(os.environ.get("DANMAKU_DATA_DIR", "data"))
    root = root.resolve()
    shutdown_lifecycle = lifecycle if lifecycle is not None else portable
    sessions = sessions if sessions is not None else LocalSessions()
    sink = diagnostic_log if diagnostic_log is not None else open_log(root)

    @asynccontextmanager
    async def services(app: FastAPI):
        def publication_diagnostic(**fields):
            name = fields.pop("event")
            error = fields.pop("exception", None)
            event("publication", name, logging.WARNING if name.endswith("_error") else logging.INFO,
                  error=error, repeat=name != "dispatch", **fields)
        database = Database(root / "workbench.sqlite3")
        try:
            retirement = await run_in_threadpool(database.initialize)
            if retirement is not None:
                event("database", "simulated_deliveries_retired", logging.INFO, detail=json.dumps(retirement))
            app.state.projects = Projects(database)
            app.state.imports = Imports(database, parse_import)
            ass_parser_version = f"1/pysubs2-{pysubs2.__version__}"
            app.state.subtitles = Subtitles(database, parse, {
                "ass": ass_parser_version, "txt": ass_parser_version, "srt": f"2/pysubs2-{pysubs2.__version__}",
            })
            credentials = credential_store
            if credentials is None:
                credentials = WindowsCredentialStore() if sys.platform == "win32" else MemoryCredentialStore()
            app.state.review = ReviewService(database)
            bilibili_credentials = credential_store
            if bilibili_credentials is None:
                bilibili_credentials = (
                    WindowsCredentialStore("Bilibili") if sys.platform == "win32" else MemoryCredentialStore()
                )
            async with (
                HttpsClient("openai_compatible") as client,
                HttpsClient("chatgpt", transport=chatgpt_transport) as chatgpt_client,
                HttpsClient("google_ai_studio", transport=google_ai_transport) as google_client,
                HttpsClient("bilibili_probe") as probe_client,
                HttpsClient("bilibili_platform", transport=bilibili_transport, timeout=8) as platform_client,
                BilibiliSession(bilibili_download_transport) as download_session,
            ):
                chatgpt = ChatGPTSessions(
                    database, OAuth(chatgpt_client), WindowsTokenProtection(),
                    partial(session_lock, root / "chatgpt-session.lock"), Authorization,
                )
                app.state.chatgpt = chatgpt
                google_ai = GoogleAI(google_client)
                app.state.llm_settings = Settings(database, credentials, chatgpt, google_ai)
                probe = connection_probe
                if probe is None and live_sender is None and bilibili_transport is None:
                    probe = partial(probe_bilibili, probe_client)
                app.state.send_connection = connection = SendConnection(probe)
                gateway = BilibiliGateway(platform_client, connection,
                                          stopping=(lambda: shutdown_lifecycle.stopping)
                                          if shutdown_lifecycle else None)
                bilibili_settings = BilibiliSettings(database, bilibili_credentials, gateway.profile)
                tasks = Tasks(database, mock_part=synthetic_part,
                              has_saved_credential=bilibili_settings.has_saved_credential,
                              primary_logout_in_progress=bilibili_settings.primary_logout_in_progress)
                await run_in_threadpool(tasks.recover)
                app.state.tasks = tasks
                app.state.bilibili_settings = bilibili_settings
                app.state.bilibili_login = login = BilibiliLogin(
                    bilibili_settings, BilibiliPassport(platform_client), gateway.profile,
                )
                app.state.preload = preload = Preload(
                    database, app.state.projects, tasks.sending, login,
                    BilibiliPublication(platform_client, publication_diagnostic), diagnostic=publication_diagnostic,
                )
                await run_in_threadpool(preload.recover, LOCAL_OWNER_ID)
                app.state.settings = WorkbenchSettings(database, bilibili_settings, app.state.llm_settings)

                def live_fetch_source(owner_id: str) -> DownloadSource:
                    return BilibiliSource(bilibili_settings.download_credential(owner_id), session=download_session)

                download = Download(
                    database, SyntheticSource(),
                    live_source if live_source is not None else BilibiliSource(session=download_session),
                    synthetic_download_batch, synthetic_part,
                    live_fetch_source=live_fetch_source if live_source is None else None,
                )
                app.state.download = download
                platform_sender = live_sender if live_sender is not None else BilibiliSender(
                    bilibili_settings, gateway,
                )
                providers = {
                    "mock": SyntheticModel(), "openai_compatible": ChatCompletions(client),
                    "chatgpt_subscription": ChatGPTResponses(chatgpt_client),
                    "google_ai_studio": google_ai,
                }
                providers.update(model_providers or {})
                analysis = Analyze(database, app.state.llm_settings, providers, tasks)
                app.state.analysis = analysis
                app.state.presets = PresetService(database)

                async def execute(record: BatchWork):
                    if isinstance(record, SendWork):
                        return await execute_send(platform_sender, record)
                    if record.task.kind == "classify":
                        return await analysis.execute(record)
                    if execute_batch is not None and record.inputs.mode == "mock":
                        return await execute_batch(record)
                    return await download.execute(record)

                worker = Worker(tasks, execute, poll_interval, connection)
                app.state.worker = worker_task = observe_task(
                    asyncio.create_task(worker.run()), "worker",
                )
                monitor = observe_task(asyncio.create_task(connection.monitor()), "connection_monitor")
                renewal = observe_task(asyncio.create_task(login.maintain(LOCAL_OWNER_ID)), "bilibili_renewal")
                publications = observe_task(
                    asyncio.create_task(preload.run(LOCAL_OWNER_ID, max(poll_interval, 0.5))), "publication_queue",
                )
                background = [monitor, renewal, worker_task, publications]
                if shutdown_lifecycle:
                    background.append(observe_task(
                        asyncio.create_task(shutdown_lifecycle.run(worker, tasks, publications)),
                        "workbench_lifecycle",
                    ))
                try:
                    chatgpt.refresh(LOCAL_OWNER_ID)
                    yield
                finally:
                    sessions.stop()
                    for task in background:
                        task.cancel()
                    try:
                        await asyncio.gather(*background, return_exceptions=True)
                        if shutdown_lifecycle:
                            await run_in_threadpool(tasks.recover)
                    finally:
                        await chatgpt.close()
        finally:
            await run_in_threadpool(database.close)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        loop = asyncio.get_running_loop()
        previous_handler = loop.get_exception_handler()

        def async_error(_loop, details):
            error = details.get("exception")
            if error is None or not getattr(error, "_danmaku_reported", False):
                event("background", "unhandled_async_error", logging.ERROR, sink=sink, error=error)

        async def flush_repeats():
            while True:
                await asyncio.sleep(15)
                sink.flush_repeats()

        with context(sink):
            loop.set_exception_handler(async_error)
            flush = asyncio.create_task(flush_repeats())
            try:
                event("server", "starting")
                # The portable launcher holds this same lock from before binding the listener.
                with nullcontext() if shutdown_lifecycle else data_directory_lock(root):
                    async with services(app):
                        event("server", "ready")
                        yield
                event("server", "stopped")
            except Exception as exc:
                if not getattr(exc, "_danmaku_reported", False):
                    event("server", "lifespan_error", logging.ERROR, error=exc)
                    reported(exc)
                raise
            finally:
                loop.set_exception_handler(previous_handler)
                flush.cancel()
                with suppress(asyncio.CancelledError):
                    await flush
                if diagnostic_log is None:
                    sink.close()

    app = FastAPI(title="弹幕迁移工作台", version="0.1.0", lifespan=lifespan)
    app.state.sessions = sessions
    app.state.browser_diagnostics = BrowserRate()
    app.state.allowed_origins = frozenset(
        f"http://{host}{'' if port == 80 else f':{port}'}"
        for host in ("127.0.0.1", "localhost") for port in local_ports
    )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])
    app.add_middleware(RequestDiagnostics, sink=sink)
    app.include_router(health_router, prefix="/api/v1")
    app.include_router(workbench_router, prefix="/api/v1")
    app.include_router(inputs_router, prefix="/api/v1")
    app.include_router(analysis_router, prefix="/api/v1")
    app.include_router(presets_router, prefix="/api/v1")
    app.include_router(chatgpt_router, prefix="/api/v1")
    app.include_router(review_router, prefix="/api/v1")
    app.include_router(sending_router, prefix="/api/v1")
    app.include_router(settings_router, prefix="/api/v1")
    app.include_router(bilibili_login_router, prefix="/api/v1")
    app.include_router(publication_router, prefix="/api/v1")
    app.include_router(diagnostics_router, prefix="/api/v1")
    if portable:
        portable.install(app)

        @app.middleware("http")
        async def reject_writes_while_stopping(request: Request, call_next):
            if portable.stopping and request.method not in {"GET", "HEAD", "OPTIONS"}:
                return JSONResponse({"error": {"code": "portable_stopping", "message": "工作台正在关闭"}},
                                    status_code=503)
            return await call_next(request)

    if static_dir is not None:
        yukkuri = yukkuri_dir if yukkuri_dir is not None else static_dir.parent / "public" / "yukkuri"
        app.mount("/yukkuri", OptionalStaticFiles(
            directory=yukkuri,
            check_dir=False,
        ), name="yukkuri")
        @app.get("/", include_in_schema=False)
        @app.get("/index.html", include_in_schema=False)
        def workbench_index() -> FileResponse:
            return FileResponse(static_dir / "index.html", headers={"Cache-Control": "no-cache"})

        app.mount("/", StaticFiles(directory=static_dir, html=True), name="workbench")

    if desktop_window_token is not None:
        @app.middleware("http")
        async def require_desktop_window_token(request: Request, call_next):
            if not desktop_window_token.matches(request.cookies.get(WINDOW_COOKIE_NAME)):
                return PlainTextResponse(
                    "请从桌面程序打开工作台。", status_code=403,
                    headers={"Cache-Control": "no-store"},
                )
            return await call_next(request)

    @app.exception_handler(WorkbenchError)
    async def use_case_error(request: Request, exc: WorkbenchError) -> JSONResponse:
        request.state.diagnostic_http_logged = True
        event("http", "use_case_error", logging.WARNING if exc.status >= 500 else logging.INFO,
              error=exc, repeat=True, code=exc.info.code, status=exc.status, retryable=exc.info.retryable,
              **request_fields(request.scope))
        return JSONResponse({"error": exc.info.model_dump()}, status_code=exc.status,
                            headers={"Cache-Control": "no-store"})

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
        request.state.diagnostic_http_logged = True
        route = request.scope.get("route")
        dependant = getattr(route, "dependant", None)
        parameters = {
            parameter.alias
            for location in ("path_params", "query_params", "header_params", "cookie_params", "body_params")
            for parameter in getattr(dependant, location, ())
        }
        body_fields = getattr(getattr(getattr(route, "body_field", None), "type_", None), "model_fields", {})
        allowed = parameters | body_fields.keys() | {"body", "path", "query", "header", "cookie"}
        issues = [
            {"type": identifier(issue.get("type")), "field": [part for part in issue.get("loc", ()) if part in allowed]}
            for issue in exc.errors()[:32]
        ]
        event("http", "validation_error", repeat=True, status=422, error=exc,
              validation=issues, **request_fields(request.scope))
        return JSONResponse({"error": WorkbenchError(422, "invalid_fields", "请求字段格式无效").info.model_dump()},
                            status_code=422, headers={"Cache-Control": "no-store"})

    @app.exception_handler(Exception)
    async def internal_error(request: Request, _exc: Exception) -> PlainTextResponse:
        correlation = getattr(request.state, "diagnostic_request_id", None)
        return PlainTextResponse("Internal Server Error", status_code=500,
                                 headers={"X-Request-ID": correlation} if correlation else None)

    return app

