from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
import json
from uuid import uuid4

from pydantic import ValidationError

from danmaku.application.imports import digest
from danmaku.application.ports import Repository, UnitOfWork
from danmaku.domain.presets import (
    BUILTIN_TRANSLATION_PRESET_ID, MAX_PRESET_IMPORT_BYTES, PresetDeactivate, PresetDuplicate, PresetImportIssue,
    PresetImportPreview, PresetSnapshot, PresetSpec, PresetUpdate, PresetVersionView, PresetView, builtin_preset,
    builtin_presets,
)
from danmaku.domain.workbench import Principal, WorkbenchError


def _duplicate_name(source_name: str, custom_name: str | None) -> str:
    if custom_name is not None:
        return custom_name
    suffix = "（副本）"
    base = source_name[: 80 - len(suffix)].rstrip()
    return f"{base}{suffix}" if base else "自定义预设（副本）"


def resolve_preset_snapshot(
    repository: Repository, owner_id: str, preset_id: str, version: int | None = None,
) -> PresetSnapshot:
    builtin = builtin_preset(preset_id)
    if builtin is not None:
        if version is not None and version != builtin.current_version:
            raise WorkbenchError(404, "preset_version_not_found", "找不到指定的预设版本")
        return PresetSnapshot(
            preset_id=builtin.id,
            version=builtin.current_version,
            name=builtin.name,
            description=builtin.description,
            builtin=True,
            engine=builtin.engine,
            operations=list(builtin.operations),
            subtitle_policy=builtin.subtitle_policy,
            instructions=builtin.instructions,
        )
    preset = repository.get_preset(owner_id, preset_id)
    if preset is None:
        raise WorkbenchError(404, "preset_not_found", "找不到预设")
    if not preset.active:
        raise WorkbenchError(409, "preset_inactive", "该预设已停用，无法发起新任务")
    target_version = version if version is not None else preset.current_version
    resolved = repository.get_preset_version(owner_id, preset_id, target_version)
    if resolved is None:
        raise WorkbenchError(404, "preset_version_not_found", "找不到指定的预设版本")
    _, ver = resolved
    return PresetSnapshot(
        preset_id=preset.id,
        version=ver.version,
        name=ver.spec.name,
        description=ver.spec.description,
        builtin=False,
        engine="generic",
        operations=list(ver.spec.operations),
        subtitle_policy=ver.spec.subtitle_policy,
        instructions=ver.spec.instructions,
    )


def _format_import_issues(exc: ValidationError) -> list[PresetImportIssue]:
    issues: list[PresetImportIssue] = []
    for err in exc.errors()[:16]:
        loc = ".".join(str(part) for part in err.get("loc", ())) or "root"
        kind = err.get("type", "")
        if kind == "extra_forbidden":
            issues.append(PresetImportIssue(field=loc, message=f"包含不支持或受限的字段：{loc}"))
        elif kind == "missing":
            issues.append(PresetImportIssue(field=loc, message="缺少必填字段"))
        elif loc == "format_version":
            issues.append(PresetImportIssue(field=loc, message="当前仅支持 format_version = 1"))
        elif loc.startswith("operations"):
            issues.append(PresetImportIssue(field=loc, message="当前阶段仅支持 filter 操作，且不可重复或为空"))
        elif loc == "subtitle_policy":
            issues.append(PresetImportIssue(field=loc, message="字幕要求只能为 required、optional 或 none"))
        else:
            issues.append(PresetImportIssue(field=loc, message="字段格式或长度不符合要求"))
    return issues


class PresetService:
    def __init__(self, database: UnitOfWork, clock: Callable[[], datetime] = lambda: datetime.now(UTC)):
        self.database = database
        self.clock = clock

    def list(self, actor: Principal, *, include_inactive: bool = False) -> list[PresetView]:
        with self.database() as repository:
            custom = repository.list_presets(actor.id, include_inactive=include_inactive)
        return [*builtin_presets(), *custom]

    def get(self, actor: Principal, preset_id: str) -> PresetView:
        builtin = builtin_preset(preset_id)
        if builtin is not None:
            return builtin
        with self.database() as repository:
            preset = repository.get_preset(actor.id, preset_id)
        if preset is None:
            raise WorkbenchError(404, "preset_not_found", "找不到预设")
        return preset

    def versions(self, actor: Principal, preset_id: str) -> list[PresetVersionView]:
        builtin = builtin_preset(preset_id)
        if builtin is not None:
            return [PresetVersionView(
                preset_id=builtin.id,
                version=builtin.current_version,
                spec=PresetSpec(
                    name=builtin.name,
                    description=builtin.description,
                    operations=builtin.operations,
                    subtitle_policy=builtin.subtitle_policy,
                    instructions=builtin.instructions,
                ),
                created_at=datetime(2026, 1, 1, tzinfo=UTC),
            )]
        with self.database() as repository:
            versions = repository.list_preset_versions(actor.id, preset_id)
        if versions is None:
            raise WorkbenchError(404, "preset_not_found", "找不到预设")
        return versions

    def create(self, actor: Principal, spec: PresetSpec) -> PresetView:
        with self.database(write=True) as repository:
            return repository.create_preset(actor.id, uuid4().hex, spec, self.clock())

    def update(self, actor: Principal, preset_id: str, command: PresetUpdate) -> PresetView:
        if builtin_preset(preset_id) is not None:
            raise WorkbenchError(409, "preset_readonly", "内置预设不能直接修改，请先复制后再修改")
        spec = PresetSpec.model_validate(command.model_dump(exclude={"expected_version"}))
        with self.database(write=True) as repository:
            return repository.update_preset(actor.id, preset_id, command.expected_version, spec, self.clock())

    def duplicate(self, actor: Principal, preset_id: str, command: PresetDuplicate) -> PresetView:
        builtin = builtin_preset(preset_id)
        if builtin is not None:
            if command.version is not None and command.version != builtin.current_version:
                raise WorkbenchError(404, "preset_version_not_found", "找不到指定的预设版本")
            spec = PresetSpec(
                name=_duplicate_name(builtin.name, command.name),
                description=builtin.description,
                operations=builtin.operations,
                subtitle_policy=builtin.subtitle_policy,
                instructions=builtin.instructions,
            )
            with self.database(write=True) as repository:
                return repository.create_preset(actor.id, uuid4().hex, spec, self.clock())
        with self.database(write=True) as repository:
            preset = repository.get_preset(actor.id, preset_id)
            if preset is None:
                raise WorkbenchError(404, "preset_not_found", "找不到预设")
            target_version = command.version if command.version is not None else preset.current_version
            resolved = repository.get_preset_version(actor.id, preset_id, target_version)
            if resolved is None:
                raise WorkbenchError(404, "preset_version_not_found", "找不到指定的预设版本")
            _, version_view = resolved
            spec = version_view.spec.model_copy(update={"name": _duplicate_name(version_view.spec.name, command.name)})
            return repository.create_preset(actor.id, uuid4().hex, spec, self.clock())

    def deactivate(self, actor: Principal, preset_id: str, command: PresetDeactivate) -> PresetView:
        if builtin_preset(preset_id) is not None:
            raise WorkbenchError(409, "preset_readonly", "内置预设不能停用")
        with self.database(write=True) as repository:
            return repository.deactivate_preset(actor.id, preset_id, command.expected_version, self.clock())

    def delete(self, actor: Principal, preset_id: str) -> None:
        if builtin_preset(preset_id) is not None:
            raise WorkbenchError(409, "preset_readonly", "内置预设不能删除")
        with self.database(write=True) as repository:
            repository.delete_preset(actor.id, preset_id)

    def export(self, actor: Principal, preset_id: str) -> PresetSpec:
        preset = self.get(actor, preset_id)
        return PresetSpec(
            format_version=1,
            name=preset.name,
            description=preset.description,
            operations=preset.operations,
            subtitle_policy=preset.subtitle_policy,
            instructions=preset.instructions,
        )

    @staticmethod
    def preview_import(actor: Principal, content: str) -> PresetImportPreview:
        if len(content.encode("utf-8")) > MAX_PRESET_IMPORT_BYTES:
            return PresetImportPreview(
                valid=False,
                errors=[PresetImportIssue(field="content", message="预设 JSON 大小不能超过 64 KiB")],
            )
        try:
            parsed = json.loads(content)
        except ValueError:
            return PresetImportPreview(
                valid=False,
                errors=[PresetImportIssue(field="content", message="不是合法的 JSON 格式")],
            )
        if not isinstance(parsed, dict):
            return PresetImportPreview(
                valid=False,
                errors=[PresetImportIssue(field="root", message="预设顶层必须是 JSON 对象")],
            )
        try:
            spec = PresetSpec.model_validate(parsed)
        except ValidationError as exc:
            return PresetImportPreview(valid=False, errors=_format_import_issues(exc))
        token = digest(["preset-import", actor.id, spec.model_dump()])
        return PresetImportPreview(valid=True, token=token, preset=spec)

    def confirm_import(self, actor: Principal, content: str, preview_token: str) -> PresetView:
        preview = self.preview_import(actor, content)
        if not preview.valid or preview.preset is None:
            raise WorkbenchError(422, "preset_import_invalid", "预设导入内容未通过校验，请检查字段后重新预览")
        if preview.token != preview_token:
            raise WorkbenchError(409, "preview_changed", "导入内容已变化，请重新预览")
        return self.create(actor, preview.preset)
