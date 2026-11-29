import asyncio
import json
import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from time import time
from typing import Literal, Protocol
from uuid import uuid4

from pydantic import BaseModel, ValidationError, field_validator

from danmaku.application.ports import Repository, UnitOfWork
from danmaku.diagnostics import event, observe_task
from danmaku.domain.chatgpt import ChatGPTAccount, ChatGPTCatalog, ChatGPTModel, ChatGPTStatus
from danmaku.domain.workbench import WorkbenchError

DIRECT_SCOPES = {"resource.invoke", "chatgpt.tokens.use.direct"}
EXPIRED_TOKENS = {
    "invalid_grant", "invalid_refresh_token", "token_expired", "refresh_token_expired",
    "refresh_token_invalidated", "refresh_token_reused",
}


class TokenProtection(Protocol):
    def seal(self, value: bytes) -> str: ...
    def open(self, value: str) -> bytes: ...


class ChatGPTGateway(Protocol):
    async def tokens(self, client_id: str, **fields: str) -> dict: ...
    async def identity(self, token: str, client_id: str, nonce: str | None = None) -> dict: ...
    async def revoke(self, client_id: str, refresh_token: str) -> bool: ...
    async def models(self, access_token: str) -> list[ChatGPTModel]: ...


class AuthorizationAttempt(Protocol):
    async def run(self) -> tuple[str, str, str, str, str]: ...


class Tokens(BaseModel):
    access_token: str
    refresh_token: str | None = None
    id_token: str | None = None
    scope: str = ""
    token_type: str
    expires_in: int
    saved_at: float

    @field_validator("access_token", "refresh_token", "id_token")
    @classmethod
    def bearer_safe(cls, token: str | None) -> str | None:
        if token is not None and (not token or any(not 33 <= ord(char) <= 126 for char in token)):
            raise ValueError("invalid token")
        return token

    @property
    def sharing(self) -> bool:
        return DIRECT_SCOPES <= set(self.scope.split())


@dataclass
class Login:
    task: asyncio.Task | None = None
    state: Literal["idle", "pending", "succeeded", "failed"] = "idle"
    message: str = ""


def reconnect() -> WorkbenchError:
    return WorkbenchError(409, "chatgpt_reconnect", "请重新登录此分析所用的 ChatGPT 账户，再继续分析")


def _active_profile(data: dict) -> dict | None:
    return data.get("accounts", {}).get(data.get("active_account"))


class ChatGPTSessions:
    def __init__(
        self, database: UnitOfWork, gateway: ChatGPTGateway, protection: TokenProtection,
        lock: Callable[[], AbstractAsyncContextManager], authorization: Callable[..., AuthorizationAttempt],
    ):
        self.database = database
        self.gateway = gateway
        self.protection = protection
        self.lock = lock
        self.authorization = authorization
        self.logins: dict[str, Login] = {}
        self.catalogs: dict[tuple[str, str], ChatGPTCatalog] = {}
        self.refreshes: dict[tuple[str, str], asyncio.Task] = {}

    def _read(self, owner: str) -> dict:
        with self.database() as repository:
            return repository.chatgpt_settings(owner)

    def _change(self, owner: str, update: Callable[[dict], None]) -> None:
        with self.database(write=True) as repository:
            data = repository.chatgpt_settings(owner)
            update(data)
            repository.save_chatgpt_settings(owner, data)

    async def _save_rotated(self, owner: str, account: str, replacement: Tokens, *, pending: bool = False) -> None:
        sealed = self.protection.seal(replacement.model_dump_json().encode())

        def update(data: dict) -> None:
            profile = data["accounts"][account]
            if pending:
                profile["pending_tokens"] = sealed
            else:
                profile.update(sealed=sealed, sharing=replacement.sharing)
                profile.pop("pending_tokens", None)

        for attempt in range(5):
            try:
                self._change(owner, update)
                return
            except WorkbenchError as error:
                if error.info.code != "database_busy" or attempt == 4:
                    raise
                await asyncio.sleep(0.2)

    def _unseal(self, sealed: str | None) -> Tokens | None:
        if not sealed:
            return None
        try:
            return Tokens.model_validate_json(self.protection.open(sealed))
        except ValidationError:
            raise WorkbenchError(503, "chatgpt_storage", "ChatGPT 凭据存储暂不可用", True) from None

    @staticmethod
    def is_configured(repository: Repository, owner: str, account: str | None) -> bool:
        profile = repository.chatgpt_settings(owner).get("accounts", {}).get(account)
        return bool(profile and profile.get("sealed") and profile.get("sharing"))

    def status(self, owner: str) -> ChatGPTStatus:
        data = self._read(owner)
        accounts = [
            ChatGPTAccount(id=key, label=profile["label"], connected=bool(profile.get("sealed")),
                           sharing=profile.get("sharing", False))
            for key, profile in data.get("accounts", {}).items() if "label" in profile
        ]
        login = self.logins.get(owner) or Login()
        active = _active_profile(data)
        return ChatGPTStatus(accounts=accounts, active_account=data.get("active_account"),
                             login=login.state, login_message=login.message,
                             first_use=bool(active and active.get("sharing") and not data.get("welcomed")))

    async def start(self, owner: str, account: str | None, consent: bool, new_registration: bool) -> ChatGPTStatus:
        async with self.lock():
            now = self.logins.get(owner)
            if now and now.task and not now.task.done():
                return self.status(owner)
            data = self._read(owner)
            if account and account not in data.get("accounts", {}):
                raise WorkbenchError(404, "chatgpt_account_unknown", "找不到此 ChatGPT 账户")
            if "host" not in data:
                host = f"urn:uuid:{uuid4()}"
                self._change(owner, lambda current: current.update(host=host))
                data["host"] = host
            # Reuse the issued registration if a first exchange failed before it had a verified identity.
            if not new_registration:
                account = account or data.get("pending_registration")
            profile = data.get("accounts", {}).get(account, {})
            authorization = self.authorization(profile.get("client_id"), data["host"], consent)
            login = self.logins[owner] = Login(state="pending")
            login.task = observe_task(asyncio.create_task(self._login(owner, account, authorization, login)), "oauth_login")
            return self.status(owner)

    def _tokens(self, body: dict, previous: Tokens | None = None) -> Tokens:
        if previous:
            if "id_token" in body and not isinstance(body["id_token"], str):
                raise WorkbenchError(409, "chatgpt_identity_invalid", "ChatGPT 返回的刷新身份无效")
            body = {"scope": previous.scope, "id_token": previous.id_token, **body}
            if not isinstance(body.get("refresh_token"), str):
                raise WorkbenchError(503, "chatgpt_token_invalid", "ChatGPT 未返回新的刷新令牌")
        try:
            tokens = Tokens.model_validate({**body, "saved_at": time()})
            if tokens.token_type.lower() != "bearer" or tokens.expires_in <= 0 or (
                tokens.sharing and not tokens.refresh_token
            ):
                raise ValueError
            return tokens
        except (ValidationError, ValueError):
            raise WorkbenchError(503, "chatgpt_token_invalid", "ChatGPT 返回的凭据格式无效") from None

    async def _login(self, owner: str, account: str | None, authorization: AuthorizationAttempt, login: Login) -> None:
        try:
            code, client_id, verifier, redirect, nonce = await authorization.run()
            async with self.lock():
                account = account or uuid4().hex

                def register(data: dict) -> None:
                    profiles = data.setdefault("accounts", {})
                    if account not in profiles:
                        profiles[account] = {"client_id": client_id}
                        data["pending_registration"] = account

                self._change(owner, register)
                try:
                    body = await self.gateway.tokens(
                        client_id, grant_type="authorization_code", code=code, code_verifier=verifier,
                        redirect_uri=redirect,
                    )
                except WorkbenchError as error:
                    if error.info.code == "invalid_client":
                        def forget_incomplete(data: dict) -> None:
                            if data.get("pending_registration") == account:
                                data["accounts"].pop(account)
                                data.pop("pending_registration")
                        self._change(owner, forget_incomplete)
                    raise
                tokens = self._tokens(body)
                if not tokens.id_token:
                    raise WorkbenchError(409, "chatgpt_identity_invalid", "ChatGPT 未返回可验证的账户身份")
                identity = await self.gateway.identity(tokens.id_token, client_id, nonce)
                data = self._read(owner)
                profile = data["accounts"][account]
                if profile["client_id"] != client_id or profile.get("subject", identity["sub"]) != identity["sub"]:
                    raise WorkbenchError(409, "chatgpt_account_mismatch", "登录的 ChatGPT 账户与所选注册不匹配")
                sealed = self.protection.seal(tokens.model_dump_json().encode())
                email = identity.get("email")
                label = profile.get("label") or (email if isinstance(email, str) and email else "ChatGPT 账户")
                def save(current: dict) -> None:
                    saved = current["accounts"][account]
                    saved.pop("pending_tokens", None)
                    saved.update(
                        subject=identity["sub"], label=label, sealed=sealed, sharing=tokens.sharing,
                    )
                    current["active_account"] = account
                    if current.get("pending_registration") == account:
                        current.pop("pending_registration")

                self._change(owner, save)
                self._invalidate_catalog(owner, account)
                if tokens.sharing:
                    self._schedule_catalog(owner, account)
                login.state = "succeeded"
                if not tokens.sharing:
                    login.message = "已登录 ChatGPT，请授权使用订阅额度后再获取模型"
        except asyncio.CancelledError:
            login.state = "idle"
            raise
        except WorkbenchError as error:
            event("chatgpt", "login_failed", logging.WARNING, error=error, repeat=True, code=error.info.code)
            login.state = "failed"
            login.message = error.info.message

    async def cancel(self, owner: str) -> ChatGPTStatus:
        login = self.logins.get(owner)
        if login and login.task and not login.task.done():
            login.task.cancel()
            await asyncio.gather(login.task, return_exceptions=True)
        self.logins.pop(owner, None)
        return self.status(owner)

    async def acknowledge(self, owner: str) -> ChatGPTStatus:
        async with self.lock():
            if self.status(owner).first_use:
                self._change(owner, lambda data: data.update(welcomed=True))
        return self.status(owner)

    async def select(self, owner: str, account: str) -> ChatGPTStatus:
        async with self.lock():
            data = self._read(owner)
            if "label" not in data.get("accounts", {}).get(account, {}):
                raise WorkbenchError(404, "chatgpt_account_unknown", "找不到此 ChatGPT 账户")
            if self.logins.get(owner, Login()).state == "pending":
                raise WorkbenchError(409, "chatgpt_login_pending", "请先完成或取消 ChatGPT 登录")
            self._change(owner, lambda current: current.update(active_account=account))
            self.logins.pop(owner, None)
            self.refresh(owner)
            return self.status(owner)

    @staticmethod
    def _forget(data: dict, account: str) -> None:
        profile = data["accounts"][account]
        profile.pop("sealed", None)
        profile.pop("pending_tokens", None)
        profile["sharing"] = False

    async def logout(self, owner: str, account: str) -> bool:
        await self.cancel(owner)
        async with self.lock():
            profile = self._read(owner).get("accounts", {}).get(account)
            if not profile:
                raise WorkbenchError(404, "chatgpt_account_unknown", "找不到此 ChatGPT 账户")
            try:
                tokens = self._unseal(profile.get("pending_tokens") or profile.get("sealed"))
                confirmed = not tokens or not tokens.refresh_token or await self.gateway.revoke(
                    profile["client_id"], tokens.refresh_token,
                )
            except WorkbenchError:
                confirmed = False
            self._change(owner, lambda data: self._forget(data, account))
            self._invalidate_catalog(owner, account)
            return confirmed

    async def access(self, owner: str, account: str, *, rejected_token: str | None = None) -> str:
        async with self.lock():
            profile = self._read(owner).get("accounts", {}).get(account, {})
            tokens = self._unseal(profile.get("sealed"))
            if not tokens or not tokens.sharing or not tokens.refresh_token:
                raise reconnect()
            pending = self._unseal(profile.get("pending_tokens"))
            if pending is None and tokens.access_token != rejected_token and (
                time() < tokens.saved_at + tokens.expires_in - 60
            ):
                return tokens.access_token
            rotation = asyncio.create_task(self._rotate(owner, account, profile, tokens, pending))
            try:
                return await asyncio.shield(rotation)
            except asyncio.CancelledError:
                # Persist a rotated refresh token before allowing another caller to open the session.
                await asyncio.gather(rotation, return_exceptions=True)
                raise

    async def _rotate(self, owner: str, account: str, profile: dict, tokens: Tokens, pending: Tokens | None) -> str:
        assert tokens.refresh_token
        client_id = profile["client_id"]
        replacement = pending
        if replacement is None:
            try:
                body = await self.gateway.tokens(
                    client_id, grant_type="refresh_token", refresh_token=tokens.refresh_token,
                )
                replacement = self._tokens(body, tokens)
            except WorkbenchError as error:
                if error.info.code not in EXPIRED_TOKENS | {"chatgpt_identity_invalid"}:
                    raise
                self._change(owner, lambda data: self._forget(data, account))
                raise reconnect() from None
            if "id_token" in body:
                # The upstream grant already rotated. Keep a protected checkpoint while validating it.
                await self._save_rotated(owner, account, replacement, pending=True)
                pending = replacement
        if pending is not None:
            assert pending.id_token
            try:
                identity = await self.gateway.identity(pending.id_token, client_id)
                if identity["sub"] != profile["subject"]:
                    raise reconnect()
            except WorkbenchError as error:
                if error.info.retryable:
                    raise
                self._change(owner, lambda data: self._forget(data, account))
                raise reconnect() from None
        await self._save_rotated(owner, account, replacement)
        if not replacement.sharing:
            raise reconnect()
        if time() >= replacement.saved_at + replacement.expires_in:
            raise WorkbenchError(503, "chatgpt_unavailable", "ChatGPT 授权需要再次刷新，请稍后重试", True)
        return replacement.access_token

    def catalog(self, owner: str) -> ChatGPTCatalog:
        data = self._read(owner)
        account = data.get("active_account")
        profile = _active_profile(data)
        if not account or not profile or not profile.get("sharing"):
            return ChatGPTCatalog(account_id=account)
        return self.catalogs.get((owner, account), ChatGPTCatalog(account_id=account))

    def refresh(self, owner: str) -> ChatGPTCatalog:
        data = self._read(owner)
        profile = _active_profile(data)
        if profile and profile.get("sharing") and profile.get("sealed"):
            self._schedule_catalog(owner, data["active_account"])
        return self.catalog(owner)

    def selectable_model(
        self, repository: Repository, owner: str, account: str | None, slug: str,
    ) -> ChatGPTModel | None:
        data = repository.chatgpt_settings(owner)
        if account is None or data.get("active_account") != account:
            return None
        profile = _active_profile(data)
        if not profile or not profile.get("sealed") or not profile.get("sharing"):
            return None
        catalog = self.catalogs.get((owner, account))
        if catalog is None or catalog.state not in {"ready", "loading"}:
            return None
        return next((model for model in catalog.models if model.slug == slug), None)

    def _invalidate_catalog(self, owner: str, account: str) -> None:
        key = (owner, account)
        task = self.refreshes.pop(key, None)
        if task:
            task.cancel()
        self.catalogs.pop(key, None)

    def _schedule_catalog(self, owner: str, account: str) -> None:
        key = (owner, account)
        if key in self.refreshes:
            return
        previous = self.catalogs.get(key)
        self.catalogs[key] = ChatGPTCatalog(
            account_id=account, state="loading", models=previous.models if previous else [],
        )
        self.refreshes[key] = observe_task(asyncio.create_task(self._refresh_catalog(owner, account)), "oauth_model_catalog")

    async def _refresh_catalog(self, owner: str, account: str) -> None:
        key = (owner, account)
        try:
            token = await self.access(owner, account)
            try:
                models = await self.gateway.models(token)
            except WorkbenchError as error:
                if error.info.code != "chatgpt_token_rejected":
                    raise
                token = await self.access(owner, account, rejected_token=token)
                models = await self.gateway.models(token)
            self.catalogs[key] = ChatGPTCatalog(account_id=account, state="ready", models=models)
        except WorkbenchError as error:
            event("chatgpt", "catalog_failed", logging.WARNING, error=error, repeat=True, code=error.info.code)
            self.catalogs[key] = ChatGPTCatalog(account_id=account, state="failed", message=error.info.message)
        finally:
            if self.refreshes.get(key) is asyncio.current_task():
                self.refreshes.pop(key, None)

    async def close(self) -> None:
        pending = [login.task for login in self.logins.values() if login.task] + list(self.refreshes.values())
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
