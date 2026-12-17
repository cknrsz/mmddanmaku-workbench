from hashlib import sha256
from typing import Callable

from danmaku.application.imports import digest
from danmaku.application.review.service import _require_review_write
from danmaku.domain.imports import MAX_BYTES, MAX_ITEMS
from danmaku.domain.processing import ExportOptions, ExportPreview, Sample, public_danmaku_record
from danmaku.domain.review import ReviewFilter
from danmaku.domain.workbench import WorkbenchError


def prepare_export(database, actor, project_id: str, options: ExportOptions,
                   output_text: Callable[[str, str], tuple[str, str | None]],
                   serialize: Callable[[str, list[dict]], bytes], token: str | None = None) -> ExportPreview | bytes:
    with database() as repo:
        run = _require_review_write(repo, actor, project_id, options.run_id)
        snapshot = repo.snapshot(project_id, run.snapshot_id)
        parts = repo.video_parts(project_id)
        rows = repo.reviewed_items(run, snapshot, ReviewFilter(selected=True if options.selected_only else None))

    fmt = options.format
    records, sample, issues, warnings = [], [], [], []
    negative = import_invalid = False
    excluded = 0
    for row in rows:
        item = row.original
        time = item.time_ms if options.original_time else row.time_ms
        text = item.text if options.original_text else row.text
        errors = []
        if time < 0:
            negative = True
            errors.append("负时间")
        if time > 2147483647:
            errors.append("超出导入时间范围")
            import_invalid = True
        if item.color_rgb is None:
            errors.append("特殊颜色")
        if item.mode not in (1, 4, 5):
            errors.append(f"模式 {item.mode}")
        if item.font_size not in (18, 25, 36):
            errors.append(f"字号 {item.font_size}")
        if not text.strip() or "\0" in text:
            errors.append("正文无效")
            import_invalid = True
        text, format_issue = output_text(fmt, text)
        if format_issue:
            errors.append(format_issue)
            import_invalid = True
        skip = bool(errors and options.compatible_only)
        if parts and time >= parts.target.duration_ms:
            errors.append("超出目标片长")
        info = Sample(source=row.source, time_ms=time, text=text, reason="、".join(errors))
        if errors:
            issues.append(info)
        if skip:
            excluded += 1
            continue
        if len(sample) < 10:
            sample.append(info)
        record = public_danmaku_record(
            time_ms=time, text=text, color_rgb=item.color_rgb, font_size=item.font_size, mode=item.mode,
        )
        if fmt == "report":
            record.update(source=row.source, selected=row.selected, original_text=item.text,
                          original_time_ms=item.time_ms, offset_ms=row.offset_ms, effective_time_ms=row.time_ms,
                          effective_text=row.text, issues=errors)
        records.append(record)

    content = serialize(fmt, records) if not negative else b""
    if negative:
        warnings.append("存在负时间，请先修正偏移或使用原始时间。")
    if not records:
        warnings.append("没有可导出的弹幕。")
    if fmt == "report":
        warnings.append("详细报告仅供核对，不能作为交换文件导入。")
    elif import_invalid or len(content) > MAX_BYTES or len(records) > MAX_ITEMS:
        warnings.append("部分正文或文件大小不符合导入限制，请检查错误及 10 MiB、50,000 条上限。")
    if fmt == "txt":
        warnings.append("纯文本丢失颜色、字号和模式，正文换行将替换为空格。")
    if fmt in {"csv", "tsv"}:
        warnings.append("导出不改写正文；若表格软件可能把部分正文当作公式，原样备份请使用 JSON。")
    expected = digest([project_id, actor.id, options.model_dump(), sha256(content).hexdigest(),
                       parts.target.duration_ms if parts else None, [i.model_dump() for i in issues]])
    preview = ExportPreview(token=expected, count=len(records), excluded=excluded, size=len(content),
                            sample=sample, warnings=warnings, issues=issues, blocked=negative or not records)
    if token is None:
        return preview
    if token and token != expected:
        raise WorkbenchError(409, "preview_changed", "导出选项已变化，请重新预览")
    if preview.blocked:
        raise WorkbenchError(422, "export_invalid", "没有可导出的弹幕或存在负时间，请检查勾选和偏移")
    return content
