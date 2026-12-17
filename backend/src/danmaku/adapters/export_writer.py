import csv
from io import StringIO
import json
import re

PUBLIC_FIELDS = ("time_ms", "text", "color", "font_size", "mode")


def timestamp(ms: int) -> str:
    seconds, fraction = divmod(ms, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}.{fraction:03}"


def output_text(fmt: str, text: str) -> tuple[str, str | None]:
    if fmt in {"csv", "tsv"}:
        return text, "超出表格导入字段长度" if len(text) > csv.field_size_limit() else None
    if fmt == "txt":
        return re.sub(r"[\r\n]+", " ", text), None
    return text, None


def serialize(fmt: str, rows: list[dict]) -> bytes:
    if fmt in {"json", "report"}:
        data = {"items": rows} if fmt == "json" else {"review_report": rows}
        return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
    if fmt == "txt":
        return "".join(f"{timestamp(row['time_ms'])} {row['text']}\n"
                       for row in rows).encode()
    stream = StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=PUBLIC_FIELDS,
                            delimiter="," if fmt == "csv" else "\t", quoting=csv.QUOTE_ALL)
    writer.writeheader()
    writer.writerows(rows)
    return stream.getvalue().encode("utf-8-sig")
