from datetime import UTC, datetime

from sqlalchemy import JSON, CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint, Index, Text, UniqueConstraint, delete, or_, select
from sqlalchemy.orm import Mapped, mapped_column

from danmaku.domain.analysis import (
    AnalysisConsole, AnalysisInput, AnalysisRun, Classification, ConsoleStatus, ModelConfig, ReasoningSummary,
    REVIEWABLE_RUN_STATES,
)
from danmaku.domain.inputs import NormalizedItem, REPOST_NOTICE, Snapshot
from danmaku.domain.workbench import TaskState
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

    model: Mapped[str]

    status: Mapped[str]

    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.now(UTC).replace(tzinfo=None),
    )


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
            primary_subtitle_id=run.subtitle_version_id or run.japanese_subtitle_version_id, inputs=run.model_dump(),
        ))

    def subtitle_in_use(self, project_id: str, version_id: str) -> bool:
        reference = select(AnalysisRunRow.id).where(
            AnalysisRunRow.project_id == project_id,
            or_(AnalysisRunRow.primary_subtitle_id == version_id,
                AnalysisRunRow.inputs["japanese_subtitle_version_id"].as_string() == version_id),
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
        title = f"{name}（已跳过分析）" if inputs.get("strategy") == "skipped" else f"{name}分析"
        return AnalysisRun(**inputs, state=state, name=title)

    def reviewable_runs(self, project_id: str, before: int | None, count: int) -> list[tuple[int, AnalysisRun]]:
        query = self._runs(project_id).add_columns(TaskRow.order).where(TaskRow.state.in_(REVIEWABLE_RUN_STATES))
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
                        AnalysisRunRow.inputs["strategy"].as_string().is_distinct_from("skipped"))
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
        summaries: list[ReasoningSummary] | None,
    ) -> None:
        row = self.session.get(AnalysisConsoleRow, attempt_id)
        if row is not None:
            row.reasoning = reasoning
            row.output = output
            row.status = status
            row.summaries = [part.model_dump() for part in summaries] if summaries else None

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
