from pydantic import SecretStr

from danmaku.application.classification.chatgpt import ChatGPTSessions, reconnect
from danmaku.application.credential_changes import CredentialChanges, credential_changes
from danmaku.application.ports import CredentialStore, Repository, UnitOfWork
from danmaku.domain.analysis import MOCK_CONFIG, ModelConfig, ModelConfigInput, ModelSettings
from danmaku.domain.workbench import Principal, WorkbenchError


def require_config(repository: Repository, owner_id: str, version: int) -> ModelConfig:
    config = MOCK_CONFIG if version == 0 else repository.model_config(owner_id, version)
    if config is None:
        raise WorkbenchError(404, "llm_config_not_found", "找不到模型配置版本")
    return config


class Settings:
    def __init__(self, database: UnitOfWork, credentials: CredentialStore, chatgpt: ChatGPTSessions):
        self.database = database
        self.credentials = credentials
        self.chatgpt = chatgpt

    @staticmethod
    def _deepseek_key(repository: Repository, owner_id: str) -> str | None:
        for endpoint in ("https://api.deepseek.com", "https://api.deepseek.com/v1"):
            if repository.model_credential(owner_id, endpoint):
                return endpoint
        return None

    def _secret(self, repository: Repository, owner_id: str, config: ModelConfig) -> SecretStr | None:
        if config.base_url is None:
            return None
        reference = repository.model_credential(owner_id, config.base_url)
        return self.credentials.get(reference) if reference else None

    def secret(self, owner_id: str, config: ModelConfig) -> SecretStr | None:
        if config.provider == "mock":
            return None
        endpoint = config.base_url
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
        if config.provider == "chatgpt_subscription":
            configured = self.chatgpt.is_configured(repository, owner_id, config.chatgpt_account_id)
        else:
            configured = config.provider == "mock" or self._secret(repository, owner_id, config) is not None
        return ModelSettings(
            **config.model_dump(), configured=configured,
            deepseek_key_endpoint=self._deepseek_key(repository, owner_id),
        )

    def get(self, actor: Principal) -> ModelSettings:
        with self.database() as repository:
            return self.view(repository, actor.id)

    def view(self, repository: Repository, owner_id: str) -> ModelSettings:
        config = repository.model_config(owner_id) or MOCK_CONFIG
        return self._view(repository, owner_id, config)

    def put(self, actor: Principal, command: ModelConfigInput) -> ModelSettings:
        with credential_changes() as changes, self.database(write=True) as repository:
            return self.save(repository, actor.id, command, changes)

    def save(
        self, repository: Repository, owner_id: str, command: ModelConfigInput, changes: CredentialChanges,
    ) -> ModelSettings:
        endpoint = command.base_url
        is_chatgpt = command.provider == "chatgpt_subscription"
        if (command.provider != "openai_compatible" and (
            endpoint or command.api_key is not None or command.remove_api_key
        )) or (
            command.provider == "openai_compatible" and endpoint is None
        ) or (command.remove_api_key and command.api_key is not None) or (
            not is_chatgpt and (command.chatgpt_account_id is not None or command.chatgpt_effort is not None)
        ):
            raise WorkbenchError(422, "invalid_llm_config", "模型服务商、端点或密钥参数不匹配")

        if is_chatgpt:
            model = self.chatgpt.selectable_model(repository, owner_id, command.chatgpt_account_id, command.model)
            if model is None:
                raise WorkbenchError(409, "chatgpt_model_unavailable", "请登录 ChatGPT 并从最新目录选择模型")
            effort = command.chatgpt_effort
            if (
                (not model.efforts and effort is not None)
                or (model.efforts and (effort not in model.efforts or command.thinking_enabled != (effort != "none")))
            ):
                raise WorkbenchError(422, "chatgpt_effort_invalid", "所选模型不支持此思考设置")

        latest = repository.model_config(owner_id) or MOCK_CONFIG
        config = ModelConfig(
            provider=command.provider, base_url=endpoint, model=command.model, version=latest.version + 1,
            thinking_enabled=command.thinking_enabled, reasoning_effort=command.reasoning_effort,
            extra_requirements=command.extra_requirements,
            chatgpt_account_id=command.chatgpt_account_id, chatgpt_effort=command.chatgpt_effort,
        )
        if command.api_key is not None:
            assert endpoint is not None
            previous = repository.model_credential(owner_id, endpoint)
            reference = changes.put(self.credentials, command.api_key, previous)
            repository.save_model_credential(owner_id, endpoint, reference)
        elif command.remove_api_key:
            assert endpoint is not None
            changes.remove(self.credentials, repository.model_credential(owner_id, endpoint))
            repository.remove_model_credential(owner_id, endpoint)

        repository.save_model_config(owner_id, config)
        return self._view(repository, owner_id, config)
