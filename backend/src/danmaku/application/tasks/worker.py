import asyncio
from collections.abc import Awaitable, Callable
import logging
from typing import Literal

from danmaku.diagnostics import context, event
from danmaku.application.sending.connection import SendConnection
from danmaku.application.tasks.service import BatchError, BatchResult, BatchWork, Tasks
from danmaku.domain.sending import SendResult, SendWork
from danmaku.domain.workbench import ErrorInfo, TaskRecord, WorkbenchError

BatchExecutor = Callable[[TaskRecord], Awaitable[BatchResult]]
WorkExecutor = Callable[[BatchWork], Awaitable[BatchResult]]
PARALLEL_DOWNLOADS = 4
SETTLEMENT_DATABASE_ATTEMPTS = 3


class Worker:
    def __init__(self, tasks: Tasks, execute: WorkExecutor, poll_interval: float = 0.2,
                 connection: SendConnection | None = None):
        self.tasks = tasks
        self.execute = execute
        self.poll_interval = poll_interval
        self.connection = connection if connection is not None else SendConnection()
        self.stopping = asyncio.Event()
        self.sends_drained = asyncio.Event()

    async def _database(self, action, *args, attempts: int | None = None):
        while True:
            transaction = asyncio.create_task(asyncio.to_thread(action, *args))
            try:
                return await asyncio.shield(transaction)
            except asyncio.CancelledError:
                await asyncio.gather(transaction, return_exceptions=True)
                raise
            except WorkbenchError as exc:
                if exc.info.code != "database_busy":
                    raise
                if attempts is not None:
                    attempts -= 1
                    if attempts == 0:
                        raise
                event("worker", "database_retry", logging.WARNING, repeat=True, error=exc, code=exc.info.code)
                await asyncio.sleep(self.poll_interval)

    async def run(self) -> None:
        async with asyncio.TaskGroup() as group:
            for _ in range(PARALLEL_DOWNLOADS):
                group.create_task(self._run_source_queue("download"))
            group.create_task(self._run_source_queue("import"))
            group.create_task(self._run_analysis_queue())
            group.create_task(self._run_send_queue())

    async def _run_source_queue(self, kind: Literal["download", "import"]) -> None:
        while not self.stopping.is_set():
            record = await self._database(self.tasks.claim, kind)
            if record is None:
                await asyncio.sleep(self.poll_interval)
                continue
            await self._run_task(record)

    async def _run_analysis_queue(self) -> None:
        async with asyncio.TaskGroup() as group:
            while not self.stopping.is_set():
                record = await self._database(self.tasks.claim, "classify")
                if record is None:
                    await asyncio.sleep(self.poll_interval)
                    continue
                group.create_task(self._run_task(record))

    async def _run_task(self, record: TaskRecord) -> None:
        while not self.stopping.is_set():
            batch = await self._database(self.tasks.next_batch, record.task.id)
            if batch is None:
                return
            settled = await self._execute_batch(batch)
            if settled is None or settled.state != "running":
                return

    async def _run_send_queue(self) -> None:
        try:
            async with asyncio.TaskGroup() as group:
                active = {}
                while not self.stopping.is_set():
                    if not active and not await self._wait_send_connection():
                        break
                    if len(active) < 2 and self.connection.ready.is_set():
                        work = await self._database(self.tasks.next_send_work, tuple(active.values()))
                        if work is not None:
                            active[group.create_task(self._execute_batch(work))] = work
                            continue
                    if not active:
                        await asyncio.sleep(self.poll_interval)
                        continue
                    done, _ = await asyncio.wait(
                        active, timeout=self.poll_interval if len(active) == 1 else None,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for worker in done:
                        del active[worker]
        finally:
            self.sends_drained.set()

    async def _wait_send_connection(self) -> bool:
        if self.connection.ready.is_set():
            return True
        ready = asyncio.create_task(self.connection.ready.wait())
        stopped = asyncio.create_task(self.stopping.wait())
        try:
            await asyncio.wait((ready, stopped), return_when=asyncio.FIRST_COMPLETED)
            return not self.stopping.is_set()
        finally:
            for task in (ready, stopped):
                task.cancel()
            await asyncio.gather(ready, stopped, return_exceptions=True)

    async def _execute_batch(self, batch: BatchWork):
        if isinstance(batch, SendWork):
            fields = {"kind": "send", "task_id": batch.task_id, "batch": batch.attempt,
                      "delivery_id": batch.delivery_id, "cid": batch.target_cid}
        else:
            fields = {"kind": batch.task.kind, "task_id": batch.task.id, "project_id": batch.task.project_id,
                      "batch": batch.task.checkpoint.completed_batches}
        with context(**fields):
            return await self._execute_and_settle(batch)

    async def _execute_and_settle(self, batch: BatchWork):
        failure = None
        result = None
        try:
            if isinstance(batch, SendWork) and (self.stopping.is_set() or not self.connection.ready.is_set()):
                result = SendResult(outcome="deferred")
            elif self.stopping.is_set():
                return None
            elif not isinstance(batch, TaskRecord) or batch.task.kind != "import":
                result = await self.execute(batch)
        except BatchError as exc:
            failure = exc
            if exc.info.code != "analysis_stopped":
                event("worker", "batch_error", logging.WARNING, error=exc, repeat=True,
                      code=exc.info.code, retryable=exc.info.retryable)
        except Exception as exc:
            event("worker", "batch_exception", logging.ERROR, error=exc)
            failure = BatchError(ErrorInfo(code="batch_failed", message="任务批次执行失败"))
        if isinstance(result, SendResult) and result.outcome in {"unknown", "limited", "rejected", "blocked", "not_sent"}:
            detail = result.bilibili_error
            event("worker", "delivery_error", logging.WARNING, repeat=True, outcome=result.outcome,
                  code=result.error_code, status=detail.http_status if detail else None,
                  upstream_code=detail.code if detail else None)
        try:
            return await self._database(self.tasks.settle, batch, failure, result,
                                        attempts=SETTLEMENT_DATABASE_ATTEMPTS)
        except Exception as exc:
            event("worker", "settlement_failed", logging.ERROR, error=exc)
            return await self._database(self.tasks.recover_settlement, batch, result,
                                        attempts=SETTLEMENT_DATABASE_ATTEMPTS)

