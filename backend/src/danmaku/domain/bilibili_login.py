from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field, SecretStr

from danmaku.domain.sending import BilibiliCredential
from danmaku.domain.workbench import Command, NumericId


class BilibiliLoginSecret(BilibiliCredential):
    refresh_token: SecretStr | None = Field(None, min_length=1, max_length=512)
    pending_confirmation: SecretStr | None = Field(None, min_length=1, max_length=512)
    dedeuserid: SecretStr | None = Field(None, min_length=1, max_length=32)


class BilibiliProfile(BaseModel):
    account_id: NumericId
    name: str | None = None
    avatar_url: str | None = None
    level: int | None = Field(default=None, ge=0)


class BilibiliLoginStatus(BaseModel):
    status: Literal["unconfigured", "valid", "renewal_required", "unavailable"]
    profile: BilibiliProfile | None = None
    auto_refresh: bool = False


class BilibiliQrCode(BaseModel):
    id: str
    image: str


class BilibiliQrStatus(BaseModel):
    status: Literal["waiting", "scanned", "expired", "authenticated"]
    login: BilibiliLoginStatus | None = None


SecondaryLogoutImpact = Literal["takeover", "wait_for_primary"]


class BilibiliLogoutImpact(BaseModel):
    account_confirmation: str | None = None
    preload_confirmation: str | None = None
    pause_required: bool = False
    secondary_impact: SecondaryLogoutImpact | None = None


class BilibiliLogout(Command):
    account_confirmation: str | None = Field(None, pattern=r"^[0-9a-f]{64}$")
    preload_confirmation: str | None = Field(None, pattern=r"^[0-9a-f]{64}$")
    pause_active: bool = False
    secondary_confirmation: SecondaryLogoutImpact | None = None


@dataclass(frozen=True)
class QrChallenge:
    key: str = field(repr=False)
    image: str = field(repr=False)
