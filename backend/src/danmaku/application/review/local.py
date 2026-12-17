from collections import Counter
from datetime import UTC, datetime
import re

from danmaku.application.imports import digest
from danmaku.application.projects import require_project
from danmaku.application.review.service import _require_review_write
from danmaku.domain.processing import BulkPreview, BulkText, ChangeSample, DedupPreview, DuplicatePair, DuplicateQuery
from danmaku.domain.review import ReviewCommit
from danmaku.domain.workbench import WorkbenchError


def bulk_text(database, actor, project_id: str, command: BulkText, token: str | None = None, key: str | None = None):
    with database(write=key is not None) as repo:
        request_hash = digest([actor.id, command.model_dump(), token])
        if key is not None:
            require_project(repo, actor, project_id)
            saved = repo.bulk_receipt(project_id, key)
            if saved and saved[0] == request_hash:
                return ReviewCommit.model_validate(saved[1])
            if saved or repo.by_key(actor.id, project_id, key) or repo.import_request(project_id, key):
                raise WorkbenchError(409, "idempotency_conflict", "请求键已用于其他操作")
        run = _require_review_write(repo, actor, project_id, command.run_id)
        if command.action == "replace" and not command.find:
            raise WorkbenchError(422, "empty_find", "请输入要查找的文字")
        snapshot = repo.snapshot(project_id, run.snapshot_id)
        rows = repo.reviewed_items(run, snapshot, command.filters)
        changes, sample, skipped = {}, [], Counter()
        conflicts = 0
        expanded_chars = 0
        for row in rows:
            item = row.original
            if item.checkbox_type or item.mode in (7, 8, 9):
                skipped["公告或高级弹幕"] += 1
                continue
            if command.action == "replace":
                # Bound expansion before allocating replacement strings for the entire transaction.
                growth = len(command.replacement) - len(command.find)
                if growth > 0:
                    expanded_chars += row.text.count(command.find) * growth
                    if expanded_chars > 10 * 1024 * 1024:
                        raise WorkbenchError(422, "replacement_too_large", "新增文字超过 1,048 万字符，请缩小处理范围")
                after = row.text.replace(command.find, command.replacement)
            else:
                after = re.sub(r"[^\S\r\n]+", " ", row.text.strip())
            if after == row.text:
                skipped["无变化"] += 1
                continue
            if item.text != row.text:
                conflicts += 1
                if not command.include_edited:
                    skipped["已有改写"] += 1
                    continue
            if not after.strip() or "\0" in after:
                skipped["空白或无效正文"] += 1
                continue
            changes[item.source_key] = after if after != item.text else None
            if len(sample) < 10:
                sample.append(ChangeSample(source=row.source, time_ms=row.time_ms, text=row.text, after=after))
        expected = digest([project_id, actor.id, command.model_dump(), changes, len(rows), skipped, conflicts])
        if key is None:
            return BulkPreview(token=expected, matched=len(rows), changed=len(changes), conflicts=conflicts,
                               skipped=skipped, sample=sample)
        if token != expected:
            raise WorkbenchError(409, "preview_changed", "处理选项或结果已变化，请重新预览")
        result = ReviewCommit(changed_count=len(changes),
                              selected_count=repo.review_selected_count(run))
        repo.commit_bulk_text(run, key, request_hash, result.model_dump(), changes)
        return result


def duplicates(database, actor, project_id: str, command: DuplicateQuery) -> list[DuplicatePair]:
    with database() as repo:
        run = _require_review_write(repo, actor, project_id, command.run_id)
        rows = repo.reviewed_items(run, repo.snapshot(project_id, run.snapshot_id), command.filters)
    previous, pairs = {}, []
    for row in sorted(rows, key=lambda r: r.time_ms):
        if row.original.checkbox_type:
            continue
        last = previous.get(row.text)
        if last and row.time_ms - last.time_ms <= command.window_ms:
            pairs.append(DuplicatePair(text=row.text, time_ms=row.time_ms, source=row.source,
                                       previous_ms=last.time_ms, previous_source=last.source))
        previous[row.text] = row
    return pairs


def deduplicate(database, actor, project_id: str, command: DuplicateQuery, token=None, key=None):
    with database(write=key is not None) as repo:
        request_hash = digest(["deduplicate", actor.id, command.model_dump(), token])
        require_project(repo, actor, project_id)
        if key is not None:
            saved = repo.bulk_receipt(project_id, key)
            if saved and saved[0] == request_hash:
                return ReviewCommit.model_validate(saved[1])
            if saved or repo.by_key(actor.id, project_id, key) or repo.import_request(project_id, key):
                raise WorkbenchError(409, "idempotency_conflict", "请求键已用于其他操作")
        run = _require_review_write(repo, actor, project_id, command.run_id)
        rows = repo.reviewed_items(run, repo.snapshot(project_id, run.snapshot_id), command.filters)
        retained, ids, pairs = {}, [], []
        for row in sorted(rows, key=lambda r: r.time_ms):
            if not row.selected or row.original.checkbox_type:
                continue
            first = retained.get(row.text)
            if first and row.time_ms - first.time_ms <= command.window_ms:
                ids.append(row.original.source_key)
                pairs.append(DuplicatePair(text=row.text, time_ms=row.time_ms, source=row.source,
                                           previous_ms=first.time_ms, previous_source=first.source))
            else:
                retained[row.text] = row
        expected = digest([actor.id, project_id, command.model_dump(), ids])
        if key is None:
            return DedupPreview(token=expected, pairs=pairs)
        if token != expected:
            raise WorkbenchError(409, "preview_changed", "去重范围已变化，请重新预览")
        if ids:
            repo.save_review_choices(run, ids, False, actor.id, datetime.now(UTC))
        result = ReviewCommit(changed_count=len(ids), selected_count=repo.review_selected_count(run))
        repo.commit_bulk_text(run, key, request_hash, result.model_dump(), {})
        return result
