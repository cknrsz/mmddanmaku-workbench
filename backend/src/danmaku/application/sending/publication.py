import asyncio
from collections.abc import Callable
from dataclasses import replace
from time import time
from typing import Protocol

from starlette.concurrency import run_in_threadpool

from danmaku.application.bilibili_login import BilibiliLogin
from danmaku.application.ports import Repository, UnitOfWork
from danmaku.application.projects import Projects, require_project
from danmaku.application.review.service import review_run
from danmaku.application.sending.publication_plan import (
    PublicationRecovery, may_reattach_publication, require_send_reconfirmation,
)
from danmaku.application.sending.service import Sending, resend_preflight_error
from danmaku.application.tasks.state import advance, require_task
from danmaku.domain.bilibili_login import BilibiliLoginSecret
from danmaku.domain.inputs import ProjectParts, ReviewReady, VideoPart
from danmaku.domain.publication import (
    ArchivePublication, OverduePublication, OverduePublicationDetails, PreloadPart, PreloadProject, Publication,
    PublicationDecision, PublicationRefresh, SendReconfirmation,
)
from danmaku.domain.workbench import (
    Principal, Project, ProjectCreate, SendReplacement, Task, TaskControl, TaskRecord, WorkbenchError,
)

CHECK_INTERVAL = 5
SCHEDULE_CHECK_LEAD = 10
SEND_DELAY = 5


class CreatorSource(Protocol):
    async def scheduled_parts(
        self, credential: BilibiliLoginSecret, bvid: str | None = None,
    ) -> list[tuple[int, VideoPart]]: ...
    async def publication_time(self, credential: BilibiliLoginSecret, bvid: str) -> ArchivePublication | None: ...
    async def published(self, target: VideoPart) -> bool: ...
    async def owner_id(self, target: VideoPart) -> str | None: ...


class Preload:
    """Stage confirmed deliveries until their scheduled release or withdrawal."""

    def __init__(self, database: UnitOfWork, projects: Projects, sending: Sending, login: BilibiliLogin,
                 source: CreatorSource, clock: Callable[[], float] = time, diagnostic=None):
        self.database = database
        self.projects = projects
        self.sending = sending
        self.login = login
        self.source = source
        self.clock = clock
        self.diagnostic = diagnostic or (lambda **fields: None)

    def _existing(self, actor: Principal, bvids: set[str]) -> set[tuple[str, int]]:
        with self.database() as repository:
            return repository.existing_target_parts(actor.id, bvids)

    async def _login(self, actor: Principal, *, force: bool = False) -> tuple[str, BilibiliLoginSecret]:
        status = await self.login.status(actor.id, "primary", force=force)
        account, credential = await run_in_threadpool(self.login.settings.saved_login, actor.id)
        if account is None or credential is None or status.status in {"renewal_required", "unconfigured"}:
            raise WorkbenchError(409, "bilibili_credential_rejected", "请先登录 B 站主账号")
        if status.status != "valid" or status.profile is None or status.profile.account_id != account.account_id:
            raise WorkbenchError(503, "bilibili_publication_unavailable", "暂时无法核实 B 站主账号登录状态", True)
        return account.account_id, credential

    async def candidates(self, actor: Principal) -> list[PreloadPart]:
        _, credential = await self._login(actor)
        parts = await self.source.scheduled_parts(credential)
        existing = await run_in_threadpool(self._existing, actor, {part.bvid for _, part in parts})
        return [PreloadPart(part=part, publish_at=publish_at, already_created=(part.bvid, part.page) in existing)
                for publish_at, part in sorted(parts, key=lambda row: (row[0], row[1].bvid, row[1].page))]

    async def create(self, actor: Principal, command: PreloadProject) -> Project:
        existing = await run_in_threadpool(self._existing, actor, {command.bvid})
        if (command.bvid, command.page) in existing:
            raise WorkbenchError(409, "preload_project_exists", "项目已创建")
        account_id, credential = await self._login(actor)
        parts = await self.source.scheduled_parts(credential, command.bvid)
        selected = next((entry for entry in parts if entry[1].page == command.page), None)
        if selected is None:
            raise WorkbenchError(409, "preload_archive_changed", "稿件或分 P 已变更，请重新选择")
        publish_at, target = selected
        target = target.model_copy(update={"owner_id": account_id})
        return await run_in_threadpool(
            self.projects.create, actor, ProjectCreate(target_bvid=target.bvid, target_page=target.page),
            ProjectParts(mode="bilibili", target=target), target_part_count=len(parts),
            preload=(account_id, publish_at),
        )

    def _recovery_candidate(
        self, actor: Principal, project_id: str | None, key: str | None,
        resend: tuple[str, str, TaskControl] | None,
    ) -> tuple[str, str, str, VideoPart] | None:
        with self.database() as repository:
            if resend is not None:
                task_id, delivery_id, command = resend
                task = require_task(repository, actor, task_id).task
                if (task.kind != "send" or task.version != command.expected_version or task.progress.unknown
                        or not may_reattach_publication(repository, task)):
                    return None
                delivery = repository.delivery(task_id, delivery_id)
                if (delivery is None or delivery.status not in {"withdrawn", "skipped", "failed"}
                        or resend_preflight_error(delivery) is not None):
                    return None
                project_id = task.project_id
            else:
                assert project_id is not None and key is not None
                require_project(repository, actor, project_id)
                if repository.by_key(actor.id, project_id, key) is not None:
                    return None
            if repository.publication(project_id) is not None or repository.has_project_send_in_queue(project_id):
                return None
            batch_id = repository.unpublished_batch(project_id)
            if batch_id is None:
                return None
            batch = repository.send_batch(batch_id)
            if batch.account_id is None:
                raise WorkbenchError(409, "bilibili_account_changed", "无法核实原预装批次使用的主账号")
            return project_id, batch_id, batch.account_id, batch.target

    async def recover_send_plan(
        self, actor: Principal, project_id: str | None = None, key: str | None = None,
        *, resend: tuple[str, str, TaskControl] | None = None,
    ) -> PublicationRecovery | None:
        candidate = await run_in_threadpool(self._recovery_candidate, actor, project_id, key, resend)
        if candidate is None:
            return None
        project_id, batch_id, original_account, target = candidate
        if await self.source.published(target):
            return PublicationRecovery(batch_id, None)
        account_id, credential = await self._login(actor)
        if account_id != original_account:
            raise WorkbenchError(409, "bilibili_account_changed", "请切回创建预装项目时使用的主账号")
        for publish_at, part in await self.source.scheduled_parts(credential, target.bvid):
            if (part.bvid, part.page, part.cid) == (target.bvid, target.page, target.cid):
                return PublicationRecovery(batch_id, Publication(project_id, original_account, publish_at))
        raise WorkbenchError(503, "bilibili_publication_unavailable", "暂时无法核实稿件公开时间，请稍后重试", True)

    def recover(self, owner_id: str) -> None:
        with self.database(write=True) as repository:
            for plan in repository.unobserved_publications(owner_id, self.clock()):
                repository.save_publication(replace(plan, overdue=True, due_observed=True, checking=False))

    def overdue(self, actor: Principal) -> str | None:
        with self.database() as repository:
            missed = repository.pending_publications(actor.id, overdue_only=True, first_only=True)
            return missed[0].task_id if missed else None

    def overdue_details(self, actor: Principal) -> OverduePublicationDetails | None:
        with self.database() as repository:
            missed = repository.pending_publications(actor.id, overdue_only=True, first_only=True)
            if not missed:
                return None
            plan = missed[0]
            task = require_task(repository, actor, plan.task_id).task
            return OverduePublicationDetails(
                task=SendReplacement(task_id=task.id, expected_version=task.version),
                project_id=task.project_id, account_id=repository.send_batch(task.id).account_id,
            )

    def reconfirm(self, actor: Principal, replacement: SendReplacement) -> SendReconfirmation:
        with self.database(write=True) as repository:
            task = require_send_reconfirmation(repository, actor, replacement).task
            batch = repository.send_batch(task.id)
            ready = ReviewReady(run_id=batch.run_id, revision=repository.review_revision(task.project_id))
            workflow = self.projects.confirm_review(repository, actor, task.project_id, ready)
            return SendReconfirmation(task=replacement, project_id=task.project_id, workflow=workflow)

    async def decide(self, actor: Principal, command: OverduePublication) -> None:
        account_id = None
        if command.send:
            account_id, _ = await self._login(actor, force=True)
        await run_in_threadpool(self._decide, actor, command, account_id)

    def _decide(self, actor: Principal, command: OverduePublication, account_id: str | None) -> None:
        with self.database(write=True) as repository:
            missed = repository.pending_publications(actor.id, overdue_only=True, first_only=True)
            if not missed:
                return
            if missed[0].task_id != command.task_id:
                raise WorkbenchError(409, "publication_queue_changed", "预装弹幕队列已更新")
            if command.send:
                account = repository.bilibili_account(actor.id)
                if (account is None or account.account_id != account_id
                        or repository.send_batch(command.task_id).account_id != account_id):
                    raise WorkbenchError(409, "bilibili_account_changed", "请重新确认此预装投递的发送账号")
                for plan in repository.pending_publications(actor.id, overdue_only=True):
                    if repository.send_batch(plan.task_id).account_id == account_id:
                        repository.save_publication(replace(plan, overdue=False))
            else:
                for plan in repository.pending_publications(actor.id):
                    if plan.release_state is None:
                        self.sending.withdraw(repository, require_task(repository, actor, plan.task_id),
                                              return_to_manual=True)

    @staticmethod
    def _changed() -> WorkbenchError:
        return WorkbenchError(409, "publication_queue_changed", "预装弹幕计划已更新，请刷新后重试", True)

    def _refreshable(
        self, repository: Repository, actor: Principal, task_id: str, version: int,
    ) -> tuple[TaskRecord, Publication]:
        record = require_task(repository, actor, task_id)
        task = record.task
        plan = repository.publication(task.project_id)
        if (task.kind != "send" or task.version != version or task.state != "queued"
                or task.checkpoint.publication != "pending" or plan is None or plan.task_id != task.id
                or plan.overdue or plan.release_state == "ready"
                or self.login.settings.primary_logout_in_progress(actor.id)):
            raise self._changed()
        return record, plan

    @staticmethod
    def _require_original_account(repository: Repository, actor: Principal, plan: Publication,
                                  account_id: str | None = None) -> None:
        account = repository.bilibili_account(actor.id)
        if (account is None or account.account_id != plan.account_id
                or repository.send_batch(plan.task_id).account_id != plan.account_id
                or account_id is not None and account_id != plan.account_id):
            raise WorkbenchError(409, "bilibili_account_changed", "只有原稿件账号可以刷新预计公开时间")

    def _refresh_candidate(self, actor: Principal, task_id: str, version: int) -> tuple[Publication, VideoPart]:
        with self.database() as repository:
            _, plan = self._refreshable(repository, actor, task_id, version)
            self._require_original_account(repository, actor, plan)
            return plan, repository.send_batch(task_id).target

    async def _lookup_publication(
        self, plan: Publication, credential: BilibiliLoginSecret, target: VideoPart,
    ) -> ArchivePublication | None:
        publication = await self.source.publication_time(credential, target.bvid)
        if publication is not None and publication.published:
            return publication
        expected = plan.publish_at if publication is None else publication.publish_at
        if self.clock() >= expected and await self.source.published(target):
            return ArchivePublication(int(self.clock()), published=True)
        return publication

    def _save_schedule(self, repository: Repository, plan: Publication, publish_at: int, *, checked: bool) -> None:
        now = self.clock()
        repository.save_publication(replace(
            plan, publish_at=publish_at, check_after=0, checking=False, checks=0, time_checked=checked,
            due_observed=publish_at <= now,
        ))

    def _mark_published(
        self, repository: Repository, record: TaskRecord, plan: Publication, publish_at: int, *, automatic: bool,
    ) -> Publication:
        published = replace(
            plan, publish_at=publish_at, check_after=0, checking=False, checks=0, due_observed=True,
            time_checked=True, release_state="ready" if automatic else "awaiting_decision",
        )
        repository.save_publication(published)
        advance(repository, record, checkpoint=record.task.checkpoint.model_copy(update={
            "publication_confirmed_public": True,
        }))
        return published

    async def refresh(self, actor: Principal, task_id: str, command: TaskControl) -> PublicationRefresh:
        version = command.expected_version
        plan, target = await run_in_threadpool(self._refresh_candidate, actor, task_id, version)
        publication = None
        account_id = None
        if plan.release_state is None:
            account_id, credential = await self._login(actor, force=True)
            if account_id != plan.account_id:
                raise self._changed()
            publication = await self._lookup_publication(plan, credential, target)
        return await run_in_threadpool(self._apply_refresh, actor, task_id, version, plan, account_id, publication)

    def _apply_refresh(
        self, actor: Principal, task_id: str, version: int, plan: Publication, account_id: str | None,
        publication: ArchivePublication | None,
    ) -> PublicationRefresh:
        with self.database(write=True) as repository:
            record, current = self._refreshable(repository, actor, task_id, version)
            if current != plan:
                raise self._changed()
            self._require_original_account(repository, actor, current, account_id)
            if plan.release_state == "awaiting_decision":
                return PublicationRefresh(task=record.task, publish_at=plan.publish_at, outcome="published")
            if publication is None:
                raise WorkbenchError(503, "bilibili_publication_unavailable", "暂时无法核实稿件公开时间，请稍后重试", True)
            if publication.published:
                self._mark_published(repository, record, plan, publication.publish_at, automatic=False)
                outcome = "published"
            elif publication.publish_at != plan.publish_at:
                self._save_schedule(repository, plan, publication.publish_at, checked=False)
                advance(repository, record)
                outcome = "rescheduled"
            else:
                outcome = "unchanged"
            return PublicationRefresh(task=record.task, publish_at=publication.publish_at, outcome=outcome)

    async def decide_refresh(self, actor: Principal, task_id: str, command: PublicationDecision) -> Task:
        account_id = None
        if command.send:
            account_id, _ = await self._login(actor, force=True)
        return await run_in_threadpool(self._decide_refresh, actor, task_id, command, account_id)

    def _decide_refresh(
        self, actor: Principal, task_id: str, command: PublicationDecision, account_id: str | None,
    ) -> Task:
        with self.database(write=True) as repository:
            record, plan = self._refreshable(repository, actor, task_id, command.expected_version)
            if plan.release_state != "awaiting_decision":
                raise self._changed()
            if not command.send:
                repository.delete_publication(record.task.project_id)
                checkpoint = record.task.checkpoint.model_copy(update={"publication": None})
                task = advance(repository, record, state="paused", checkpoint=checkpoint, error=None,
                               next_attempt_at=None)
                repository.enqueue_send(task.id)
                return task
            self._require_original_account(repository, actor, plan, account_id)
            ready = replace(plan, release_state="ready")
            repository.save_publication(ready)
            if self._activate(repository, actor, record, ready):
                return record.task
            return advance(repository, record)

    def _candidate(self, repository: Repository, actor: Principal) -> Publication | None:
        plans = [plan for plan in repository.pending_publications(actor.id)
                 if plan.release_state != "awaiting_decision"]
        if not plans:
            return None
        now = self.clock()
        dispatched = repository.has_dispatched_publication(actor.id)
        if not dispatched:
            for plan in plans:
                if (plan.release_state == "ready" and plan.check_after <= now
                        and require_task(repository, actor, plan.task_id).task.state == "queued"):
                    return plan
        plans = [plan for plan in plans if plan.release_state is None]
        if not plans or any(plan.overdue for plan in plans):
            return None
        head = plans[0]
        head_sender = repository.send_batch(head.task_id).account_id
        if ((head.time_checked or head_sender != head.account_id)
                and max(head.publish_at + SEND_DELAY, head.check_after) <= now
                and not dispatched
                and require_task(repository, actor, head.task_id).task.state == "queued"):
            return head
        for plan in plans:
            if (not plan.time_checked and max(plan.publish_at - SCHEDULE_CHECK_LEAD, plan.check_after) <= now
                    and repository.send_batch(plan.task_id).account_id == plan.account_id
                    and require_task(repository, actor, plan.task_id).task.state == "queued"):
                return plan
        return None

    def _next(self, actor: Principal) -> tuple[Publication, int, str, VideoPart] | None:
        with self.database() as repository:
            now = self.clock()
            if not repository.unobserved_publications(actor.id, now):
                return self._candidate_version(repository, actor)
        with self.database(write=True) as repository:
            for plan in repository.unobserved_publications(actor.id, now):
                repository.save_publication(replace(plan, due_observed=True))
            return self._candidate_version(repository, actor)

    def _candidate_version(
        self, repository: Repository, actor: Principal,
    ) -> tuple[Publication, int, str, VideoPart] | None:
        if self.login.settings.primary_logout_in_progress(actor.id):
            return None
        plan = self._candidate(repository, actor)
        if plan is None:
            return None
        batch = repository.send_batch(plan.task_id)
        return plan, require_task(repository, actor, plan.task_id).task.version, batch.account_id, batch.target

    def _activate(self, repository: Repository, actor: Principal, record: TaskRecord, plan: Publication) -> bool:
        if self._candidate(repository, actor) == plan and self.sending.activate_publication(repository, record):
            self.diagnostic(event="dispatch", task_id=plan.task_id)
            return True
        return False

    def _finish(
        self, actor: Principal, plan: Publication, version: int, account_id: str, publication: ArchivePublication | None,
    ) -> None:
        with self.database(write=True) as repository:
            if (self.login.settings.primary_logout_in_progress(actor.id)
                    or repository.publication(plan.project_id) != plan):
                return
            now = self.clock()
            record = require_task(repository, actor, plan.task_id)
            account = repository.bilibili_account(actor.id)
            if (record.task.version != version or record.task.state != "queued"
                    or account is None or account.account_id != account_id
                    or repository.send_batch(record.task.id).account_id != account_id):
                return
            if plan.time_checked or account_id != plan.account_id:
                if not self._activate(repository, actor, record, plan):
                    repository.save_publication(replace(plan, check_after=now + 1))
            elif publication is None:
                repository.save_publication(replace(plan, checking=True, check_after=now + CHECK_INTERVAL))
            elif publication.published:
                ready = self._mark_published(repository, record, plan, publication.publish_at, automatic=True)
                self._activate(repository, actor, record, ready)
            else:
                self._save_schedule(repository, plan, publication.publish_at,
                                    checked=publication.publish_at - SCHEDULE_CHECK_LEAD <= now)

    def _owner_lookup_candidate(self, actor: Principal, project_id: str, run_id: str) -> VideoPart | None:
        with self.database() as repository:
            require_project(repository, actor, project_id)
            run = review_run(repository, project_id, run_id)
            parts = repository.video_parts(project_id)
            if (parts is not None and parts.mode == "bilibili" and parts.target.owner_id is None
                    and repository.bilibili_account(actor.id) is not None
                    and repository.publication(project_id) is None
                    and any(item.checkbox_type for item, _ in repository.selected_items(run))):
                return parts.target
            return None

    def _save_owner(self, actor: Principal, project_id: str, target: VideoPart, owner_id: str) -> None:
        with self.database(write=True) as repository:
            if repository.project(actor.id, project_id) is None:
                return
            parts = repository.video_parts(project_id)
            if parts is not None and parts.mode == "bilibili" and parts.target == target:
                repository.save_video_parts(project_id, parts.model_copy(update={
                    "target": target.model_copy(update={"owner_id": owner_id}),
                }))

    async def resolve_uploader(self, actor: Principal, project_id: str, run_id: str) -> None:
        target = await run_in_threadpool(self._owner_lookup_candidate, actor, project_id, run_id)
        if target is None:
            return
        try:
            owner_id = await self.source.owner_id(target)
        except WorkbenchError:
            return
        if owner_id is not None:
            await run_in_threadpool(self._save_owner, actor, project_id, target, owner_id)

    async def check_next(self, actor: Principal) -> None:
        candidate = await run_in_threadpool(self._next, actor)
        if candidate is None:
            return
        plan, version, sender_id, target = candidate
        try:
            account_id, credential = await self._login(actor, force=True)
        except WorkbenchError as exc:
            self.diagnostic(event="login_error", task_id=plan.task_id, code=exc.info.code, exception=exc)
            await run_in_threadpool(
                self._retry_later, actor, plan, version, exc.info.code == "bilibili_credential_rejected",
            )
            return
        if account_id != sender_id:
            self.diagnostic(event="account_mismatch", task_id=plan.task_id)
            await run_in_threadpool(self._retry_later, actor, plan, version, True)
            return
        publication = None
        if not plan.time_checked and account_id == plan.account_id:
            try:
                publication = await self._lookup_publication(plan, credential, target)
            except WorkbenchError as exc:
                self.diagnostic(event="schedule_check_error", task_id=plan.task_id, code=exc.info.code, exception=exc)
            self.diagnostic(event="schedule_checked", task_id=plan.task_id, bvid=target.bvid,
                            previous_time=plan.publish_at, publication_time=publication.publish_at if publication else None)
        await run_in_threadpool(self._finish, actor, plan, version, account_id, publication)

    def _retry_later(self, actor: Principal, plan: Publication, version: int, invalid_account: bool) -> None:
        with self.database(write=True) as repository:
            if (repository.publication(plan.project_id) == plan
                    and require_task(repository, actor, plan.task_id).task.version == version):
                now = self.clock()
                if invalid_account and plan.release_state is None and now >= plan.publish_at + SEND_DELAY:
                    repository.save_publication(replace(plan, overdue=True, due_observed=True, checking=False))
                else:
                    repository.save_publication(replace(plan, check_after=now + CHECK_INTERVAL))

    async def run(self, owner_id: str, poll_interval: float) -> None:
        actor = Principal(id=owner_id)
        while True:
            try:
                await self.check_next(actor)
            except WorkbenchError as exc:
                if exc.info.code != "database_busy":
                    raise
            await asyncio.sleep(poll_interval)
