from datetime import UTC, datetime

from sqlalchemy import JSON, Boolean, CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint, Index, Text, UniqueConstraint, delete, or_, select, update
from sqlalchemy.orm import Mapped, mapped_column

from danmaku.domain.analysis import (
    AnalysisConsole, AnalysisInput, AnalysisRun, Classification, ConsoleStatus, ModelConfig, ReasoningSummary,
    REVIEWABLE_RUN_STATES,
)
from danmaku.domain.inputs import NormalizedItem, REPOST_NOTICE, Snapshot
from danmaku.domain.presets import PresetSpec, PresetVersionView, PresetView
from danmaku.domain.workbench import TaskState, TokenUsage, WorkbenchError
from danmaku.persistence.input_repository import InputRepository
from danmaku.persistence.input_rows import SnapshotRow, SourceItemRow
from danmaku.persistence.repository import Base, ProjectRow, TaskRow


class ModelConfigRow(Base):
    __tablename__ = "llm_configs"

    owner_id: Mapped[str] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    config: Mapped[dict] = mapped_column(JSON)


class ModelCredentialRow(Base):
    __tablename__ = "llm_credentials"

    owner_id: Mapped[str] = mapped_column(primary_key=True)
    endpoint: Mapped[str] = mapped_column(primary_key=True)
    reference: Mapped[str]


class ChatGPTSettingsRow(Base):
    __tablename__ = "chatgpt_settings"

    owner_id: Mapped[str] = mapped_column(primary_key=True)
    data: Mapped[dict] = mapped_column(JSON)


class AnalysisRunRow(Base):
    __tablename__ = "analysis_runs"
    __table_args__ = (
        Index("ix_analysis_project", "project_id", "id"),
        UniqueConstraint("id", "snapshot_id"),
    )

    id: Mapped[str] = mapped_column(ForeignKey("tasks.id"), primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    snapshot_id: Mapped[str] = mapped_column(ForeignKey("source_snapshots.id"))
    primary_subtitle_id: Mapped[str | None] = mapped_column("subtitle_version_id", ForeignKey("subtitle_versions.id"))
    inputs: Mapped[dict] = mapped_column(JSON)


class AnalysisBatchRow(Base):
    """Retain the historical table for existing databases and backups."""
    __tablename__ = "analysis_batches"

    run_id: Mapped[str] = mapped_column(ForeignKey("analysis_runs.id"), primary_key=True)
    index: Mapped[int] = mapped_column(primary_key=True)
    spec: Mapped[dict] = mapped_column(JSON)
    summary: Mapped[str | None]
    diagnostic: Mapped[str | None]


class AnalysisRunBatchRow(Base):
    __tablename__ = "analysis_run_batches"

    run_id: Mapped[str] = mapped_column(ForeignKey("analysis_runs.id", ondelete="CASCADE"), primary_key=True)
    batch_index: Mapped[int] = mapped_column(primary_key=True)
    status: Mapped[str]
    item_keys: Mapped[list[str]] = mapped_column(JSON)
    subtitle_start_ms: Mapped[int | None]
    subtitle_end_ms: Mapped[int | None]
    track_hints: Mapped[dict[str, str] | None] = mapped_column(JSON(none_as_null=True))
    usage: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))


class ClassificationRow(Base):
    __tablename__ = "classifications"
    __table_args__ = (
        ForeignKeyConstraint(["run_id", "snapshot_id"], ["analysis_runs.id", "analysis_runs.snapshot_id"]),
        ForeignKeyConstraint(["snapshot_id", "id"], ["source_items.snapshot_id", "source_items.source_key"]),
    )

    run_id: Mapped[str] = mapped_column(primary_key=True)
    id: Mapped[str] = mapped_column(primary_key=True)
    snapshot_id: Mapped[str]
    result: Mapped[dict] = mapped_column(JSON)


class AnalysisConsoleRow(Base):
    __tablename__ = "analysis_console_logs"

    __table_args__ = (
        Index("ix_console_run", "run_id", "id"),
        CheckConstraint(
            "status IN ('succeeded', 'failed', 'cancelled')",
            name="ck_console_status",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)

    run_id: Mapped[str] = mapped_column(
        ForeignKey("analysis_runs.id", ondelete="CASCADE")
    )

    reasoning: Mapped[str] = mapped_column(Text)
    output: Mapped[str] = mapped_column(Text)
    summaries: Mapped[list[dict] | None] = mapped_column(JSON(none_as_null=True))
    usage: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))

    model: Mapped[str]

    status: Mapped[str]

    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.now(UTC).replace(tzinfo=None),
    )


class ProcessingPresetRow(Base):
    __tablename__ = "processing_presets"
    __table_args__ = (Index("ix_presets_owner", "owner_id", "updated_at"),)

    id: Mapped[str] = mapped_column(primary_key=True)
    owner_id: Mapped[str]
    current_version: Mapped[int]
    active: Mapped[bool] = mapped_column(Boolean)
    created_at: Mapped[str]
    updated_at: Mapped[str]


class ProcessingPresetVersionRow(Base):
    __tablename__ = "processing_preset_versions"

    preset_id: Mapped[str] = mapped_column(ForeignKey("processing_presets.id", ondelete="CASCADE"), primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    spec: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[str]


class AnalysisRepository(InputRepository):
    def chatgpt_settings(self, owner_id: str) -> dict:
        row = self.session.get(ChatGPTSettingsRow, owner_id)
        return row.data if row else {}

    def save_chatgpt_settings(self, owner_id: str, data: dict) -> None:
        self.session.merge(ChatGPTSettingsRow(owner_id=owner_id, data=data))

    def model_config(self, owner_id: str, version: int | None = None) -> ModelConfig | None:
        query = select(ModelConfigRow.config).where(ModelConfigRow.owner_id == owner_id)
        if version is None:
            query = query.order_by(ModelConfigRow.version.desc()).limit(1)
        else:
            query = query.where(ModelConfigRow.version == version)
        config = self.session.scalar(query)
        return ModelConfig.model_validate(config) if config is not None else None

    def save_model_config(self, owner_id: str, config: ModelConfig) -> None:
        self.session.add(ModelConfigRow(owner_id=owner_id, version=config.version, config=config.model_dump()))

    def model_credential(self, owner_id: str, endpoint: str) -> str | None:
        row = self.session.get(ModelCredentialRow, (owner_id, endpoint))
        return row.reference if row else None

    def save_model_credential(self, owner_id: str, endpoint: str, reference: str) -> None:
        self.session.merge(ModelCredentialRow(owner_id=owner_id, endpoint=endpoint, reference=reference))

    def remove_model_credential(self, owner_id: str, endpoint: str) -> None:
        self.session.execute(delete(ModelCredentialRow).where(
            ModelCredentialRow.owner_id == owner_id, ModelCredentialRow.endpoint == endpoint,
        ))

    def add_run(self, run: AnalysisInput) -> None:
        self.session.add(AnalysisRunRow(
            id=run.id, project_id=run.project_id, snapshot_id=run.snapshot_id,
            primary_subtitle_id=run.subtitle_version_id or run.foreign_subtitle_version_id, inputs=run.model_dump(),
        ))

    def subtitle_in_use(self, project_id: str, version_id: str) -> bool:
        reference = select(AnalysisRunRow.id).where(
            AnalysisRunRow.project_id == project_id,
            or_(AnalysisRunRow.primary_subtitle_id == version_id,
                AnalysisRunRow.inputs["foreign_subtitle_version_id"].as_string() == version_id),
        )
        return bool(self.session.scalar(select(reference.exists())))

    def analysis_input(self, run_id: str) -> AnalysisInput:
        row = self.session.get(AnalysisRunRow, run_id)
        assert row is not None
        return AnalysisInput.model_validate(row.inputs)

    def _runs(self, project_id: str):
        return (select(AnalysisRunRow.inputs, TaskRow.state, SnapshotRow.summary)
                .join(TaskRow, TaskRow.id == AnalysisRunRow.id)
                .join(SnapshotRow, SnapshotRow.id == AnalysisRunRow.snapshot_id)
                .where(AnalysisRunRow.project_id == project_id))

    def run(self, project_id: str, run_id: str) -> AnalysisRun | None:
        row = self.session.execute(self._runs(project_id).where(AnalysisRunRow.id == run_id)).first()
        return self._run(*row) if row else None

    def runs(self, project_id: str, after: str = "", count: int | None = None) -> list[AnalysisRun]:
        rows = self.session.execute(self._runs(project_id).where(
            AnalysisRunRow.id > after,
        ).order_by(AnalysisRunRow.id).limit(count))
        return [self._run(*row) for row in rows]

    @staticmethod
    def _run(inputs: dict, state: TaskState, summary: dict) -> AnalysisRun:
        name = Snapshot.model_validate(summary).name
        preset = inputs.get("preset")
        if inputs.get("strategy") == "skipped":
            title = f"{name}（已跳过分析）"
        elif inputs.get("trial"):
            preset_name = preset.get("name") if isinstance(preset, dict) else None
            title = f"[试运行] {name} · {preset_name}" if preset_name else f"[试运行] {name}分析"
        elif isinstance(preset, dict) and preset.get("engine") == "generic":
            title = f"{name} · {preset['name']}"
        else:
            title = f"{name}分析"
        return AnalysisRun(**inputs, state=state, name=title)

    def reviewable_runs(self, project_id: str, before: int | None, count: int) -> list[tuple[int, AnalysisRun]]:
        query = self._runs(project_id).add_columns(TaskRow.order).where(
            TaskRow.state.in_(REVIEWABLE_RUN_STATES),
            AnalysisRunRow.inputs["trial"].as_boolean().is_not(True),
        )
        if before is not None:
            query = query.where(TaskRow.order < before)
        rows = self.session.execute(query.order_by(TaskRow.order.desc()).limit(count))
        return [(order, self._run(inputs, state, summary)) for inputs, state, summary, order in rows]

    def run_ids(self, project_id: str) -> list[str]:
        return list(self.session.scalars(select(AnalysisRunRow.id).where(
            AnalysisRunRow.project_id == project_id,
        ).order_by(AnalysisRunRow.id)))

    def reusable_runs(self, owner_id: str, content_hash: str, run_id: str | None) -> list[tuple[AnalysisInput, str]]:
        query = (select(AnalysisRunRow.inputs, ProjectRow.name)
                 .join(TaskRow, TaskRow.id == AnalysisRunRow.id)
                 .join(ProjectRow, ProjectRow.id == AnalysisRunRow.project_id)
                 .join(SnapshotRow, SnapshotRow.id == AnalysisRunRow.snapshot_id)
                 .where(ProjectRow.owner_id == owner_id, TaskRow.state == "succeeded",
                        SnapshotRow.summary["content_hash"].as_string() == content_hash,
                        AnalysisRunRow.inputs["strategy"].as_string().is_distinct_from("skipped"),
                        AnalysisRunRow.inputs["strategy"].as_string().is_distinct_from("generic_filter"),
                        AnalysisRunRow.inputs["trial"].as_boolean().is_not(True))
                 .order_by(TaskRow.order.desc()))
        if run_id is not None:
            query = query.where(AnalysisRunRow.id == run_id)
        return [(AnalysisInput.model_validate(data), name) for data, name in self.session.execute(query)]

    def classification_data(self, run_id: str) -> dict[str, dict]:
        return dict(self.session.execute(select(ClassificationRow.id, ClassificationRow.result)
                                         .where(ClassificationRow.run_id == run_id)).tuples().all())

    def copy_classifications(self, run: AnalysisInput, results: list[dict]) -> None:
        if results:
            self.session.flush()
            self.session.execute(ClassificationRow.__table__.insert(), [
                {"run_id": run.id, "snapshot_id": run.snapshot_id, "id": result["id"], "result": result}
                for result in results
            ])

    def analysis_source_items(self, snapshot_id: str) -> list[NormalizedItem]:
        item = SourceItemRow
        rows = self.session.scalars(
            select(item.normalized).where(
                item.snapshot_id == snapshot_id, item.source_key != REPOST_NOTICE.source_key,
            ).order_by(item.time_ms, item.source_key)
        )
        return [NormalizedItem.model_validate(row) for row in rows]

    def analysis_source_items_by_keys(self, snapshot_id: str, keys: list[str]) -> list[NormalizedItem]:
        if not keys:
            return []
        by_key: dict[str, NormalizedItem] = {}
        item = SourceItemRow
        for start in range(0, len(keys), 500):
            chunk = keys[start:start + 500]
            rows = self.session.execute(
                select(item.source_key, item.normalized).where(
                    item.snapshot_id == snapshot_id,
                    item.source_key.in_(chunk),
                    item.source_key != REPOST_NOTICE.source_key,
                )
            )
            for source_key, normalized in rows:
                by_key[source_key] = NormalizedItem.model_validate(normalized)
        return [by_key[key] for key in keys if key in by_key]

    def save_analysis_batches(self, run_id: str, batches: list[dict]) -> None:
        if not batches:
            return
        self.session.execute(AnalysisRunBatchRow.__table__.insert(), [
            {"run_id": run_id, **batch} for batch in batches
        ])

    def analysis_batches(self, run_id: str) -> list[dict]:
        rows = self.session.scalars(
            select(AnalysisRunBatchRow)
            .where(AnalysisRunBatchRow.run_id == run_id)
            .order_by(AnalysisRunBatchRow.batch_index)
        )
        return [
            {
                "batch_index": row.batch_index,
                "status": row.status,
                "item_keys": list(row.item_keys),
                "subtitle_start_ms": row.subtitle_start_ms,
                "subtitle_end_ms": row.subtitle_end_ms,
                "track_hints": dict(row.track_hints) if row.track_hints else None,
                "usage": TokenUsage.model_validate(row.usage) if row.usage else None,
            }
            for row in rows
        ]

    def analysis_batch(self, run_id: str, batch_index: int) -> dict | None:
        row = self.session.get(AnalysisRunBatchRow, (run_id, batch_index))
        if row is None:
            return None
        return {
            "batch_index": row.batch_index,
            "status": row.status,
            "item_keys": list(row.item_keys),
            "subtitle_start_ms": row.subtitle_start_ms,
            "subtitle_end_ms": row.subtitle_end_ms,
            "track_hints": dict(row.track_hints) if row.track_hints else None,
            "usage": TokenUsage.model_validate(row.usage) if row.usage else None,
        }

    def mark_analysis_batch_in_flight(self, run_id: str, batch_index: int) -> None:
        row = self.session.get(AnalysisRunBatchRow, (run_id, batch_index))
        if row is not None and row.status != "completed":
            row.status = "in_flight"

    def complete_analysis_batch(self, run_id: str, batch_index: int, usage: TokenUsage | None) -> None:
        row = self.session.get(AnalysisRunBatchRow, (run_id, batch_index))
        if row is not None:
            row.status = "completed"
            row.usage = usage.model_dump(mode="json") if usage is not None else None

    def classifications(self, run_id: str, after: str, count: int) -> list[Classification]:
        rows = self.session.scalars(select(ClassificationRow.result).where(
            ClassificationRow.run_id == run_id, ClassificationRow.id > after,
        ).order_by(ClassificationRow.id).limit(count))
        return [Classification.model_validate(row) for row in rows]

    def save_classifications(self, run: AnalysisInput, results: list[Classification]) -> None:
        self.copy_classifications(run, [result.model_dump() for result in results])

    def start_console(self, run_id: str, model: str) -> int:
        # If the process dies before finalization, the attempt remains recorded as failed.
        row = AnalysisConsoleRow(run_id=run_id, model=model, status="failed", reasoning="", output="")
        self.session.add(row)
        self.session.flush()
        return row.id

    def save_console(
        self, attempt_id: int, reasoning: str, output: str, status: ConsoleStatus,
        summaries: list[ReasoningSummary] | None, usage: TokenUsage | None = None,
    ) -> None:
        row = self.session.get(AnalysisConsoleRow, attempt_id)
        if row is not None:
            row.reasoning = reasoning
            row.output = output
            row.status = status
            row.summaries = [part.model_dump() for part in summaries] if summaries else None
            row.usage = usage.model_dump(mode="json") if usage is not None else None

    def latest_console(self, run_id: str) -> AnalysisConsole | None:
        query = (
            select(AnalysisConsoleRow)
            .where(AnalysisConsoleRow.run_id == run_id)
            .order_by(AnalysisConsoleRow.id.desc())
            .limit(1)
        )

        row = self.session.scalar(query)

        if row is None:
            return None
        console = AnalysisConsole.model_validate(row, from_attributes=True)
        return console.model_copy(update={"created_at": row.created_at.replace(tzinfo=UTC)})

    @staticmethod
    def _preset_view(row: ProcessingPresetRow, spec_data: dict) -> PresetView:
        spec = PresetSpec.model_validate(spec_data)
        return PresetView(
            id=row.id,
            name=spec.name,
            description=spec.description,
            builtin=False,
            active=row.active,
            current_version=row.current_version,
            engine="generic",
            operations=spec.operations,
            subtitle_policy=spec.subtitle_policy,
            instructions=spec.instructions,
            created_at=datetime.fromisoformat(row.created_at),
            updated_at=datetime.fromisoformat(row.updated_at),
        )

    def list_presets(self, owner_id: str, *, include_inactive: bool = False) -> list[PresetView]:
        query = (
            select(ProcessingPresetRow, ProcessingPresetVersionRow.spec)
            .join(
                ProcessingPresetVersionRow,
                (ProcessingPresetVersionRow.preset_id == ProcessingPresetRow.id)
                & (ProcessingPresetVersionRow.version == ProcessingPresetRow.current_version),
            )
            .where(ProcessingPresetRow.owner_id == owner_id)
        )
        if not include_inactive:
            query = query.where(ProcessingPresetRow.active.is_(True))
        query = query.order_by(ProcessingPresetRow.updated_at.desc(), ProcessingPresetRow.id.desc())
        return [self._preset_view(row, spec) for row, spec in self.session.execute(query)]

    def get_preset(self, owner_id: str, preset_id: str) -> PresetView | None:
        query = (
            select(ProcessingPresetRow, ProcessingPresetVersionRow.spec)
            .join(
                ProcessingPresetVersionRow,
                (ProcessingPresetVersionRow.preset_id == ProcessingPresetRow.id)
                & (ProcessingPresetVersionRow.version == ProcessingPresetRow.current_version),
            )
            .where(ProcessingPresetRow.id == preset_id, ProcessingPresetRow.owner_id == owner_id)
        )
        result = self.session.execute(query).one_or_none()
        return self._preset_view(*result) if result else None

    def get_preset_version(self, owner_id: str, preset_id: str, version: int) -> tuple[PresetView, PresetVersionView] | None:
        preset = self.get_preset(owner_id, preset_id)
        if preset is None:
            return None
        version_row = self.session.get(ProcessingPresetVersionRow, (preset_id, version))
        if version_row is None:
            return None
        return preset, PresetVersionView(
            preset_id=preset_id,
            version=version_row.version,
            spec=PresetSpec.model_validate(version_row.spec),
            created_at=datetime.fromisoformat(version_row.created_at),
        )

    def list_preset_versions(self, owner_id: str, preset_id: str) -> list[PresetVersionView] | None:
        owner = self.session.scalar(
            select(ProcessingPresetRow.id).where(
                ProcessingPresetRow.id == preset_id, ProcessingPresetRow.owner_id == owner_id,
            )
        )
        if owner is None:
            return None
        rows = self.session.scalars(
            select(ProcessingPresetVersionRow)
            .where(ProcessingPresetVersionRow.preset_id == preset_id)
            .order_by(ProcessingPresetVersionRow.version.desc())
        )
        return [
            PresetVersionView(
                preset_id=row.preset_id,
                version=row.version,
                spec=PresetSpec.model_validate(row.spec),
                created_at=datetime.fromisoformat(row.created_at),
            )
            for row in rows
        ]

    def create_preset(self, owner_id: str, preset_id: str, spec: PresetSpec, now: datetime) -> PresetView:
        ts = now.astimezone(UTC).isoformat()
        row = ProcessingPresetRow(
            id=preset_id, owner_id=owner_id, current_version=1, active=True, created_at=ts, updated_at=ts,
        )
        version_row = ProcessingPresetVersionRow(
            preset_id=preset_id, version=1, spec=spec.model_dump(), created_at=ts,
        )
        self.session.add(row)
        self.session.flush()
        self.session.add(version_row)
        self.session.flush()
        return self._preset_view(row, version_row.spec)

    def update_preset(
        self, owner_id: str, preset_id: str, expected_version: int, spec: PresetSpec, now: datetime,
    ) -> PresetView:
        current = self.get_preset(owner_id, preset_id)
        if current is None:
            raise WorkbenchError(404, "preset_not_found", "找不到预设")
        if not current.active:
            raise WorkbenchError(409, "preset_inactive", "预设已停用，无法继续修改")
        if current.current_version != expected_version:
            raise WorkbenchError(409, "version_conflict", "预设版本已更新，请刷新后重试")
        if (
            current.name == spec.name
            and current.description == spec.description
            and current.operations == spec.operations
            and current.subtitle_policy == spec.subtitle_policy
            and current.instructions == spec.instructions
        ):
            return current
        ts = now.astimezone(UTC).isoformat()
        next_version = expected_version + 1
        result = self.session.execute(
            update(ProcessingPresetRow)
            .where(
                ProcessingPresetRow.id == preset_id,
                ProcessingPresetRow.owner_id == owner_id,
                ProcessingPresetRow.current_version == expected_version,
                ProcessingPresetRow.active.is_(True),
            )
            .values(current_version=next_version, updated_at=ts)
        )
        if result.rowcount != 1:
            row = self.session.scalar(
                select(ProcessingPresetRow).where(
                    ProcessingPresetRow.id == preset_id, ProcessingPresetRow.owner_id == owner_id,
                )
            )
            if row is None:
                raise WorkbenchError(404, "preset_not_found", "找不到预设")
            if not row.active:
                raise WorkbenchError(409, "preset_inactive", "预设已停用，无法继续修改")
            raise WorkbenchError(409, "version_conflict", "预设版本已更新，请刷新后重试")
        self.session.add(ProcessingPresetVersionRow(
            preset_id=preset_id, version=next_version, spec=spec.model_dump(), created_at=ts,
        ))
        self.session.flush()
        view = self.get_preset(owner_id, preset_id)
        assert view is not None
        return view

    def delete_preset(self, owner_id: str, preset_id: str) -> None:
        result = self.session.execute(
            delete(ProcessingPresetRow).where(
                ProcessingPresetRow.id == preset_id,
                ProcessingPresetRow.owner_id == owner_id,
            )
        )
        if result.rowcount != 1:
            raise WorkbenchError(404, "preset_not_found", "找不到预设")

    def deactivate_preset(self, owner_id: str, preset_id: str, expected_version: int, now: datetime) -> PresetView:
        ts = now.astimezone(UTC).isoformat()
        result = self.session.execute(
            update(ProcessingPresetRow)
            .where(
                ProcessingPresetRow.id == preset_id,
                ProcessingPresetRow.owner_id == owner_id,
                ProcessingPresetRow.current_version == expected_version,
                ProcessingPresetRow.active.is_(True),
            )
            .values(active=False, updated_at=ts)
        )
        if result.rowcount != 1:
            existing = self.get_preset(owner_id, preset_id)
            if existing is None:
                raise WorkbenchError(404, "preset_not_found", "找不到预设")
            if not existing.active and existing.current_version == expected_version:
                return existing
            raise WorkbenchError(409, "version_conflict", "预设版本已更新，请刷新后重试")
        view = self.get_preset(owner_id, preset_id)
        assert view is not None
        return view

    def delete_preset(self, owner_id: str, preset_id: str) -> None:
        result = self.session.execute(
            delete(ProcessingPresetRow).where(
                ProcessingPresetRow.id == preset_id,
                ProcessingPresetRow.owner_id == owner_id,
            )
        )
        if result.rowcount != 1:
            raise WorkbenchError(404, "preset_not_found", "找不到预设")
