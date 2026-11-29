import asyncio
from collections.abc import Awaitable, Callable
import hmac
import json
from secrets import token_bytes

from pydantic import SecretStr, ValidationError
from starlette.concurrency import run_in_threadpool

from danmaku.application.credential_changes import CredentialChanges, credential_changes
from danmaku.application.ports import CredentialStore, Repository, UnitOfWork
from danmaku.application.sending.service import Sending
from danmaku.application.tasks.state import advance, require_task
from danmaku.domain.bilibili_login import (
    BilibiliLoginSecret, BilibiliLogout, BilibiliLogoutImpact, BilibiliProfile, SecondaryLogoutImpact,
)
from danmaku.domain.sending import (
    BilibiliAccount, BilibiliAccountRole, BilibiliCredential, BilibiliCredentialStatus,
    BilibiliSettingsInput, BilibiliSettingsView,
)
from danmaku.domain.workbench import Principal, SendCheckpoint, TaskRecord, WorkbenchError

ProfileLookup = Callable[[BilibiliCredential], Awaitable[BilibiliProfile]]


class BilibiliSettings:
    """Verify logins before storing them and enforce account confirmation for live sends."""

    def __init__(self, database: UnitOfWork, credentials: CredentialStore, profile: ProfileLookup):
        self.database = database
        self.credentials = credentials
        self.profile = profile
        self.login_lock = asyncio.Lock()
        self._logout_key = token_bytes(32)
        self._primary_logouts: set[str] = set()

    def _read(self, account: BilibiliAccount) -> BilibiliLoginSecret | None:
        secret = self.credentials.get(account.secret_ref)
        if secret is None:
            return None
        try:
            return BilibiliLoginSecret.model_validate_json(secret.get_secret_value())
        except ValidationError:
            raise WorkbenchError(503, "credential_store_unavailable", "B 站登录凭据无法读取") from None

    def get(self, actor: Principal) -> BilibiliSettingsView:
        with self.database() as repository:
            return self.view(repository, actor.id)

    def view(self, repository: Repository, owner_id: str) -> BilibiliSettingsView:
        account = repository.bilibili_account(owner_id)
        if account is None:
            return BilibiliSettingsView()
        return BilibiliSettingsView(account_id=account.account_id, version=account.version,
                                     configured=self._read(account) is not None)

    def saved_login(self, owner_id: str, role: BilibiliAccountRole = "primary"
                    ) -> tuple[BilibiliAccount | None, BilibiliLoginSecret | None]:
        with self.database() as repository:
            account = repository.bilibili_account(owner_id, role)
            return account, self._read(account) if account is not None else None

    def has_saved_credential(self, account: BilibiliAccount) -> bool:
        return self._read(account) is not None

    def download_credential(self, owner_id: str) -> BilibiliCredential | None:
        account, credential = self.saved_login(owner_id)
        if account is not None and credential is None:
            raise WorkbenchError(409, "bilibili_credential_missing", "请重新保存 B 站登录凭据后再下载")
        return credential

    async def check_credential(self, actor: Principal) -> BilibiliCredentialStatus:
        account, credential = await run_in_threadpool(self.saved_login, actor.id)
        if account is None:
            return BilibiliCredentialStatus(status="unconfigured")
        if credential is None:
            return BilibiliCredentialStatus(status="renewal_required")
        try:
            account_id = (await self.profile(credential)).account_id
        except WorkbenchError as exc:
            if exc.info.code != "bilibili_credential_rejected":
                raise
            return BilibiliCredentialStatus(status="renewal_required")
        return BilibiliCredentialStatus(status="valid" if account_id == account.account_id else "renewal_required")

    @staticmethod
    def _confirmed_account(
        repository: Repository, owner_id: str, account_id: str, role: BilibiliAccountRole,
    ) -> BilibiliAccount:
        account = repository.bilibili_account(owner_id, role)
        if account is None:
            raise WorkbenchError(409, "bilibili_credential_missing", "请先保存 B 站登录凭据")
        if account.account_id != account_id:
            raise WorkbenchError(409, "bilibili_account_changed", "请切回批次确认的 B 站账号")
        return account

    def secret(self, owner_id: str, account_id: str, role: BilibiliAccountRole = "primary") -> BilibiliCredential:
        with self.database() as repository:
            account = self._confirmed_account(repository, owner_id, account_id, role)
            credential = self._read(account)
        if credential is None:
            with self.database() as repository:
                current = self._confirmed_account(repository, owner_id, account_id, role)
                if current.secret_ref != account.secret_ref:
                    credential = self._read(current)
        if credential is None:
            raise WorkbenchError(409, "bilibili_credential_missing", "请重新保存该账号的登录凭据")
        return credential

    async def put(self, actor: Principal, command: BilibiliSettingsInput) -> BilibiliSettingsView:
        async with self.login_lock:
            profile = await self.profile(command.credential)
            return await run_in_threadpool(self._put, actor.id, command.credential, profile)

    def _put(self, owner_id: str, credential: BilibiliCredential, profile: BilibiliProfile) -> BilibiliSettingsView:
        with credential_changes() as changes, self.database(write=True) as repository:
            return self.save(repository, owner_id, credential, profile.account_id, changes, profile)

    def save(
        self, repository: Repository, owner_id: str, credential: BilibiliCredential, account_id: str,
        changes: CredentialChanges, profile: BilibiliProfile | None = None, role: BilibiliAccountRole = "primary",
    ) -> BilibiliSettingsView:
        other = repository.bilibili_account(owner_id, "secondary" if role == "primary" else "primary")
        if other is not None and other.account_id == account_id:
            raise WorkbenchError(409, "bilibili_duplicate_account", "主账号和次账号必须使用不同的 B 站账号")
        previous = repository.bilibili_account(owner_id, role)
        if role == "primary" and (previous is None or previous.account_id != account_id):
            plans = repository.pending_publications(owner_id)
            if plans and (previous is not None or any(
                repository.send_batch(plan.task_id).account_id != account_id for plan in plans
            )):
                raise WorkbenchError(
                    409, "preload_rebind_requires_cancel",
                    "存在等待公开的预装投递，请退出原主账号或取消待公开投递后再换绑",
                )
        reference = changes.put(self.credentials, self._encode(credential), previous.secret_ref if previous else None)
        account = BilibiliAccount(account_id=account_id, version=previous.version + 1 if previous else 1,
                                  secret_ref=reference, name=profile.name if profile else None,
                                  avatar_url=profile.avatar_url if profile else None,
                                  level=profile.level if profile else None)
        repository.save_bilibili_account(owner_id, account, role)
        return BilibiliSettingsView(configured=True, account_id=account_id, version=account.version)

    @staticmethod
    def _encode(credential: BilibiliCredential) -> SecretStr:
        return SecretStr(json.dumps({
            name: value.get_secret_value() for name, value in credential if value is not None
        }, ensure_ascii=True))

    def save_scanned(self, owner_id: str, credential: BilibiliLoginSecret, profile: BilibiliProfile,
                     role: BilibiliAccountRole) -> None:
        credential = credential.model_copy(update={"dedeuserid": SecretStr(profile.account_id)})
        with credential_changes() as changes, self.database(write=True) as repository:
            self.save(repository, owner_id, credential, profile.account_id, changes, profile, role)

    def replace_secret(self, owner_id: str, account: BilibiliAccount,
                       credential: BilibiliLoginSecret, role: BilibiliAccountRole) -> BilibiliAccount | None:
        with credential_changes() as changes, self.database(write=True) as repository:
            if repository.bilibili_account(owner_id, role) != account:
                return None
            reference = changes.put(self.credentials, self._encode(credential), account.secret_ref)
            updated = account.model_copy(update={"secret_ref": reference})
            repository.save_bilibili_account(owner_id, updated, role)
            return updated

    def save_level(self, owner_id: str, role: BilibiliAccountRole, account_id: str, level: int | None) -> None:
        with self.database(write=True) as repository:
            account = repository.bilibili_account(owner_id, role)
            if account is not None and account.account_id == account_id and account.level != level:
                repository.save_bilibili_account(owner_id, account.model_copy(update={"level": level}), role)

    def _preload_logout(self, repository: Repository, owner_id: str, account: BilibiliAccount):
        actor = Principal(id=owner_id)
        plans = repository.pending_publications(owner_id)
        records = [require_task(repository, actor, plan.task_id) for plan in plans]
        if not records:
            return None, records
        fingerprint = json.dumps([
            owner_id, account.account_id, account.version,
            [(plan.task_id, plan.publish_at, plan.overdue, record.task.version)
             for plan, record in zip(plans, records, strict=True)],
        ]).encode()
        return hmac.digest(self._logout_key, fingerprint, "sha256").hex(), records

    def logout_confirmation(self, owner_id: str) -> str | None:
        with self.database() as repository:
            account = repository.bilibili_account(owner_id)
            return self._preload_logout(repository, owner_id, account)[0] if account else None

    def _account_confirmation(self, owner_id: str, role: BilibiliAccountRole, account: BilibiliAccount) -> str:
        binding = json.dumps([owner_id, role, account.account_id, account.version, account.secret_ref]).encode()
        return hmac.digest(self._logout_key, binding, "sha256").hex()

    @staticmethod
    def _active_sends(repository: Repository, owner_id: str) -> list[tuple[TaskRecord, bool]]:
        active = []
        for index, record in enumerate(repository.send_queue_records(owner_id)):
            task = record.task
            checkpoint = task.checkpoint
            assert isinstance(checkpoint, SendCheckpoint)
            if task.state == "paused" or (task.state == "queued" and not checkpoint.started):
                continue
            in_flight = repository.count_deliveries(task.id, "in_flight") > 0
            if (in_flight or task.state in {"running", "backoff", "pausing"}
                    or (index == 0 and task.state == "queued")):
                active.append((record, in_flight))
        return active

    def _secondary_logout(
        self, repository: Repository, owner_id: str, account: BilibiliAccount,
        active: list[tuple[TaskRecord, bool]], unavailable_primary_ref: str | None,
    ) -> SecondaryLogoutImpact | None:
        secondary_eligible = account.level and repository.sending_settings(owner_id).dual_account_enabled
        required_primary_ids = set()
        for record, in_flight in active:
            task = record.task
            batch = repository.send_batch(task.id)
            if batch.secondary_account_id != account.account_id:
                continue
            secondary_in_flight = in_flight and repository.count_deliveries(task.id, "in_flight", role="secondary")
            if secondary_in_flight or (secondary_eligible and not task.checkpoint.primary_only
                                       and task.state != "cancelling"):
                required_primary_ids.add(batch.account_id)
        if not required_primary_ids:
            return None
        primary = repository.bilibili_account(owner_id)
        if (primary is None or required_primary_ids != {primary.account_id}
                or primary.secret_ref == unavailable_primary_ref or self.primary_logout_in_progress(owner_id)):
            return "wait_for_primary"
        try:
            can_take_over = self.has_saved_credential(primary)
        except WorkbenchError:
            can_take_over = False
        return "takeover" if can_take_over else "wait_for_primary"

    def logout_impact(
        self, owner_id: str, role: BilibiliAccountRole, unavailable_primary_ref: str | None,
    ) -> BilibiliLogoutImpact:
        with self.database() as repository:
            account = repository.bilibili_account(owner_id, role)
            if account is None:
                return BilibiliLogoutImpact()
            confirmation = self._account_confirmation(owner_id, role, account)
            active = self._active_sends(repository, owner_id)
            if role == "primary":
                preload, _ = self._preload_logout(repository, owner_id, account)
                return BilibiliLogoutImpact(account_confirmation=confirmation, preload_confirmation=preload,
                                            pause_required=bool(active))
            return BilibiliLogoutImpact(account_confirmation=confirmation, secondary_impact=self._secondary_logout(
                repository, owner_id, account, active, unavailable_primary_ref,
            ))

    def primary_logout_in_progress(self, owner_id: str) -> bool:
        return owner_id in self._primary_logouts

    def begin_primary_logout(self, owner_id: str) -> None:
        if self.primary_logout_in_progress(owner_id):
            raise WorkbenchError(409, "bilibili_logout_busy", "正在等待投递回执，主账号退出仍在进行")
        self._primary_logouts.add(owner_id)

    def finish_primary_logout(self, owner_id: str) -> None:
        self._primary_logouts.discard(owner_id)

    def logout(
        self, owner_id: str, role: BilibiliAccountRole, command: BilibiliLogout,
        unavailable_primary_ref: str | None,
    ) -> tuple[bool, BilibiliLoginSecret | None]:
        with credential_changes() as changes, self.database(write=True) as repository:
            account = repository.bilibili_account(owner_id, role)
            confirmation = self._account_confirmation(owner_id, role, account) if account else None
            if command.account_confirmation is not None and command.account_confirmation != confirmation:
                raise WorkbenchError(409, "bilibili_logout_confirmation", "账号已变化，请重新确认退出")
            if account is None:
                if command.preload_confirmation is not None:
                    raise WorkbenchError(409, "preload_logout_confirmation", "主账号已变化，请重新确认退出")
                return True, None
            active = self._active_sends(repository, owner_id)
            if role == "primary":
                expected, records = self._preload_logout(repository, owner_id, account)
                if expected != command.preload_confirmation:
                    raise WorkbenchError(409, "preload_logout_confirmation", "预装投递任务已变化，请重新确认退出")
                if active and (not command.pause_active or command.account_confirmation is None):
                    raise WorkbenchError(409, "bilibili_logout_confirmation", "当前有投递任务正在进行，请先暂停投递")
                for record, in_flight in active:
                    state = "pausing" if in_flight else "paused"
                    if record.task.state not in {state, "cancelling"}:
                        advance(repository, record, state=state)
                if any(in_flight for _, in_flight in active):
                    return False, None
                for record in records:
                    Sending.withdraw(repository, record)
            else:
                impact = self._secondary_logout(repository, owner_id, account, active, unavailable_primary_ref)
                if impact is not None and (command.account_confirmation is None or impact != command.secondary_confirmation):
                    raise WorkbenchError(409, "bilibili_logout_confirmation", "次账号投递状态已变化，请重新确认退出")
            try:
                credential = self._read(account)
            except WorkbenchError:
                credential = None
            if credential is not None:
                credential = credential.model_copy(update={"dedeuserid": SecretStr(account.account_id)})
            repository.delete_bilibili_account(owner_id, role)
            changes.remove(self.credentials, account.secret_ref)
            return True, credential
