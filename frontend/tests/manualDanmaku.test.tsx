import { afterEach, expect, it, vi } from "vitest";
import { createManualSnapshot, type SourceSnapshot } from "../src/api/workbench";
import {
  addManualDraft, beginManualEdit, deleteManualDraft, formatManualTime, initialManualEditorState,
  manualInputItems, manualTimeCodeFromMs, parseManualTimeCode, resetManualEntry, sanitizeManualTimeCode,
  updateManualEditor,
} from "../src/features/manualDanmaku";

afterEach(() => {
  vi.unstubAllGlobals();
});

it.each([
  ["000203165", 123_165, "00:02:03.165", "000203165"],
  ["203165", 123_165, "00:02:03.165", "000203165"],
  ["3500", 3_500, "00:00:03.500", "000003500"],
  ["0", 0, "00:00:00.000", "000000000"],
  ["", 0, "00:00:00.000", "000000000"],
])("parses %s as a left-padded 9-digit time code", (input, timeMs, formatted, timeCode) => {
  expect(parseManualTimeCode(input)).toEqual({ ok: true, timeMs, formatted, timeCode, error: null });
});

it("rejects invalid minute and second parts with a specific reason", () => {
  expect(parseManualTimeCode("006000000")).toEqual({
    ok: false, timeMs: null, formatted: "00:60:00.000", timeCode: "006000000", error: "分钟须小于 60",
  });
  expect(parseManualTimeCode("000060000")).toEqual({
    ok: false, timeMs: null, formatted: "00:00:60.000", timeCode: "000060000", error: "秒须小于 60",
  });
  expect(parseManualTimeCode("006060000")).toEqual({
    ok: false, timeMs: null, formatted: "00:60:60.000", timeCode: "006060000", error: "分钟和秒须小于 60",
  });
});

it("allows exactly 10 hours and rejects later time codes", () => {
  expect(parseManualTimeCode("100000000")).toEqual({
    ok: true, timeMs: 36_000_000, formatted: "10:00:00.000", timeCode: "100000000", error: null,
  });
  for (const input of ["100000001", "110000000"]) {
    expect(parseManualTimeCode(input)).toMatchObject({
      ok: false, timeMs: null, timeCode: input, error: "时间不能超过 10 小时",
    });
  }
  expect(formatManualTime(36_000_000)).toBe("10:00:00.000");
  expect(manualTimeCodeFromMs(123_165)).toBe("000203165");
});

it("accepts only digits and at most nine characters in the time-code input", () => {
  expect(sanitizeManualTimeCode("00a02-03165")).toBe("000203165");
  expect(sanitizeManualTimeCode("1234567890")).toBe("123456789");
});

it("keeps invalid time codes out of the queue while preserving existing draft items", () => {
  let state = updateManualEditor(initialManualEditorState, { text: "第一条", timeCode: "203165" });
  state = addManualDraft(state, "item-a");
  state = updateManualEditor(state, { text: "过长的弹幕", timeCode: "100000001" });
  state = addManualDraft(state, "item-b");

  expect(state.draft.map((item) => item.id)).toEqual(["item-a"]);
  expect(state.error).toBe("时间不能超过 10 小时");
});

it("keeps the existing text and color validation before accepting an entry", () => {
  let state = updateManualEditor(initialManualEditorState, { text: "第一行\n第二行", timeCode: "0" });
  state = addManualDraft(state, "line-break");
  expect(state.draft).toEqual([]);
  expect(state.error).toContain("不能包含换行");

  state = updateManualEditor(state, { text: "正文", color: "#fff" });
  state = addManualDraft(state, "short-color");
  expect(state.draft).toEqual([]);
  expect(state.error).toBe("颜色应为 #RRGGBB");

  state = updateManualEditor(state, { text: "字".repeat(100), color: "#ffffff", timeCode: "" });
  state = addManualDraft(state, "valid");
  expect(state.error).toBe("");
  expect(state.draft).toMatchObject([{ id: "valid", time_ms: 0, color: "#FFFFFF" }]);
});

it("adds, edits, cancels, deletes, and creates a snapshot from the queue", async () => {
  let state = updateManualEditor(initialManualEditorState, {
    text: "第一条", timeCode: "203165", color: "#fe0302", fontSize: 18, mode: 4,
  });
  state = addManualDraft(state, "item-a");
  expect(state.draft).toEqual([{
    id: "item-a", time_ms: 123_165, text: "第一条", color: "#FE0302", font_size: 18, mode: 4,
  }]);
  expect(state.text).toBe("");

  state = updateManualEditor(state, {
    text: "第二条", timeCode: "3500", color: "#4266BE", fontSize: 25, mode: 5,
  });
  state = addManualDraft(state, "item-b");
  expect(state.draft).toHaveLength(2);

  state = beginManualEdit(state, state.draft[0]);
  expect(state.editingId).toBe("item-a");
  expect(state.timeCode).toBe("000203165");
  state = updateManualEditor(state, { text: "第一条已修改", timeCode: "100000000", color: "#00CD00" });
  state = addManualDraft(state, "unused-id");
  expect(state.draft[0]).toMatchObject({
    id: "item-a", time_ms: 36_000_000, text: "第一条已修改", color: "#00CD00", font_size: 18, mode: 4,
  });
  expect(state.draft).toHaveLength(2);
  expect(state.editingId).toBeUndefined();

  state = beginManualEdit(state, state.draft[1]);
  state = updateManualEditor(state, { text: "取消后不应保存", timeCode: "999" });
  state = resetManualEntry(state);
  expect(state.draft[1].text).toBe("第二条");
  expect(state.text).toBe("");
  expect(state.editingId).toBeUndefined();

  state = deleteManualDraft(state, "item-a");
  expect(state.draft.map((item) => item.id)).toEqual(["item-b"]);

  const snapshot: SourceSnapshot = {
    id: "manual-snapshot", name: "手动快照", mode: "local",
    part: { kind: "manual", title: "手动添加弹幕", source_id: "manual-snapshot", duration_ms: null },
    range_kind: "imported", state: "complete", segment_count: 0, completed_segments: 0,
    covered_until_ms: 3_500, item_count: 1,
  };
  const fetchMock = vi.fn().mockResolvedValue(Response.json(snapshot, { status: 201 }));
  vi.stubGlobal("fetch", fetchMock);

  await expect(createManualSnapshot("project-1", manualInputItems(state.draft), "csrf-token", "manual-key-1"))
    .resolves.toEqual(snapshot);
  const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
  expect(url).toBe("/api/v1/projects/project-1/snapshots/manual");
  expect(init.method).toBe("POST");
  const headers = init.headers as Headers;
  expect(headers.get("X-CSRF-Token")).toBe("csrf-token");
  expect(headers.get("Idempotency-Key")).toBe("manual-key-1");
  expect(JSON.parse(String(init.body))).toEqual({
    items: [{ time_ms: 3_500, text: "第二条", color: "#4266BE", font_size: 25, mode: 5 }],
  });
});
