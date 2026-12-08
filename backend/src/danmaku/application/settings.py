from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from danmaku.application.classification.settings import GoogleSave, Settings
from danmaku.application.credential_changes import credential_changes
from danmaku.application.ports import UnitOfWork
from danmaku.application.sending.settings import BilibiliSettings
from danmaku.domain.bilibili_login import BilibiliProfile
from danmaku.domain.settings import SendingSettings, SettingsUpdate, SettingsView
from danmaku.domain.workbench import Principal, WorkbenchError


class WorkbenchSettings:
    def __init__(self, database: UnitOfWork, bilibili: BilibiliSettings, llm: Settings):
        self.database = database
        self.bilibili = bilibili
        self.llm = llm

    def get(self, actor: Principal) -> SettingsView:
        with self.database() as repository:
            return SettingsView(bilibili=self.bilibili.view(repository, actor.id),
                                llm=self.llm.view(repository, actor.id),
                                review=repository.review_settings(actor.id),
                                sending=repository.sending_settings(actor.id))

    async def put(self, actor: Principal, command: SettingsUpdate) -> SettingsView:
        google = await self.llm.prepare_google(actor.id, command.llm)
        if command.bilibili is None:
            return await run_in_threadpool(self._put, actor.id, command, None, google)
        async with self.bilibili.login_lock:
            profile = await self.bilibili.profile(command.bilibili)
            return await run_in_threadpool(self._put, actor.id, command, profile, google)

    def _put(
        self, owner_id: str, command: SettingsUpdate, profile: BilibiliProfile | None, google: GoogleSave | None,
    ) -> SettingsView:
        with credential_changes() as changes, self.database(write=True) as repository:
            sending = repository.sending_settings(owner_id)
            if command.sending is not None:
                values = command.sending.model_dump(exclude_unset=True, exclude_none=True)
                try:
                    updated = SendingSettings.model_validate({**sending.model_dump(), **values})
                except ValidationError:
                    raise WorkbenchError(422, "invalid_fields", "请求字段格式无效") from None
                if updated != sending:
                    repository.save_sending_settings(owner_id, updated)
                    sending = updated
            if command.bilibili is not None:
                assert profile is not None
                bilibili = self.bilibili.save(repository, owner_id, command.bilibili, profile.account_id, changes, profile)
            else:
                bilibili = self.bilibili.view(repository, owner_id)
            llm = (self.llm.save(repository, owner_id, command.llm, changes, google) if command.llm is not None
                   else self.llm.view(repository, owner_id))
            review = repository.review_settings(owner_id)
            if command.review is not None and command.review != review:
                review = command.review
                repository.save_review_settings(owner_id, review)
            return SettingsView(bilibili=bilibili, llm=llm, review=review, sending=sending)
