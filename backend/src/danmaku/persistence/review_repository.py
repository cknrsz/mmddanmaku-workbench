from datetime import datetime

from sqlalchemy import JSON, delete, false, ForeignKey, ForeignKeyConstraint, and_, func, literal, or_, select, tuple_
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Mapped, mapped_column

from danmaku.domain.analysis import AnalysisRun, Classification, REVIEWABLE_RUN_STATES
from danmaku.domain.inputs import NormalizedItem, REPOST_NOTICE, Snapshot
from danmaku.domain.review import ReviewFilter, ReviewedItem
from danmaku.domain.workbench import WorkbenchError
from danmaku.persistence.analysis_repository import AnalysisRepository, AnalysisRunRow, ClassificationRow
from danmaku.persistence.input_rows import SnapshotRow, SourceItemRow, WorkflowRow
from danmaku.persistence.repository import Base, TaskRow


class ReviewSelectionRow(Base):
    __tablename__ = "review_selections"
    __table_args__ = (
        ForeignKeyConstraint(["run_id", "snapshot_id"], ["analysis_runs.id", "analysis_runs.snapshot_id"]),
        ForeignKeyConstraint(["snapshot_id", "item_id"], ["source_items.snapshot_id", "source_items.source_key"]),
    )

    run_id: Mapped[str] = mapped_column(primary_key=True)
    item_id: Mapped[str] = mapped_column(primary_key=True)
    snapshot_id: Mapped[str]
    selected: Mapped[bool]
    actor_id: Mapped[str]
    changed_at: Mapped[str]


class ReviewOffsetRow(Base):
    __tablename__ = "review_offsets"
    __table_args__ = (
        ForeignKeyConstraint(["run_id", "snapshot_id"], ["analysis_runs.id", "analysis_runs.snapshot_id"],
                             ondelete="CASCADE"),
        ForeignKeyConstraint(["snapshot_id", "item_id"], ["source_items.snapshot_id", "source_items.source_key"]),
    )

    run_id: Mapped[str] = mapped_column(primary_key=True)
    item_id: Mapped[str] = mapped_column(primary_key=True)
    snapshot_id: Mapped[str]
    offset_ms: Mapped[int]


class ReviewTextRow(Base):
    __tablename__ = "review_texts"
    __table_args__ = (
        ForeignKeyConstraint(["run_id", "snapshot_id"], ["analysis_runs.id", "analysis_runs.snapshot_id"],
                             ondelete="CASCADE"),
        ForeignKeyConstraint(["snapshot_id", "item_id"], ["source_items.snapshot_id", "source_items.source_key"]),
    )

    run_id: Mapped[str] = mapped_column(primary_key=True)
    item_id: Mapped[str] = mapped_column(primary_key=True)
    snapshot_id: Mapped[str]
    text: Mapped[str]


class BulkReceiptRow(Base):
    __tablename__ = "review_bulk_receipts"

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True)
    key: Mapped[str] = mapped_column(primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("analysis_runs.id", ondelete="CASCADE"))
    digest: Mapped[str]
    result: Mapped[dict] = mapped_column(JSON)


class ReviewRepository(AnalysisRepository):
    def projects_with_current_review(self, project_ids: list[str]) -> set[str]:
        run_id = WorkflowRow.data["review"]["run_id"].as_string()
        query = select(WorkflowRow.project_id).join(
            AnalysisRunRow, and_(AnalysisRunRow.id == run_id, AnalysisRunRow.project_id == WorkflowRow.project_id),
        ).join(
            TaskRow, TaskRow.id == AnalysisRunRow.id,
        ).join(
            SnapshotRow, SnapshotRow.id == AnalysisRunRow.snapshot_id,
        ).where(
            WorkflowRow.project_id.in_(project_ids),
            TaskRow.state.in_(REVIEWABLE_RUN_STATES),
        )
        return set(self.session.scalars(query))

    def _manual_choice(self, run: AnalysisRun):
        return (select(ReviewSelectionRow.selected)
                .where(ReviewSelectionRow.run_id == run.id, ReviewSelectionRow.item_id == SourceItemRow.source_key)
                .scalar_subquery())

    def _review_query(self, run: AnalysisRun, *columns):
        return (select(*columns).select_from(SourceItemRow)
                .outerjoin(ClassificationRow, and_(ClassificationRow.run_id == run.id,
                                                   ClassificationRow.id == SourceItemRow.source_key))
                .where(SourceItemRow.snapshot_id == run.snapshot_id))

    def _suggestion(self):
        result = ClassificationRow.result
        is_generic = result["result_kind"].as_string() == "generic_filter"
        legacy = and_(
            result["category"].as_string() == "other",
            result["diagnostic"].as_string().is_(None),
            # Preserve the default selection encoded by historic results.
            func.coalesce(result["harm_assessment"]["status"].as_string() == "unflagged", True),
        )
        generic = result["decision"].as_string() == "keep"
        return or_(
            and_(is_generic, generic),
            and_(result["result_kind"].as_string().is_distinct_from("generic_filter"), legacy),
        )

    def _selected(self, run: AnalysisRun):
        default = True if run.strategy == "skipped" else or_(
            SourceItemRow.source_key == REPOST_NOTICE.source_key,
            self._suggestion(),
        )
        return func.coalesce(
            self._manual_choice(run),
            default,
            False,
        )

    def review_selected_count(self, run: AnalysisRun) -> int:
        return self.session.scalar(self._review_query(run, func.count()).where(self._selected(run))) or 0

    def review_has_needs_review(self, run: AnalysisRun) -> bool:
        statement = self._review_query(run, SourceItemRow.source_key)
        statement = self._filter_review(statement, run, ReviewFilter(category="needs_review"))
        return self.session.scalar(statement.limit(1)) is not None

    def _filter_review(self, statement, run: AnalysisRun, filters: ReviewFilter):
        result = ClassificationRow.result
        diagnostic = result["diagnostic"].as_string()
        if filters.category == "needs_review":
            statement = statement.where(or_(diagnostic == "needs_review", result["decision"].as_string() == "review"))
        elif filters.category is not None:
            statement = statement.where(
                result["category"].as_string() == filters.category,
                diagnostic.is_distinct_from("needs_review"),
            )
        if filters.decision is not None:
            statement = statement.where(result["decision"].as_string() == filters.decision)
        if filters.selected is not None:
            statement = statement.where(self._selected(run) == filters.selected)
        item = SourceItemRow
        if filters.match_none:
            return statement.where(false())
        if filters.colors:
            color = item.normalized["color_rgb"].as_integer()
            statement = statement.where(func.coalesce(color, -1).in_(filters.colors))
        if filters.modes:
            statement = statement.where(item.normalized["mode"].as_integer().in_(filters.modes))
        if filters.sources:
            snapshot = self.snapshot(run.project_id, run.snapshot_id)
            matching = [func.instr(item.source_key, prefix) == 1 for prefix, name in snapshot.origins.items()
                        if name in filters.sources]
            statement = statement.where(item.source_key != REPOST_NOTICE.source_key, or_(false(), *matching))
        if filters.start_ms is not None:
            statement = statement.where(item.time_ms + self._offset(run) >= filters.start_ms)
        if filters.end_ms is not None:
            statement = statement.where(item.time_ms + self._offset(run) <= filters.end_ms)
        for key in ("font_size", "mode", "color_rgb"):
            value = getattr(filters, key)
            if value is not None:
                field = item.normalized[key].as_integer()
                statement = statement.where(field.is_(None) if value == -1 else field == value)
        if filters.q:
            statement = statement.where(func.instr(func.lower(self._text(run)), func.lower(filters.q)) > 0)
        return statement

    def _offset(self, run: AnalysisRun):
        value = select(ReviewOffsetRow.offset_ms).where(
            ReviewOffsetRow.run_id == run.id, ReviewOffsetRow.item_id == SourceItemRow.source_key,
        ).scalar_subquery()
        return func.coalesce(value, 0)

    def _text(self, run: AnalysisRun):
        override = select(ReviewTextRow.text).where(
            ReviewTextRow.run_id == run.id, ReviewTextRow.item_id == SourceItemRow.source_key,
        ).scalar_subquery()
        return func.coalesce(override, SourceItemRow.normalized["text"].as_string())

    def save_review_text(self, run: AnalysisRun, item_id: str, text: str | None) -> bool:
        item = self.session.get(SourceItemRow, (run.snapshot_id, item_id))
        if item is None:
            raise WorkbenchError(404, "not_found", "审核条目不存在")
        override = self.session.get(ReviewTextRow, (run.id, item_id))
        original = item.normalized["text"]
        if text is None:
            text = original
        if (override.text if override else original) == text:
            return False
        if text == original:
            self.session.delete(override)
        elif override is None:
            self.session.add(ReviewTextRow(run_id=run.id, item_id=item_id, snapshot_id=run.snapshot_id, text=text))
        else:
            override.text = text
        self._invalidate_confirmation(run)
        return True

    def bulk_receipt(self, project_id: str, key: str) -> tuple[str, dict] | None:
        row = self.session.get(BulkReceiptRow, (project_id, key))
        return (row.digest, row.result) if row else None

    def commit_bulk_text(self, run: AnalysisRun, key: str, digest: str, result: dict,
                         changes: dict[str, str | None]) -> None:
        if changes:
            self._invalidate_confirmation(run)
            restore = [key for key, text in changes.items() if text is None]
            for start in range(0, len(restore), 500):
                self.session.execute(delete(ReviewTextRow).where(ReviewTextRow.run_id == run.id,
                                      ReviewTextRow.item_id.in_(restore[start:start + 500])))
            updates = [dict(run_id=run.id, snapshot_id=run.snapshot_id, item_id=item_id, text=text)
                       for item_id, text in changes.items() if text is not None]
            if updates:
                stmt = insert(ReviewTextRow.__table__)
                self.session.execute(stmt.on_conflict_do_update(index_elements=["run_id", "item_id"],
                                                                set_={"text": stmt.excluded.text}), updates)
        self.session.add(BulkReceiptRow(project_id=run.project_id, run_id=run.id, key=key, digest=digest, result=result))

    def reviewed_items(self, run: AnalysisRun, snapshot: Snapshot, filters: ReviewFilter) -> list[ReviewedItem]:
        item = SourceItemRow
        query = self._review_query(run, item.normalized, self._offset(run), self._text(run), self._selected(run))
        rows = self.session.execute(self._filter_review(query, run, filters).order_by(item.time_ms, item.source_key))
        return [
            ReviewedItem(original=NormalizedItem.model_validate(data), text=text, offset_ms=offset,
                         selected=bool(selected), source=snapshot.item_origin(data["source_key"]))
            for data, offset, text, selected in rows
        ]

    def selected_items(self, run: AnalysisRun) -> list[tuple[NormalizedItem, int]]:
        snapshot = self.snapshot(run.project_id, run.snapshot_id)
        assert snapshot is not None
        return [(row.effective, row.offset_ms)
                for row in self.reviewed_items(run, snapshot, ReviewFilter(selected=True))]

    def save_review_offset(
        self, run: AnalysisRun, item_id: str, offset_ms: int, apply_to_following: bool,
    ) -> int:
        item = SourceItemRow
        anchor = self.session.get(item, (run.snapshot_id, item_id))
        if anchor is None:
            raise WorkbenchError(404, "not_found", "审核条目不存在")
        scope = item.source_key == item_id
        if apply_to_following:
            scope = tuple_(item.time_ms, item.source_key) >= (anchor.time_ms, item_id)
        changed = select(literal(run.id), item.source_key, item.snapshot_id, literal(offset_ms)).where(
            item.snapshot_id == run.snapshot_id, scope, self._offset(run) != offset_ms,
        )
        statement = insert(ReviewOffsetRow).from_select(
            ["run_id", "item_id", "snapshot_id", "offset_ms"], changed,
        ).on_conflict_do_update(
            index_elements=[ReviewOffsetRow.run_id, ReviewOffsetRow.item_id], set_={"offset_ms": offset_ms},
        )
        count = self.session.execute(statement).rowcount
        if count:
            self._invalidate_confirmation(run)
        return count

    def review_items(
        self, run: AnalysisRun, filters: ReviewFilter, after: tuple[int, str] | None, count: int,
    ) -> list[tuple[NormalizedItem, Classification | None, bool, bool, int, bool]]:
        item = SourceItemRow
        result = ClassificationRow.result
        text = self._text(run)
        statement = self._review_query(run, item.normalized, result, self._selected(run),
                                       self._manual_choice(run).is_not(None), self._offset(run), text)
        statement = self._filter_review(statement, run, filters)
        if after is not None:
            time_ms, key = after
            statement = statement.where(or_(item.time_ms > time_ms,
                                           and_(item.time_ms == time_ms, item.source_key > key)))

        return [
            (NormalizedItem.model_validate({**data, "text": content}),
             Classification.model_validate(result) if result else None,
             bool(selected), manual, offset_ms, content != data["text"])
            for data, result, selected, manual, offset_ms, content in self.session.execute(
                statement.order_by(item.time_ms, item.source_key).limit(count)
            )
        ]

    def review_choices(self, run: AnalysisRun, item_ids: set[str]) -> dict[str, bool | None]:
        rows = self.session.execute(
            select(SourceItemRow.source_key, self._manual_choice(run)).where(
                SourceItemRow.snapshot_id == run.snapshot_id, SourceItemRow.source_key.in_(item_ids),
            )
        )
        return dict(rows.tuples().all())

    def _invalidate_confirmation(self, run: AnalysisRun) -> None:
        row = self.session.get(WorkflowRow, run.project_id)
        if row is None:
            return
        review = row.data.get("review")
        if isinstance(review, dict) and review.get("run_id") == run.id:
            row.data = {**row.data, "review": None}

    def save_review_choices(
        self, run: AnalysisRun, item_ids: list[str], selected: bool,
        actor_id: str, changed_at: datetime,
    ) -> None:
        if not item_ids:
            return
        rows = [
            dict(run_id=run.id, item_id=item_id, snapshot_id=run.snapshot_id, selected=selected,
                 actor_id=actor_id, changed_at=changed_at.isoformat())
            for item_id in item_ids
        ]
        statement = insert(ReviewSelectionRow).values(rows)
        self.session.execute(statement.on_conflict_do_update(
            index_elements=["run_id", "item_id"],
            set_={"selected": statement.excluded.selected, "actor_id": statement.excluded.actor_id,
                  "changed_at": statement.excluded.changed_at},
        ))
        self._invalidate_confirmation(run)

    def append_bulk_review(
        self, run: AnalysisRun, filters: ReviewFilter, selected: bool,
        actor_id: str, changed_at: datetime,
    ) -> int:
        query = self._review_query(
            run, literal(run.id), SourceItemRow.source_key, literal(run.snapshot_id), literal(selected),
            literal(actor_id), literal(changed_at.isoformat()),
        )
        matching = self._filter_review(query, run, filters).where(
            self._manual_choice(run).is_distinct_from(selected),
        )
        selected_table = insert(ReviewSelectionRow)
        statement = selected_table.from_select(
            ["run_id", "item_id", "snapshot_id", "selected", "actor_id", "changed_at"], matching,
        ).on_conflict_do_update(
            index_elements=["run_id", "item_id"],
            set_={"selected": selected_table.excluded.selected,
                  "actor_id": selected_table.excluded.actor_id,
                  "changed_at": selected_table.excluded.changed_at},
        )
        count = self.session.execute(statement).rowcount
        if count:
            self._invalidate_confirmation(run)
        return count

    def clear_review_choices(self, run: AnalysisRun) -> int:
        count = self.session.execute(delete(ReviewSelectionRow).where(
            ReviewSelectionRow.run_id == run.id,
        )).rowcount
        if count:
            self._invalidate_confirmation(run)
        return count
