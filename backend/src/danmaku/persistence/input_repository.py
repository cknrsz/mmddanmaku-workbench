from collections import defaultdict
from datetime import datetime
from hashlib import sha256
from itertools import batched
from json import dumps

from sqlalchemy import delete, func, literal, select, tuple_, union_all
from sqlalchemy.dialects.sqlite import insert

from danmaku.domain.inputs import (
    Cue, NormalizedItem, ProjectParts, PullStatus, REPOST_NOTICE, Snapshot, SnapshotItem, SourceItem,
    SubtitleVersion, Workflow,
)
from danmaku.persistence.input_rows import (
    CueRow, ImportChunkRow, ImportRequestRow, ProjectPartsRow, SnapshotRow, SourceItemRow, SourcePayloadRow, SourcePullRow, SubtitleRow, WorkflowRow,
)
from danmaku.persistence.repository import SqliteRepository, TaskRow


def _content_hash(value: object) -> str:
    return sha256(dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def source_item_data(snapshot_id: str, raw: dict, normalized: dict) -> tuple[dict, dict]:
    content = {key: value for key, value in normalized.items() if key not in {"source_key", "delivery_key"}}
    analysis_input = {key: value for key, value in content.items() if key != "diagnostic"}
    payload = {"id": _content_hash([raw, content]), "raw_hash": bytes.fromhex(_content_hash(raw)),
               "analysis_hash": _content_hash(analysis_input),
               "raw": raw, "normalized": content}
    item = {"snapshot_id": snapshot_id, "source_key": normalized["source_key"], "time_ms": normalized["time_ms"],
            "payload_id": payload["id"], "delivery_key": normalized.get("delivery_key")}
    return payload, item


def _pull_delta(previous: list[tuple[str, bytes]], current: list[tuple[str, bytes]]) -> dict[str, list[str]]:
    def by_identity(items: list[tuple[str, bytes]]):
        groups = defaultdict(list)
        for key, payload in items:
            identity = ("id", key) if key.startswith("id:") else ("anonymous", payload)
            groups[identity].append((key, payload))
        return groups

    before, after = by_identity(previous), by_identity(current)
    changes = {"added": [], "modified": [], "removed": []}
    for identity in before.keys() | after.keys():
        old, new = before.get(identity, []), after.get(identity, [])
        paired = min(len(old), len(new))
        changes["added"].extend(key for key, _ in new[paired:])
        changes["removed"].extend(key for key, _ in old[paired:])
        changes["modified"].extend(key for (_, old_payload), (key, new_payload) in zip(old, new)
                                   if old_payload != new_payload)
    return {kind: sorted(keys) for kind, keys in changes.items()}


def _snapshot_coverage(snapshot: Snapshot) -> tuple[str, int, int, int, int | None]:
    return (snapshot.range_kind, snapshot.segment_count, snapshot.completed_segments,
            snapshot.covered_until_ms, snapshot.part.duration_ms)


class InputRepository(SqliteRepository):
    def save_video_parts(self, project_id: str, parts: ProjectParts) -> None:
        self.session.flush()
        self.session.merge(ProjectPartsRow(project_id=project_id, parts=parts.model_dump()))

    def video_parts(self, project_id: str) -> ProjectParts | None:
        row = self.session.get(ProjectPartsRow, project_id)
        return ProjectParts.model_validate(row.parts) if row else None

    def _snapshots(self, project_id: str):
        return (select(SnapshotRow).join(TaskRow, TaskRow.id == SnapshotRow.id)
                .where(TaskRow.project_id == project_id))

    def snapshots(self, project_id: str) -> list[Snapshot]:
        rows = self.session.scalars(self._snapshots(project_id).order_by(TaskRow.order.desc()))
        snapshots = [Snapshot.model_validate(row.summary) for row in rows]
        pulls = self.session.execute(select(
            SourcePullRow.snapshot_id, SourcePullRow.task_id, SourcePullRow.completed_at,
            SourcePullRow.previous_completed_at, SourcePullRow.unchanged,
        ).join(TaskRow, TaskRow.id == SourcePullRow.task_id).where(TaskRow.project_id == project_id)
          .order_by(SourcePullRow.order.desc())).mappings()
        latest = {}
        for pull in pulls:
            latest.setdefault(pull.snapshot_id, pull)
        for snapshot in snapshots:
            if pull := latest.get(snapshot.id):
                snapshot.last_pull = PullStatus.model_validate(pull)
        return snapshots

    def import_request(self, project_id: str, key: str) -> tuple[str, str, bool] | None:
        row = self.session.get(ImportRequestRow, (project_id, key))
        return (row.digest, row.task_id, row.reused) if row else None

    def remember_import(self, project_id: str, key: str, digest: str, task_id: str, reused: bool) -> None:
        self.session.add(ImportRequestRow(project_id=project_id, key=key, digest=digest,
                                          task_id=task_id, reused=reused))

    def stage_derived(self, task_id: str, start: int, items: list[NormalizedItem]) -> None:
        self.session.add(ImportChunkRow(task_id=task_id, start=start, items=[i.model_dump() for i in items]))

    def take_derived(self, task_id: str, start: int) -> list[NormalizedItem]:
        return [NormalizedItem.model_validate(i) for i in self._take_chunk(task_id, start)]

    def stage_items(self, task_id: str, start: int, items: list[SourceItem]) -> None:
        self.session.add(ImportChunkRow(task_id=task_id, start=start, items=[i.model_dump() for i in items]))

    def take_items(self, task_id: str, start: int) -> list[SourceItem]:
        return [SourceItem.model_validate(i) for i in self._take_chunk(task_id, start)]

    def _take_chunk(self, task_id: str, start: int) -> list[dict]:
        chunk = self.session.get(ImportChunkRow, (task_id, start))
        if chunk is None:
            raise ValueError("Missing import chunk")
        self.session.delete(chunk)
        return chunk.items

    def overlapping_imports(self, ids: list[str], hashes: set[bytes]) -> set[str]:
        matches = set()
        for batch in batched(ids, 500):
            rows = select(SourceItemRow.snapshot_id, SourcePayloadRow.raw_hash).join(
                SourcePayloadRow, SourceItemRow.payload_id == SourcePayloadRow.id,
            ).where(SourceItemRow.snapshot_id.in_(batch))
            matches.update(sid for sid, value in self.session.execute(rows) if value in hashes)
            # Unprocessed rows must participate too, including while a task is paused.
            pending = select(ImportChunkRow.task_id, ImportChunkRow.items).where(ImportChunkRow.task_id.in_(batch))
            for sid, items in self.session.execute(pending):
                if sid not in matches and any(bytes.fromhex(_content_hash(i)) in hashes for i in items):
                    matches.add(sid)
        return matches

    def next_snapshot_sequence(self, project_id: str) -> int:
        maximum = self.session.scalar(self._snapshots(project_id).with_only_columns(
            func.max(SnapshotRow.summary["sequence"].as_integer()),
        ))
        return (maximum or 0) + 1

    def snapshot(self, project_id: str, snapshot_id: str) -> Snapshot | None:
        query = self._snapshots(project_id)
        row = self.session.scalar(query.where(SnapshotRow.id == snapshot_id))
        if row is None:
            alias = select(SourcePullRow.snapshot_id).where(SourcePullRow.task_id == snapshot_id).scalar_subquery()
            row = self.session.scalar(query.where(SnapshotRow.id == alias))
        return Snapshot.model_validate(row.summary) if row else None

    def save_snapshot(self, snapshot: Snapshot) -> None:
        summary = snapshot.model_dump(exclude={"name", "last_pull"})
        if snapshot.content_hash is not None:
            summary["content_hash"] = snapshot.content_hash
        if snapshot.merged_name is not None:
            summary["merged_name"] = snapshot.merged_name
        if snapshot.origin_names:
            summary["origin_names"] = snapshot.origin_names
        if snapshot.member_parts:
            summary["member_parts"] = {member: part.model_dump() for member, part in snapshot.member_parts.items()}
        row = self.session.get(SnapshotRow, snapshot.id)
        if row:
            row.summary = summary
        else:
            self.session.add(SnapshotRow(id=snapshot.id, summary=summary))
        self.session.flush()

    def preserve_merge_member_parts(self, project_id: str, member_id: str) -> None:
        members = func.json_each(SnapshotRow.summary, "$.members").table_valued("value")
        references_member = select(1).select_from(members).where(members.c.value == member_id)
        rows = self.session.scalars(self._snapshots(project_id).where(references_member.exists()))
        legacy = [Snapshot.model_validate(row.summary) for row in rows if member_id not in row.summary.get("member_parts", {})]
        if not legacy:
            return
        parts_by_id = {snapshot.id: snapshot.part for snapshot in self.snapshots(project_id)}
        for snapshot in legacy:
            available = parts_by_id | snapshot.member_parts
            snapshot.member_parts = {member: available[member] for member in snapshot.members if member in available}
            self.save_snapshot(snapshot)

    def _visible_snapshot_items(self, snapshot_id: str):
        return (SourceItemRow.snapshot_id == snapshot_id, SourceItemRow.source_key != REPOST_NOTICE.source_key)

    def snapshot_item_count(self, snapshot_id: str) -> int:
        return self.session.scalar(select(func.count()).where(*self._visible_snapshot_items(snapshot_id)))

    def snapshot_items(
        self, snapshot_id: str, after: tuple[int, str] | None, limit: int, *, offset: int = 0,
    ) -> list[SnapshotItem]:
        item = SourceItemRow
        query = select(item.normalized).where(*self._visible_snapshot_items(snapshot_id))
        if after is not None:
            query = query.where(tuple_(item.time_ms, item.source_key) > after)
        rows = self.session.scalars(query.order_by(item.time_ms, item.source_key).limit(limit).offset(offset))
        return [SnapshotItem(id=row["source_key"], **row) for row in rows]

    def snapshot_preview_items(
        self, snapshot_ids: list[str], limit: int, *, offset: int = 0,
    ) -> list[tuple[str, str, SnapshotItem]]:
        item = SourceItemRow
        parts = [
            select(
                (literal(f"{snapshot_id}:") + item.source_key).label("preview_key"),
                item.snapshot_id.label("snapshot_id"), item.time_ms, item.normalized.label("normalized"),
            ).where(*self._visible_snapshot_items(snapshot_id))
            for snapshot_id in snapshot_ids
        ]
        preview = union_all(*parts).subquery()
        rows = self.session.execute(
            select(preview.c.preview_key, preview.c.snapshot_id, preview.c.normalized)
            .order_by(preview.c.time_ms, preview.c.preview_key).limit(limit).offset(offset)
        ).mappings()
        items = []
        for row in rows:
            data = row["normalized"]
            items.append((row["snapshot_id"], row["preview_key"], SnapshotItem(id=data["source_key"], **data)))
        return items

    def snapshot_export_items(self, snapshot_ids: list[str]) -> list[SnapshotItem]:
        item = SourceItemRow
        parts = [
            select(
                (literal(f"{snapshot_id}:") + item.source_key).label("preview_key"),
                item.time_ms, item.normalized.label("normalized"),
            ).where(*self._visible_snapshot_items(snapshot_id)) for snapshot_id in snapshot_ids
        ]
        preview = union_all(*parts).subquery()
        rows = self.session.execute(
            select(preview.c.time_ms, preview.c.normalized)
            .order_by(preview.c.time_ms, preview.c.preview_key)
        ).mappings()
        return [SnapshotItem(id=row["normalized"]["source_key"], **row["normalized"]) for row in rows]

    def copy_snapshot_items(self, target_id: str, source_id: str) -> None:
        item = SourceItemRow
        key = literal(f"{source_id}:") + item.source_key
        delivery_key = func.coalesce(item.delivery_key, item.source_key)
        rows = select(literal(target_id), key, item.time_ms, item.payload_id, delivery_key).where(
            item.snapshot_id == source_id, item.source_key != REPOST_NOTICE.source_key,
        )
        self.session.execute(insert(item.__table__).from_select(
            ["snapshot_id", "source_key", "time_ms", "payload_id", "delivery_key"], rows,
        ))

    def analysis_item_hashes(self, snapshot_id: str) -> list[tuple[str, str]]:
        item = SourceItemRow
        rows = self.session.execute(select(item.source_key, SourcePayloadRow.analysis_hash)
                                    .join(SourcePayloadRow, SourcePayloadRow.id == item.payload_id)
                                    .where(item.snapshot_id == snapshot_id, item.source_key != REPOST_NOTICE.source_key)
                                    .order_by(SourcePayloadRow.analysis_hash,
                                              func.coalesce(item.delivery_key, item.source_key), item.source_key))
        return rows.tuples().all()

    def snapshot_content_hash(self, snapshot_id: str) -> str:
        return _content_hash([digest for _, digest in self.analysis_item_hashes(snapshot_id)])

    def _pull_items(self, snapshot_id: str) -> list[tuple[str, bytes]]:
        item = SourceItemRow
        return self.session.execute(select(item.source_key, SourcePayloadRow.raw_hash)
                                    .join(SourcePayloadRow, SourcePayloadRow.id == item.payload_id)
                                    .where(item.snapshot_id == snapshot_id, item.source_key != REPOST_NOTICE.source_key)
                                    .order_by(item.source_key)).tuples().all()

    def merge_sources(self, project_id: str, snapshots: list[Snapshot]) -> list[Snapshot]:
        pulls = self.session.execute(select(SourcePullRow.cid, SourcePullRow.snapshot_id)
                                     .join(TaskRow, TaskRow.id == SourcePullRow.task_id)
                                     .where(TaskRow.project_id == project_id).order_by(TaskRow.order.desc()))
        latest = {}
        for cid, snapshot_id in pulls:
            latest.setdefault(cid, snapshot_id)
        return sorted(
            (snapshot for snapshot in snapshots if snapshot.state == "complete" and (
                snapshot.range_kind == "synthetic" or
                (snapshot.range_kind == "current_segments" and latest.get(snapshot.part.cid) == snapshot.id)
            )),
            key=lambda snapshot: snapshot.sequence or 0,
        )

    def finish_source_pull(self, snapshot: Snapshot, project_id: str, owner_id: str, now: datetime) -> str:
        scope = (SourcePullRow.owner_id == owner_id, SourcePullRow.cid == snapshot.part.cid)
        previous = self.session.execute(select(SourcePullRow.task_id, SourcePullRow.snapshot_id, SourcePullRow.completed_at)
                                        .where(*scope).order_by(SourcePullRow.order.desc()).limit(1)).first()
        current = self._pull_items(snapshot.id)
        changes = _pull_delta(self._pull_items(previous.snapshot_id), current) if previous else None
        unchanged = changes is not None and not any(changes.values())
        target_id = snapshot.id
        if unchanged:
            local_row = self.session.scalar(select(SnapshotRow)
                                            .join(SourcePullRow, SourcePullRow.snapshot_id == SnapshotRow.id)
                                            .join(TaskRow, TaskRow.id == SourcePullRow.task_id)
                                            .where(*scope, TaskRow.project_id == project_id)
                                            .order_by(SourcePullRow.order.desc()).limit(1))
            if local_row is not None:
                local = Snapshot.model_validate(local_row.summary)
                if (_snapshot_coverage(local) == _snapshot_coverage(snapshot)
                        and (local.id == previous.snapshot_id
                             or not any(_pull_delta(self._pull_items(local.id), current).values()))):
                    target_id = local.id

        previous_at = previous.completed_at if previous else None
        self.session.add(SourcePullRow(
            task_id=snapshot.id, snapshot_id=target_id, owner_id=owner_id, cid=snapshot.part.cid,
            completed_at=now.isoformat(), previous_task_id=previous.task_id if previous else None,
            previous_completed_at=previous_at, unchanged=unchanged,
            capture=snapshot.model_dump(mode="json", exclude={"last_pull"}), changes=changes,
        ))
        if target_id == snapshot.id:
            snapshot.sequence = self.next_snapshot_sequence(project_id)
            snapshot.content_hash = self.snapshot_content_hash(snapshot.id)
            self.save_snapshot(snapshot)
            notice_text = self.project_repost_notice_text(project_id)
            if notice_text is not None:
                self.add_repost_notice(snapshot.id, notice_text)
        else:
            payloads = self.session.scalars(select(SourceItemRow.payload_id).distinct()
                                            .where(SourceItemRow.snapshot_id == snapshot.id)).all()
            self.session.execute(delete(SourceItemRow).where(SourceItemRow.snapshot_id == snapshot.id))
            self.session.execute(delete(SnapshotRow).where(SnapshotRow.id == snapshot.id))
            for chunk in batched(payloads, 500):
                self.collect_source_payloads(chunk)
        return target_id

    def collect_source_payloads(self, payload_ids: tuple[str, ...] | None = None) -> None:
        referenced = select(SourceItemRow.payload_id).where(SourceItemRow.payload_id == SourcePayloadRow.id)
        query = delete(SourcePayloadRow).where(~referenced.exists())
        if payload_ids is not None:
            query = query.where(SourcePayloadRow.id.in_(payload_ids))
        self.session.execute(query)

    def workflow(self, project_id: str) -> Workflow | None:
        row = self.session.get(WorkflowRow, project_id)
        return Workflow.model_validate(row.data) if row else None

    def save_workflow(self, project_id: str, workflow: Workflow) -> None:
        self.session.merge(WorkflowRow(project_id=project_id, data=workflow.model_dump()))

    def add_source_items(
        self, snapshot_id: str, items: list[tuple[SourceItem, NormalizedItem]],
    ) -> int:
        if not items:
            return 0
        pending = {}
        for raw, normalized in items:
            pending.setdefault(normalized.source_key, (raw, normalized))
        for chunk in batched(tuple(pending), 500):
            existing = self.session.scalars(select(SourceItemRow.source_key).where(
                SourceItemRow.snapshot_id == snapshot_id, SourceItemRow.source_key.in_(chunk),
            ))
            for key in existing:
                del pending[key]
        if not pending:
            return 0
        payloads, memberships = zip(*(source_item_data(snapshot_id, raw.model_dump(), normalized.model_dump())
                                      for raw, normalized in pending.values()))
        return self._write_source_items(list(payloads), list(memberships))

    def _write_source_items(self, payloads: list[dict], memberships: list[dict]) -> int:
        self.session.execute(insert(SourcePayloadRow.__table__).on_conflict_do_nothing(), payloads)
        statement = insert(SourceItemRow.__table__).on_conflict_do_nothing(index_elements=["snapshot_id", "source_key"])
        return self.session.execute(statement, memberships).rowcount

    def add_repost_notice(self, snapshot_id: str | None, text: str) -> None:
        item = SourceItemRow
        snapshot = SnapshotRow
        notice_present = select(item.source_key).where(
            item.snapshot_id == snapshot.id,
            item.normalized["text"].as_string() == text,
        ).exists()
        candidates = select(snapshot.id).where(snapshot.summary["mode"].as_string() == "bilibili",
                snapshot.summary["state"].as_string() == "complete", ~notice_present)
        if snapshot_id is not None:
            candidates = candidates.where(snapshot.id == snapshot_id)
        notice = REPOST_NOTICE.model_dump()
        notice["text"] = text
        values = [source_item_data(sid, {}, notice) for sid in self.session.scalars(candidates)]
        if values:
            payloads, memberships = zip(*values)
            self._write_source_items(list(payloads), list(memberships))

    def subtitles(self, project_id: str) -> list[SubtitleVersion]:
        rows = self.session.scalars(select(SubtitleRow).where(
            SubtitleRow.project_id == project_id,
        ).order_by(SubtitleRow.id))
        return [SubtitleVersion.model_validate(row.summary) for row in rows]

    def cues(self, version_id: str) -> list[Cue]:
        rows = self.session.scalars(select(CueRow.cue).where(CueRow.version_id == version_id)
                                    .order_by(CueRow.order))
        return [Cue.model_validate(row) for row in rows]

    def subtitle(self, project_id: str, version_id: str) -> SubtitleVersion | None:
        summary = self.session.scalar(select(SubtitleRow.summary).where(
            SubtitleRow.project_id == project_id, SubtitleRow.id == version_id,
        ))
        return SubtitleVersion.model_validate(summary) if summary is not None else None

    def save_subtitle(
        self, project_id: str, version: SubtitleVersion, original: bytes, cues: list[Cue],
    ) -> SubtitleVersion:
        row = self.session.get(SubtitleRow, version.subtitle_version_id)
        if row is not None:
            saved = SubtitleVersion.model_validate(row.summary)
            if saved.filename is None and version.filename:
                saved.filename = version.filename
                row.summary = saved.model_dump()
            return saved
        self.session.add(SubtitleRow(id=version.subtitle_version_id, project_id=project_id,
                                    summary=version.model_dump(), original=original))
        self.session.flush()
        self.session.add_all(CueRow(version_id=version.subtitle_version_id, order=cue.order,
                                    cue=cue.model_dump()) for cue in cues)
        return version

    def delete_subtitle(self, project_id: str, version_id: str) -> None:
        version = select(SubtitleRow.id).where(SubtitleRow.project_id == project_id, SubtitleRow.id == version_id)
        self.session.execute(delete(CueRow).where(CueRow.version_id.in_(version)))
        self.session.execute(delete(SubtitleRow).where(SubtitleRow.project_id == project_id, SubtitleRow.id == version_id))

    def copy_subtitle(self, source_project_id: str, target_project_id: str, version_id: str | None) -> str | None:
        if version_id is None or source_project_id == target_project_id:
            return version_id
        source = self.session.get(SubtitleRow, version_id)
        assert source is not None and source.project_id == source_project_id
        version = SubtitleVersion.model_validate(source.summary)
        cues = self.cues(version_id)
        target_id = _content_hash([
            target_project_id, version.format, version.encoding, version.parser_version, version.sha256,
            [cue.model_dump() for cue in cues],
        ])
        return self.save_subtitle(target_project_id, version.model_copy(update={"subtitle_version_id": target_id}),
                                  source.original, cues).subtitle_version_id
