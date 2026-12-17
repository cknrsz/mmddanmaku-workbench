from codecs import BOM_UTF16_BE, BOM_UTF16_LE
from collections.abc import Iterator
from typing import Literal


TextEncoding = Literal["utf-8", "utf-16", "gb18030", "shift_jis"]

# Imported files and subtitles use the same order so their detection stays consistent.
TEXT_ENCODINGS: tuple[tuple[TextEncoding, str], ...] = (
    ("utf-8", "utf-8-sig"),
    ("utf-16", "utf-16"),
    ("gb18030", "gb18030"),
    ("shift_jis", "shift_jis"),
)


def decode_candidates(raw: bytes) -> Iterator[tuple[TextEncoding, str]]:
    for label, codec in TEXT_ENCODINGS:
        if label == "utf-16" and not raw.startswith((BOM_UTF16_LE, BOM_UTF16_BE)):
            continue
        try:
            yield label, raw.decode(codec)
        except UnicodeError:
            continue
