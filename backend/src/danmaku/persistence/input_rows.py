from sqlalchemy import JSON, ForeignKey, Index, func, select, type_coerce
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column, object_session

from danmaku.persistence.repository import Base


class ProjectPartsRow(Base):
    __tablename__ = "project_parts"

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), primary_key=True)
    parts: Mapped[dict] = mapped_column(JSON)


class WorkflowRow(Base):
    __tablename__ = "project_workflows"

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True)
    data: Mapped[dict] = mapped_column(JSON)


class ImportRequestRow(Base):
    __tablename__ = "import_requests"

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True)
    key: Mapped[str] = mapped_column(primary_key=True)
    digest: Mapped[str]
    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), index=True)
    reused: Mapped[bool]


class ImportChunkRow(Base):
    __tablename__ = "import_chunks"

    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), primary_key=True)
    start: Mapped[int] = mapped_column(primary_key=True)
    items: Mapped[list] = mapped_column(JSON)


class SnapshotRow(Base):
    __tablename__ = "source_snapshots"

    id: Mapped[str] = mapped_column(ForeignKey("tasks.id"), primary_key=True)
    summary: Mapped[dict] = mapped_column(JSON)


class SourcePayloadRow(Base):
    __tablename__ = "source_item_payloads"

    id: Mapped[str] = mapped_column(primary_key=True)
    raw_hash: Mapped[bytes]
    analysis_hash: Mapped[str]
    raw: Mapped[dict] = mapped_column(JSON)
    normalized: Mapped[dict] = mapped_column(JSON)


class SourceItemRow(Base):
    __tablename__ = "source_items"
    __table_args__ = (Index("ix_source_items_time", "snapshot_id", "time_ms", "source_key"),)

    snapshot_id: Mapped[str] = mapped_column(ForeignKey("source_snapshots.id"), primary_key=True)
    source_key: Mapped[str] = mapped_column(primary_key=True)
    time_ms: Mapped[int]
    payload_id: Mapped[str] = mapped_column(ForeignKey("source_item_payloads.id"), index=True)
    delivery_key: Mapped[str | None]

    @hybrid_property
    def normalized(self):
        payload = object_session(self).get(SourcePayloadRow, self.payload_id)
        return {**payload.normalized, "source_key": self.source_key, "delivery_key": self.delivery_key}

    @normalized.inplace.expression
    @classmethod
    def _normalized_expression(cls):
        payload = select(SourcePayloadRow.normalized).where(
            SourcePayloadRow.id == cls.payload_id,
        ).correlate_except(SourcePayloadRow).scalar_subquery()
        return type_coerce(func.json_set(
            payload, "$.source_key", cls.source_key, "$.delivery_key", cls.delivery_key,
        ), JSON)


class SourcePullRow(Base):
    __tablename__ = "source_pulls"
    __table_args__ = (
        Index("ix_source_pulls_owner_cid", "owner_id", "cid", "order"),
        {"sqlite_autoincrement": True},
    )

    order: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id"), unique=True)
    snapshot_id: Mapped[str] = mapped_column(ForeignKey("source_snapshots.id"), index=True)
    owner_id: Mapped[str]
    cid: Mapped[str]
    completed_at: Mapped[str | None]
    previous_task_id: Mapped[str | None]
    previous_completed_at: Mapped[str | None]
    unchanged: Mapped[bool]
    capture: Mapped[dict] = mapped_column(JSON)
    changes: Mapped[dict | None] = mapped_column(JSON)


class SubtitleRow(Base):
    __tablename__ = "subtitle_versions"
    __table_args__ = (Index("ix_subtitles_project", "project_id", "id"),)

    id: Mapped[str] = mapped_column(primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    summary: Mapped[dict] = mapped_column(JSON)
    original: Mapped[bytes]


class CueRow(Base):
    __tablename__ = "subtitle_cues"

    version_id: Mapped[str] = mapped_column(ForeignKey("subtitle_versions.id"), primary_key=True)
    order: Mapped[int] = mapped_column(primary_key=True)
    cue: Mapped[dict] = mapped_column(JSON)
