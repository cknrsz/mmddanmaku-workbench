import type { ManualDanmakuInput } from "../api/workbench";

export type DraftItem = ManualDanmakuInput & { id: string };

export const MAX_MANUAL_TIME_MS = 36_000_000;
export const MAX_TIME_CODE_LENGTH = 9;
export const MANUAL_TIME_CODE_PLACEHOLDER = "000203165";

export const FONT_SIZE_OPTIONS = [
  { value: 18, label: "小 · 18" },
  { value: 25, label: "标准 · 25" },
] as const;

export const MODE_OPTIONS = [
  { value: 1, label: "滚动" },
  { value: 5, label: "顶部" },
  { value: 4, label: "底部" },
] as const;

export const QUICK_COLORS = [
  { value: "#FFFFFF", label: "白色" },
  { value: "#FE0302", label: "红色" },
  { value: "#FF7204", label: "橙色" },
  { value: "#FFAA02", label: "黄色" },
  { value: "#00CD00", label: "绿色" },
  { value: "#00FFFF", label: "青色" },
  { value: "#4266BE", label: "蓝色" },
] as const;

export type ManualTimeCodeResult =
  | { ok: true; timeMs: number; formatted: string; timeCode: string; error: null }
  | { ok: false; timeMs: null; formatted: string; timeCode: string; error: string };

export type ManualEditorState = {
  text: string;
  color: string;
  fontSize: number;
  mode: number;
  timeCode: string;
  draft: DraftItem[];
  editingId?: string;
  error: string;
};

export type ManualEditorPatch = Partial<Pick<ManualEditorState, "text" | "color" | "fontSize" | "mode" | "timeCode" | "error">>;

export const initialManualEditorState: ManualEditorState = {
  text: "",
  color: "#FFFFFF",
  fontSize: 25,
  mode: 1,
  timeCode: "",
  draft: [],
  error: "",
};

export function codePointLength(value: string) {
  return Array.from(value).length;
}

export function validText(value: string) {
  return value.trim().length > 0 && codePointLength(value) <= 100 && !/[\u0000-\u001f\u007f]/.test(value);
}

export function sanitizeManualTimeCode(value: string) {
  return value.replace(/[^0-9]/g, "").slice(0, MAX_TIME_CODE_LENGTH);
}

function padNumber(value: number, length: number) {
  return String(value).padStart(length, "0");
}

function splitManualTime(timeMs: number) {
  if (!Number.isInteger(timeMs) || timeMs < 0 || timeMs > MAX_MANUAL_TIME_MS) {
    throw new RangeError("时间码超出可保存范围");
  }
  return {
    hours: Math.floor(timeMs / 3_600_000),
    minutes: Math.floor(timeMs % 3_600_000 / 60_000),
    seconds: Math.floor(timeMs % 60_000 / 1000),
    milliseconds: timeMs % 1000,
  };
}

export function formatManualTime(timeMs: number) {
  const { hours, minutes, seconds, milliseconds } = splitManualTime(timeMs);
  return `${padNumber(hours, 2)}:${padNumber(minutes, 2)}:${padNumber(seconds, 2)}.${padNumber(milliseconds, 3)}`;
}

export function manualTimeCodeFromMs(timeMs: number) {
  const { hours, minutes, seconds, milliseconds } = splitManualTime(timeMs);
  return `${padNumber(hours, 2)}${padNumber(minutes, 2)}${padNumber(seconds, 2)}${padNumber(milliseconds, 3)}`;
}

export function parseManualTimeCode(value: string): ManualTimeCodeResult {
  if (!/^[0-9]*$/.test(value)) {
    return { ok: false, timeMs: null, formatted: "--:--:--.---", timeCode: value, error: "时间码只能包含数字" };
  }
  if (value.length > MAX_TIME_CODE_LENGTH) {
    return { ok: false, timeMs: null, formatted: "--:--:--.---", timeCode: value, error: "时间码最多 9 位数字" };
  }

  const timeCode = value.padStart(MAX_TIME_CODE_LENGTH, "0");
  const hours = Number(timeCode.slice(0, 2));
  const minutes = Number(timeCode.slice(2, 4));
  const seconds = Number(timeCode.slice(4, 6));
  const milliseconds = Number(timeCode.slice(6, 9));
  const formatted = `${padNumber(hours, 2)}:${padNumber(minutes, 2)}:${padNumber(seconds, 2)}.${padNumber(milliseconds, 3)}`;

  const invalidParts = [minutes >= 60 ? "分钟" : "", seconds >= 60 ? "秒" : ""].filter(Boolean);
  if (invalidParts.length) {
    const error = invalidParts.length === 2 ? "分钟和秒须小于 60" : `${invalidParts[0]}须小于 60`;
    return { ok: false, timeMs: null, formatted, timeCode, error };
  }

  const timeMs = ((hours * 60 + minutes) * 60 + seconds) * 1000 + milliseconds;
  if (timeMs > MAX_MANUAL_TIME_MS) {
    return { ok: false, timeMs: null, formatted, timeCode, error: "时间不能超过 10 小时" };
  }
  return { ok: true, timeMs, formatted, timeCode, error: null };
}

export function upsertDraft(current: DraftItem[], item: DraftItem, editingId?: string) {
  return editingId ? current.map((entry) => entry.id === editingId ? item : entry) : [...current, item];
}

export function removeDraft(current: DraftItem[], id: string) {
  return current.filter((entry) => entry.id !== id);
}

export function manualInputItems(draft: DraftItem[]): ManualDanmakuInput[] {
  return draft.map(({ id: _id, ...item }) => item);
}

export function updateManualEditor(state: ManualEditorState, patch: ManualEditorPatch) {
  const clearsError = "text" in patch || "timeCode" in patch;
  return { ...state, ...patch, error: clearsError ? "" : state.error };
}

export function resetManualEntry(state: ManualEditorState): ManualEditorState {
  return { ...state, text: "", editingId: undefined, error: "" };
}

export function addManualDraft(state: ManualEditorState, id: string): ManualEditorState {
  try {
    const normalizedColor = state.color.toUpperCase();
    if (!/^#[0-9A-F]{6}$/.test(normalizedColor)) throw new Error("颜色应为 #RRGGBB");
    if (!validText(state.text)) throw new Error("正文须为 1 至 100 个字符，且不能包含换行或控制字符");
    const time = parseManualTimeCode(state.timeCode);
    if (!time.ok) throw new Error(time.error);
    const item: DraftItem = {
      id: state.editingId ?? id,
      time_ms: time.timeMs,
      text: state.text,
      color: normalizedColor,
      font_size: state.fontSize,
      mode: state.mode,
    };
    return { ...resetManualEntry(state), draft: upsertDraft(state.draft, item, state.editingId) };
  } catch (reason) {
    return { ...state, error: reason instanceof Error ? reason.message : "无法添加弹幕" };
  }
}

export function beginManualEdit(state: ManualEditorState, item: DraftItem): ManualEditorState {
  return {
    ...state,
    editingId: item.id,
    text: item.text,
    color: item.color,
    fontSize: item.font_size,
    mode: item.mode,
    timeCode: manualTimeCodeFromMs(item.time_ms),
    error: "",
  };
}

export function deleteManualDraft(state: ManualEditorState, id: string): ManualEditorState {
  const next = { ...state, draft: removeDraft(state.draft, id) };
  return state.editingId === id ? resetManualEntry(next) : next;
}
