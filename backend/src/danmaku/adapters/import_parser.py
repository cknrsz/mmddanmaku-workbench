import csv
from io import StringIO
import json
from pathlib import PureWindowsPath
import re

from danmaku.domain.imports import ImportFormat, ImportIssue, ImportOptions, MAX_BYTES, MAX_ITEMS, ParsedImport
from danmaku.domain.inputs import SourceItem
from danmaku.domain.text_encoding import decode_candidates
from danmaku.domain.workbench import WorkbenchError

FIELDS = ("time_ms", "text", "color", "font_size", "mode")
FIELD_SET = set(FIELDS)


class Invalid(ValueError):
    def __init__(self, field: str, message: str):
        self.field = field
        super().__init__(message)


def integer(value: object, field: str, *, minimum: int = 0) -> int:
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,10}", value):
        value = int(value)
    if type(value) is not int or not minimum <= value <= 2147483647:
        raise Invalid(field, f"需要 {minimum} 至 2147483647 的整数")
    return value


def item(row: object) -> SourceItem:
    if not isinstance(row, dict):
        raise Invalid("items", "条目必须是包含五个字段的对象")
    keys = set(row)
    missing = FIELD_SET - keys
    extra = keys - FIELD_SET
    if missing:
        raise Invalid("items", f"缺少字段：{', '.join(sorted(missing))}")
    if extra:
        raise Invalid("items", f"含有不允许的字段：{', '.join(sorted(extra))}")
    time = integer(row["time_ms"], "time_ms")
    text = row["text"]
    if not isinstance(text, str) or not text.strip() or "\0" in text or re.search(r"[\ud800-\udfff]", text):
        raise Invalid("text", "正文为空或含有非法字符")
    color = row["color"]
    if color == "special":
        parsed_color: int | str = "special"
    elif isinstance(color, str) and re.fullmatch(r"#[a-fA-F0-9]{6}", color):
        parsed_color = int(color[1:], 16)
    else:
        raise Invalid("color", "颜色应为 #RRGGBB 或 special")
    size = integer(row["font_size"], "font_size", minimum=1)
    mode = integer(row["mode"], "mode")
    return SourceItem(time_ms=time, text=text, color=parsed_color, font_size=size, mode=mode)


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise Invalid("json", "JSON 字段重复")
    return result


def _first_line(content: str) -> str:
    return next((line for line in content.splitlines() if line.strip()), "")


def _has_header(content: str, delimiter: str) -> bool:
    first = _first_line(content)
    if not first:
        return False
    try:
        header = next(csv.reader([first], delimiter=delimiter, strict=True))
    except csv.Error:
        return False
    names = [name.strip() for name in header]
    return len(names) == len(FIELD_SET) and set(names) == FIELD_SET


def detect_format(content: str, filename: str | None) -> ImportFormat | None:
    stripped = content.lstrip()
    extension = PureWindowsPath(filename).suffix.lower().lstrip(".") if filename else ""
    if stripped.startswith(("{", "[")):
        return "json"
    if _has_header(content, "\t"):
        return "tsv"
    if _has_header(content, ","):
        return "csv"
    if extension in {"csv", "tsv", "json"}:
        return extension
    return None


def _parse_json(content: str, result: ParsedImport) -> None:
    data = json.loads(content, object_pairs_hook=unique_object)
    if not isinstance(data, dict):
        raise Invalid("items", 'JSON 顶层必须是包含 items 的对象，不支持顶层数组')
    allowed = {"items", "format_version"}
    extra = set(data) - allowed
    if extra:
        raise Invalid("items", f"JSON 含有不允许的字段：{', '.join(sorted(extra))}")
    if "format_version" in data:
        version = data["format_version"]
        if type(version) is not int or version != 1:
            raise Invalid("format_version", "仅支持版本 1")
    if "items" not in data or not isinstance(data["items"], list):
        raise Invalid("items", "需要 items 数组")
    for index, row in enumerate(data["items"], 1):
        if index > MAX_ITEMS:
            raise WorkbenchError(413, "import_count", "第 50001 项超过 50000 条上限")
        try:
            result.items.append(item(row))
        except Invalid as exc:
            result.errors.append(ImportIssue(line=index, field=exc.field, message=str(exc)))


def _parse_table(content: str, delimiter: str, result: ParsedImport) -> None:
    reader = csv.reader(StringIO(content, newline=""), delimiter=delimiter, strict=True)
    header: list[str] | None = None
    while True:
        line = reader.line_num + 1
        try:
            values = next(reader)
        except StopIteration:
            break
        except csv.Error:
            result.errors.append(ImportIssue(line=line, field="table", message="引号不匹配或字段过长"))
            break
        if not values or (len(values) == 1 and not values[0].strip()):
            result.blank_count += 1
            continue
        if header is None:
            header = [key.strip() for key in values]
            if len(set(header)) != len(header) or set(header) != FIELD_SET:
                result.errors.append(ImportIssue(
                    line=line, field="header", message="表头必须恰好包含 time_ms、text、color、font_size、mode",
                ))
                return
            continue
        if len(values) != len(header):
            result.errors.append(ImportIssue(line=line, field="columns", message=f"需要 {len(header)} 列，实际为 {len(values)} 列"))
            continue
        if len(result.items) + len(result.errors) >= MAX_ITEMS:
            raise WorkbenchError(413, "import_count", f"第 {line} 行超过 50000 条上限")
        try:
            result.items.append(item(dict(zip(header, values))))
        except Invalid as exc:
            result.errors.append(ImportIssue(line=line, field=exc.field, message=str(exc)))


def _parse_content(content: str, fmt: ImportFormat, result: ParsedImport) -> None:
    if fmt == "json":
        _parse_json(content, result)
    else:
        _parse_table(content, "," if fmt == "csv" else "\t", result)


def _structurally_invalid(result: ParsedImport) -> bool:
    return any(issue.field in {"json", "header", "table"} for issue in result.errors)


def parse_import(raw: bytes, options: ImportOptions) -> ParsedImport:
    if len(raw) > MAX_BYTES:
        raise WorkbenchError(413, "import_size", "导入内容超过 10 MiB")
    fallback: ParsedImport | None = None
    decoded = False
    for label, content in decode_candidates(raw):
        decoded = True
        fmt = detect_format(content, options.filename)
        if fmt is None:
            continue
        result = ParsedImport(format=fmt, encoding=label)
        try:
            _parse_content(content, fmt, result)
        except Invalid as exc:
            result.errors.append(ImportIssue(field=exc.field, message=str(exc)))
        except json.JSONDecodeError as exc:
            result.errors.append(ImportIssue(line=exc.lineno, field="json", message=f"第 {exc.colno} 列语法错误"))
        except (ValueError, RecursionError):
            result.errors.append(ImportIssue(field="json", message="数字过大或嵌套过深"))
        if not result.items and not result.errors:
            result.errors.append(ImportIssue(field="items", message="没有弹幕可导入"))
        if not _structurally_invalid(result):
            return result
        if fallback is None:
            fallback = result
    if fallback is not None:
        return fallback
    if decoded:
        return ParsedImport(errors=[ImportIssue(field="format", message="无法识别文件格式，仅支持 CSV、TSV 和 JSON")])
    return ParsedImport(errors=[ImportIssue(
        field="encoding", message="无法识别文件编码，已尝试 UTF-8、UTF-16、GB18030 和 Shift_JIS",
    )])
