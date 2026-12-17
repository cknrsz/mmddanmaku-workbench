import re
from io import StringIO

from pydantic import BaseModel

from danmaku.application.classification.model import ModelText, ReasoningItemEnded, SummaryKey, SummaryTextEvent
from danmaku.domain.analysis import ReasoningSummary
from danmaku.domain.workbench import TokenUsage

_SUMMARY_TITLE = re.compile(r"\A\s*\*\*([^*\r\n]+?)\*\*(?=\s|$)")
MAX_CONSOLE_SECTION_CHARS = 512 * 1024


class ConsoleSummaries(BaseModel):
    parts: list[ReasoningSummary]
    active: SummaryKey | None = None


class ConsoleUpdate(BaseModel):
    replace: bool
    reasoning: str
    output: str
    summaries: ConsoleSummaries | None = None


class ConsoleRun:
    """One attempt's provisional model text. Accessed only on the worker's event loop."""

    def __init__(self):
        self.reasoning = StringIO(newline="\n")
        self.output = StringIO(newline="\n")
        self.attempt_id: int | None = None
        self._summary_text: dict[SummaryKey, str] = {}
        self._summary_parts: dict[SummaryKey, ReasoningSummary] = {}
        self._delta_sequences: dict[SummaryKey, int] = {}
        self._ended_items: set[str] = set()
        self._active_summary: SummaryKey | None = None
        self._summaries_closed = False
        self._summary_version = 0
        self._usage: TokenUsage | None = None
        self._usage_version = 0
        self._reset_generation = 0

    @property
    def has_model_output(self) -> bool:
        return bool(self.reasoning.tell() or self.output.tell() or self._summary_version)

    @property
    def usage(self) -> TokenUsage | None:
        return self._usage

    def publish_usage(self, usage: TokenUsage) -> None:
        if usage != self._usage:
            self._usage = usage
            self._usage_version += 1

    def trim_for_next_batch(self, batch_header: str) -> None:
        """Keep memory bounded across large multi-batch runs while preserving recent output."""
        if self.output.tell() > MAX_CONSOLE_SECTION_CHARS:
            tail = self.output.getvalue()[-MAX_CONSOLE_SECTION_CHARS // 2:]
            self.output = StringIO(newline="\n")
            self.output.write("…（早期批次原始输出已精简以节省内存，完整分类结果已写入数据库）\n\n")
            self.output.write(tail)
            self._reset_generation += 1
        if self.reasoning.tell() > MAX_CONSOLE_SECTION_CHARS:
            tail = self.reasoning.getvalue()[-MAX_CONSOLE_SECTION_CHARS // 2:]
            self.reasoning = StringIO(newline="\n")
            self.reasoning.write("…（早期批次思考文本已精简以节省内存）\n\n")
            self.reasoning.write(tail)
            self._reset_generation += 1
        if batch_header:
            if self.output.tell():
                self.output.write("\n\n")
            self.output.write(batch_header)

    def publish(self, section: ModelText, text: str) -> None:
        target = self.reasoning if section == "reasoning" else self.output
        target.write(text)

    def publish_summary(self, event: SummaryTextEvent | ReasoningItemEnded | None) -> None:
        if isinstance(event, SummaryTextEvent):
            self._update_summary(event)
            return

        if event is None:
            self._summaries_closed = True
        else:
            self._ended_items.add(event.item_id)
        if self._active_summary is not None and (
            event is None or self._active_summary[0] == event.item_id
        ):
            self._active_summary = None
            self._summary_version += 1

    def _update_summary(self, event: SummaryTextEvent) -> None:
        key = event.key
        previous = self._summary_parts.get(key)
        text = self._summary_text.get(key, "")
        if event.kind == "added" and previous is not None:
            return
        if event.kind == "delta":
            if previous is not None and previous.done:
                return
            if event.sequence is not None:
                if event.sequence <= self._delta_sequences.get(key, -1):
                    return
                self._delta_sequences[key] = event.sequence
            text += event.text or ""
        elif event.text is not None:
            text = event.text

        self._summary_text[key] = text
        match = _SUMMARY_TITLE.match(text)
        title = (match[1].strip() or None) if match else None
        part = ReasoningSummary(
            item_id=key[0], summary_index=key[1], title=title,
            body=text[match.end():].lstrip() if title and match else text,
            done=event.kind == "done",
        )
        self._summary_parts[key] = part

        active = self._active_summary
        if title and key == next(reversed(self._summary_parts)) and (
            not self._summaries_closed and key[0] not in self._ended_items
        ):
            self._active_summary = key
        elif not title and active == key:
            self._active_summary = None
        if part != previous or active != self._active_summary:
            self._summary_version += 1

    @property
    def summary_parts(self) -> list[ReasoningSummary] | None:
        return list(self._summary_parts.values()) or None

    @property
    def position(self) -> tuple[int, int, int, int]:
        return (
            self.reasoning.tell(), self.output.tell(), self._summary_version, self._reset_generation,
        )

    def usage_update(self, last_version: int | None) -> tuple[TokenUsage, int] | None:
        if self._usage is not None and last_version != self._usage_version:
            return self._usage, self._usage_version
        return None

    def update(self, after: tuple[int, int, int, int] | None) -> ConsoleUpdate | None:
        if after == self.position:
            return None
        if after is None or after[3] != self._reset_generation:
            reasoning_start, output_start, summary_version = 0, 0, -1
            replace = True
        else:
            reasoning_start, output_start, summary_version, _ = after
            replace = False
        self.reasoning.seek(reasoning_start)
        self.output.seek(output_start)
        parts = self.summary_parts if summary_version != self._summary_version else None
        return ConsoleUpdate(
            replace=replace, reasoning=self.reasoning.read(), output=self.output.read(),
            summaries=ConsoleSummaries(parts=parts, active=self._active_summary) if parts is not None else None,
        )


class AnalysisConsoles:
    """Keep provisional text in memory until its attempt is saved."""

    def __init__(self):
        self.runs: dict[str, ConsoleRun] = {}

    def begin(self, task_id: str) -> ConsoleRun:
        run = ConsoleRun()
        self.runs[task_id] = run
        return run

    def finish(self, task_id: str) -> None:
        del self.runs[task_id]
