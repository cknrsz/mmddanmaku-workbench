from __future__ import annotations

from dataclasses import dataclass

from pydantic import SecretStr
from starlette.concurrency import run_in_threadpool

from danmaku.application.classification.chatgpt import ChatGPTSessions, reconnect
from danmaku.application.classification.google_ai import GoogleCapability, GoogleCatalogSource, supported_models
from danmaku.application.classification.model import ModelFailure
from danmaku.application.credential_changes import CredentialChanges, credential_changes
from danmaku.application.ports import CredentialStore, Repository, UnitOfWork
from danmaku.domain.analysis import MOCK_CONFIG, ModelConfig, ModelConfigInput, ModelSettings
from danmaku.domain.google_ai import (
    GOOGLE_API, GOOGLE_CREDENTIAL, GOOGLE_MODEL_ID, GoogleCatalog, GoogleRequestOptions, GoogleThinking,
)
from danmaku.domain.workbench import Principal, WorkbenchError


def require_config(repository: Repository, owner_id: str, version: int) -> ModelConfig:
    config = MOCK_CONFIG if version == 0 else repository.model_config(owner_id, version)
    if config is None:
        raise WorkbenchError(404, "llm_config_not_found", "找不到模型配置版本")
    return config


class Settings:
    def __init__(
        self, database: UnitOfWork, credentials: CredentialStore, chatgpt: ChatGPTSessions, google: GoogleCatalogSource,
    ):
        self.database = database
        self.credentials = credentials
        self.chatgpt = chatgpt
        self.google = google

    @staticmethod
    def _deepseek_key(repository: Repository, owner_id: str) -> str | None:
        for endpoint in ("https://api.deepseek.com", "https://api.deepseek.com/v1"):
            if repository.model_credential(owner_id, endpoint):
                return endpoint
        return None

    def _secret(self, repository: Repository, owner_id: str, config: ModelConfig) -> SecretStr | None:
        endpoint = GOOGLE_CREDENTIAL if config.provider == "google_ai_studio" else config.base_url
        if endpoint is None:
            return None
        reference = repository.model_credential(owner_id, endpoint)
        return self.credentials.get(reference) if reference else None

    def secret(self, owner_id: str, config: ModelConfig) -> SecretStr | None:
        if config.provider == "mock":
            return None
        endpoint = GOOGLE_CREDENTIAL if config.provider == "google_ai_studio" else config.base_url
        secret = None
        if endpoint is not None:
            with self.database() as repository:
                reference = repository.model_credential(owner_id, endpoint)
                if reference is not None:
                    secret = self.credentials.get(reference)
            if reference is not None and secret is None:
                with self.database() as repository:
                    current = repository.model_credential(owner_id, endpoint)
                    if current is not None and current != reference:
                        secret = self.credentials.get(current)
        if secret is None:
            raise WorkbenchError(409, "llm_credential_missing", "请为该模型端点保存 API 密钥")
        return secret

    async def chatgpt_secret(
        self, owner_id: str, config: ModelConfig, rejected: SecretStr | None = None,
    ) -> SecretStr:
        if not config.chatgpt_account_id:
            raise reconnect()
        return SecretStr(await self.chatgpt.access(
            owner_id, config.chatgpt_account_id, rejected_token=rejected.get_secret_value() if rejected else None,
        ))

    def _view(self, repository: Repository, owner_id: str, config: ModelConfig) -> ModelSettings:
        google_reference = repository.model_credential(owner_id, GOOGLE_CREDENTIAL)
        google_configured = google_reference is not None and self.credentials.get(google_reference) is not None
        if config.provider == "chatgpt_subscription":
            configured = self.chatgpt.is_configured(repository, owner_id, config.chatgpt_account_id)
        elif config.provider == "google_ai_studio":
            configured = google_configured
        else:
            configured = config.provider == "mock" or self._secret(repository, owner_id, config) is not None
        return ModelSettings(
            **config.model_dump(), configured=configured,
            deepseek_key_endpoint=self._deepseek_key(repository, owner_id), google_key_configured=google_configured,
        )

    def get(self, actor: Principal) -> ModelSettings:
        with self.database() as repository:
            return self.view(repository, actor.id)

    def view(self, repository: Repository, owner_id: str) -> ModelSettings:
        config = repository.model_config(owner_id) or MOCK_CONFIG
        return self._view(repository, owner_id, config)

    async def put(self, actor: Principal, command: ModelConfigInput) -> ModelSettings:
        prepared = await self.prepare_google(actor.id, command)
        return await run_in_threadpool(self._put, actor.id, command, prepared)

    def _put(self, owner_id: str, command: ModelConfigInput, prepared: GoogleSave | None) -> ModelSettings:
        with credential_changes() as changes, self.database(write=True) as repository:
            return self.save(repository, owner_id, command, changes, prepared)

    def _google_snapshot(self, owner_id: str, read_secret: bool = True) -> tuple[ModelConfig, str | None, SecretStr | None]:
        with self.database() as repository:
            current = repository.model_config(owner_id) or MOCK_CONFIG
            reference = repository.model_credential(owner_id, GOOGLE_CREDENTIAL)
            secret = self.credentials.get(reference) if reference and read_secret else None
        return current, reference, secret

    async def _google_models(self, key: SecretStr | None) -> dict[str, GoogleCapability]:
        if key is None:
            raise WorkbenchError(409, "llm_credential_missing", "请先输入 Google AI Studio API 密钥")
        try:
            return supported_models(await self.google.list_models(key))
        except ModelFailure as exc:
            if exc.code == "llm_credential_rejected":
                raise WorkbenchError(422, exc.code, "Google 拒绝了 API 密钥，请检查密钥和项目权限") from None
            if exc.code == "llm_rate_limited":
                raise WorkbenchError(429, exc.code, "Google 限制了模型目录请求频率，请稍后重试", True) from None
            raise WorkbenchError(502, exc.code, "无法读取 Google 模型目录，请稍后重试", True) from None

    async def google_catalog(self, owner_id: str, key: SecretStr | None) -> GoogleCatalog:
        if key is None:
            _, _, key = await run_in_threadpool(self._google_snapshot, owner_id)
        models = await self._google_models(key)
        return GoogleCatalog(models=sorted((entry.model for entry in models.values()), key=lambda model: model.id))

    async def prepare_google(self, owner_id: str, command: ModelConfigInput | None) -> GoogleSave | None:
        if command is None or command.provider != "google_ai_studio":
            return None
        self._validate_provider_fields(command)
        if not GOOGLE_MODEL_ID.fullmatch(command.model):
            raise WorkbenchError(422, "invalid_llm_config", "Google 模型 ID 格式无效")
        current, reference, key = await run_in_threadpool(
            self._google_snapshot, owner_id, command.api_key is None and not command.remove_api_key,
        )
        same_model = current.provider == command.provider and current.model == command.model
        effort = command.google_thinking
        if same_model and effort is None:
            effort = current.google_thinking
        if (same_model and command.api_key is None and effort == current.google_thinking
                and effort is not None and current.google_options is not None):
            return GoogleSave(current.version, reference, effort, current.google_options)
        if command.remove_api_key:
            raise WorkbenchError(422, "invalid_llm_config", "请先保存当前模型和思考设置，再删除 Google 密钥")
        models = await self._google_models(command.api_key if command.api_key is not None else key)
        capability = models.get(command.model)
        if capability is None:
            raise WorkbenchError(409, "google_model_unavailable", "请从最新 Google 模型目录重新选择模型")
        effort, options = capability.resolve(effort)
        return GoogleSave(current.version, reference, effort, options)

    @staticmethod
    def _validate_provider_fields(command: ModelConfigInput) -> None:
        compatible = command.provider == "openai_compatible"
        google = command.provider == "google_ai_studio"
        chatgpt = command.provider == "chatgpt_subscription"
        if (compatible != (command.base_url is not None)
                or (not (compatible or google) and (command.api_key is not None or command.remove_api_key))
                or (command.remove_api_key and command.api_key is not None)
                or (not chatgpt and (command.chatgpt_account_id is not None or command.chatgpt_effort is not None))
                or (not google and command.google_thinking is not None)):
            raise WorkbenchError(422, "invalid_llm_config", "模型服务商、端点或密钥参数不匹配")

    def save(
        self, repository: Repository, owner_id: str, command: ModelConfigInput, changes: CredentialChanges,
        prepared: GoogleSave | None = None,
    ) -> ModelSettings:
        self._validate_provider_fields(command)
        latest = repository.model_config(owner_id) or MOCK_CONFIG
        endpoint = command.base_url
        credential_endpoint = endpoint
        if command.provider == "google_ai_studio":
            assert prepared is not None
            endpoint = GOOGLE_API
            credential_endpoint = GOOGLE_CREDENTIAL
            if (latest.version != prepared.version
                    or repository.model_credential(owner_id, credential_endpoint) != prepared.reference):
                raise WorkbenchError(409, "google_settings_changed", "Google 模型设置已更新，请重新打开设置")

        if command.provider == "chatgpt_subscription":
            model = self.chatgpt.selectable_model(repository, owner_id, command.chatgpt_account_id, command.model)
            if model is None:
                raise WorkbenchError(409, "chatgpt_model_unavailable", "请登录 ChatGPT 并从最新目录选择模型")
            effort = command.chatgpt_effort
            if (
                (not model.efforts and effort is not None)
                or (model.efforts and (effort not in model.efforts or command.thinking_enabled != (effort != "none")))
            ):
                raise WorkbenchError(422, "chatgpt_effort_invalid", "所选模型不支持此思考设置")

        config = ModelConfig(
            provider=command.provider, base_url=endpoint, model=command.model, version=latest.version + 1,
            thinking_enabled=command.thinking_enabled if prepared is None else prepared.options.thought_text is not None,
            reasoning_effort=command.reasoning_effort,
            extra_requirements=command.extra_requirements,
            chatgpt_account_id=command.chatgpt_account_id, chatgpt_effort=command.chatgpt_effort,
            google_thinking=prepared.effort if prepared else None, google_options=prepared.options if prepared else None,
        )
        if command.api_key is not None:
            assert credential_endpoint is not None
            previous = repository.model_credential(owner_id, credential_endpoint)
            reference = changes.put(self.credentials, command.api_key, previous)
            repository.save_model_credential(owner_id, credential_endpoint, reference)
        elif command.remove_api_key:
            assert credential_endpoint is not None
            changes.remove(self.credentials, repository.model_credential(owner_id, credential_endpoint))
            repository.remove_model_credential(owner_id, credential_endpoint)

        repository.save_model_config(owner_id, config)
        return self._view(repository, owner_id, config)


@dataclass(frozen=True)
class GoogleSave:
    version: int
    reference: str | None
    effort: GoogleThinking
    options: GoogleRequestOptions
