from typing import Literal

from pydantic import BaseModel, Field

from danmaku.domain.inputs import Snapshot, SourceItem
from danmaku.domain.text_encoding import TextEncoding
from danmaku.domain.workbench import Command, Task

MAX_BYTES = 10 * 1024 * 1024
MAX_ITEMS = 50_000
ImportFormat = Literal["csv", "tsv", "json"]
ImportEncoding = TextEncoding


class ImportOptions(Command):
    filename: str | None = Field(default=None, max_length=255)


class ImportIssue(BaseModel):
    line: int | None = None
    field: str
    message: str


class ParsedImport(BaseModel):
    items: list[SourceItem] = Field(default_factory=list)
    errors: list[ImportIssue] = Field(default_factory=list)
    blank_count: int = 0
    format: ImportFormat | None = None
    encoding: ImportEncoding | None = None


class ImportPreview(BaseModel):
    token: str
    fingerprint: str
    total: int
    valid: int
    outside_count: int
    blank_count: int
    errors: list[ImportIssue]
    sample: list[SourceItem]
    format: ImportFormat | None = None
    encoding: ImportEncoding | None = None
    duplicate: str | None = None
    possible: list[str] = Field(default_factory=list)


class ImportResult(BaseModel):
    task: Task | None = None
    snapshot: Snapshot | None = None
