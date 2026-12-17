import { FormEvent, KeyboardEvent, useLayoutEffect, useRef, useState } from "react";
import { createManualSnapshot, SourceSnapshot } from "../api/workbench";
import { showModalDialog } from "../dialogLayer";
import { DanmakuText } from "./DanmakuAppearance";
import {
  addManualDraft, beginManualEdit, codePointLength, deleteManualDraft, FONT_SIZE_OPTIONS,
  formatManualTime, initialManualEditorState, MANUAL_TIME_CODE_PLACEHOLDER, manualInputItems,
  MODE_OPTIONS, parseManualTimeCode, QUICK_COLORS, resetManualEntry, sanitizeManualTimeCode,
  updateManualEditor,
} from "./manualDanmaku";

export {
  addManualDraft, beginManualEdit, codePointLength, deleteManualDraft, formatManualTime, manualInputItems,
  manualTimeCodeFromMs, parseManualTimeCode, removeDraft, resetManualEntry, upsertDraft, validText,
} from "./manualDanmaku";

const selectedSegmentClass = "border-accent-line bg-panel text-accent-strong shadow-sm";
const idleSegmentClass = "border-transparent text-ink-secondary hover:bg-panel-muted hover:text-ink";
const primaryActionClass = "primary py-1.5 transition-colors disabled:border disabled:border-line disabled:bg-panel-muted disabled:text-ink-quiet disabled:opacity-100";

function modeLabel(mode: number) {
  return MODE_OPTIONS.find((option) => option.value === mode)?.label ?? "其他弹幕";
}

export function ManualDanmakuDialog({ projectId, csrf, onResult, onClose, report }: {
  projectId: string; csrf: string;
  onResult: (snapshot: SourceSnapshot) => void; onClose: () => void; report: (error?: unknown) => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const requestKey = useRef(crypto.randomUUID());
  const [editor, setEditor] = useState(initialManualEditorState);
  const [busy, setBusy] = useState(false);

  useLayoutEffect(() => {
    const element = dialog.current;
    showModalDialog(element);
    return () => { if (element?.open) element.close(); };
  }, []);

  function close() {
    if (!busy) onClose();
  }

  function addEntry() {
    const newId = crypto.randomUUID();
    setEditor((current) => addManualDraft(current, newId));
  }

  function submitEntry(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    addEntry();
  }

  function handleShortcut(event: KeyboardEvent<HTMLFormElement>) {
    if (event.key !== "Enter" || (!event.ctrlKey && !event.metaKey) || event.nativeEvent.isComposing) return;
    event.preventDefault();
    addEntry();
  }

  async function save() {
    if (!editor.draft.length || busy) return;
    setBusy(true);
    setEditor((current) => updateManualEditor(current, { error: "" }));
    report();
    try {
      const snapshot = await createManualSnapshot(
        projectId,
        manualInputItems(editor.draft),
        csrf,
        requestKey.current,
      );
      onResult(snapshot);
      onClose();
    } catch (reason) {
      const message = reason instanceof Error ? reason.message : "创建快照失败";
      setEditor((current) => ({ ...current, error: message }));
      report(reason);
    } finally {
      setBusy(false);
    }
  }

  const length = codePointLength(editor.text);
  const timeResult = parseManualTimeCode(editor.timeCode);
  const safeColor = /^#[0-9A-F]{6}$/.test(editor.color) ? editor.color : "#FFFFFF";
  const counterTone = length > 100 ? "text-danger" : length >= 90 ? "text-warning" : "text-ink-muted";
  const canAdd = !busy && editor.text.trim().length > 0 && length <= 100 && timeResult.ok;
  const timeError = timeResult.ok ? "" : timeResult.error;

  return <dialog ref={dialog} aria-labelledby="manual-danmaku-title" onCancel={(event) => {
    event.preventDefault(); close();
  }} onKeyDown={(event) => { if (event.key === "Escape") event.stopPropagation(); }}
  className="fixed inset-0 m-auto max-h-[90vh] w-[calc(100%_-_2rem)] max-w-4xl overflow-hidden rounded-xl border border-line bg-panel p-0 text-ink shadow-xl backdrop:bg-scrim">
    <div className="flex max-h-[calc(90vh_-_2px)] min-h-0 flex-col">
      <header className="flex shrink-0 items-start justify-between gap-4 border-b border-line bg-panel px-5 py-3">
        <div>
          <h2 id="manual-danmaku-title" className="text-lg font-semibold">手动添加弹幕</h2>
          <p className="mt-1 text-sm text-ink-muted">逐条添加并预览，确认后会生成一个独立快照。</p>
        </div>
        <button type="button" aria-label="关闭手动添加弹幕" className="secondary px-2.5 text-lg leading-none"
          disabled={busy} onClick={close}>×</button>
      </header>

      <div className="grid min-h-0 flex-1 grid-cols-1 overflow-y-auto md:grid-cols-2 md:grid-rows-1 md:overflow-hidden">
        <form autoComplete="off" noValidate onSubmit={submitEntry} onKeyDown={handleShortcut}
          className="flex min-h-0 min-w-0 flex-col bg-panel p-4">
          <fieldset disabled={busy} className="flex min-w-0 flex-1 flex-col gap-2 text-sm">
            <label className="grid shrink-0 gap-1.5 font-medium">
              <span>弹幕正文</span>
              <div className="relative">
                <textarea rows={2} value={editor.text} aria-describedby="manual-danmaku-count"
                  aria-invalid={length > 100} placeholder="输入最多 100 个字符"
                  onChange={(event) => {
                    const text = event.currentTarget.value;
                    setEditor((current) => updateManualEditor(current, { text }));
                  }}
                  className="block w-full resize-none rounded-lg border border-line bg-panel px-3 pb-6 pt-1.5 text-ink outline-none transition-colors placeholder:text-ink-quiet focus:border-accent-focus focus:ring-1 focus:ring-accent-focus disabled:cursor-not-allowed disabled:opacity-70" />
                <span id="manual-danmaku-count" className={`pointer-events-none absolute bottom-1.5 right-3 rounded bg-panel px-1 text-xs tabular-nums ${counterTone}`}>
                  {length} / 100
                </span>
              </div>
            </label>

            <div className="grid shrink-0 gap-1">
              <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-0.5">
                <label htmlFor="manual-time-code" className="font-medium">时间码</label>
                <span className="text-xs font-normal text-ink-muted">HHMMSSmmm · 最长 10 小时</span>
              </div>
              <div className={`relative rounded-lg border bg-panel transition-colors focus-within:ring-1 ${timeResult.ok
                ? "border-line focus-within:border-accent-focus focus-within:ring-accent-focus"
                : "border-danger-line focus-within:border-danger focus-within:ring-danger"}`}>
                <input id="manual-time-code" type="text" inputMode="numeric" pattern="[0-9]*" maxLength={9}
                  autoComplete="off" spellCheck={false} placeholder={MANUAL_TIME_CODE_PLACEHOLDER}
                  aria-invalid={!timeResult.ok} aria-describedby={timeResult.ok ? "manual-time-hint" : "manual-time-error"}
                  value={editor.timeCode}
                  onChange={(event) => {
                    const timeCode = sanitizeManualTimeCode(event.currentTarget.value);
                    event.currentTarget.value = timeCode;
                    setEditor((current) => updateManualEditor(current, { timeCode }));
                  }}
                  className={`block w-full rounded-lg bg-transparent py-2 pl-3 pr-36 font-mono text-base tabular-nums outline-none placeholder:text-ink-quiet ${timeResult.ok ? "text-ink" : "text-danger"}`} />
                <span aria-live="polite" title="格式化预览" className={`pointer-events-none absolute right-2 top-1/2 -translate-y-1/2 rounded-full border px-2.5 py-1 font-mono text-xs tabular-nums ${timeResult.ok
                  ? "border-line bg-canvas text-ink-secondary"
                  : "border-danger-line bg-danger-tint text-danger"}`}>
                  {timeResult.formatted}
                </span>
              </div>
              {timeResult.ok
                ? <p id="manual-time-hint" className="text-xs font-normal text-ink-muted">不足 9 位时左侧自动补 0；留空按 00:00:00.000 处理。</p>
                : <p id="manual-time-error" role="alert" className="text-xs font-medium text-danger">{timeResult.error}</p>}
            </div>

            <div className="grid shrink-0 gap-1.5">
              <span className="font-medium">颜色</span>
              <div className="flex flex-wrap items-center gap-2">
                <div className="flex h-9 w-32 shrink-0 items-center rounded-full border border-line bg-panel transition-colors focus-within:border-accent-focus focus-within:ring-1 focus-within:ring-accent-focus">
                  <label className="relative grid size-9 shrink-0 cursor-pointer place-items-center rounded-full">
                    <input type="color" aria-label="选择弹幕颜色" title="选择弹幕颜色" value={safeColor}
                      onChange={(event) => {
                        const color = event.currentTarget.value.toUpperCase();
                        setEditor((current) => updateManualEditor(current, { color }));
                      }}
                      className="absolute inset-0 size-full cursor-pointer opacity-0" />
                    <span aria-hidden="true" className="size-5 rounded-full border border-line-strong shadow-sm"
                      style={{ backgroundColor: safeColor }} />
                  </label>
                  <span aria-hidden="true" className="h-5 w-px shrink-0 bg-line" />
                  <input aria-label="颜色值" value={editor.color} maxLength={7} spellCheck={false}
                    onChange={(event) => {
                      const color = event.currentTarget.value.toUpperCase();
                      setEditor((current) => updateManualEditor(current, { color }));
                    }}
                    className="min-w-0 flex-1 rounded-r-full bg-transparent py-2 pl-2 pr-3 font-mono text-sm uppercase text-ink outline-none" />
                </div>
                <div role="group" aria-label="常用弹幕颜色" className="flex flex-wrap items-center gap-1.5">
                  {QUICK_COLORS.map((quickColor) => {
                    const selected = editor.color.toUpperCase() === quickColor.value;
                    return <button key={quickColor.value} type="button" title={`${quickColor.label} ${quickColor.value}`}
                      aria-label={`${quickColor.label} ${quickColor.value}`} aria-pressed={selected}
                      onClick={() => setEditor((current) => updateManualEditor(current, { color: quickColor.value }))}
                      className={`size-6 rounded-full border border-line-strong transition-colors hover:ring-2 hover:ring-line-strong focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent-focus focus-visible:ring-offset-1 focus-visible:ring-offset-panel ${selected ? "ring-2 ring-accent-focus ring-offset-1 ring-offset-panel" : ""}`}
                      style={{ backgroundColor: quickColor.value }} />;
                  })}
                </div>
              </div>
            </div>

            <div className="grid shrink-0 gap-1.5">
              <div role="group" aria-label="字号" className="grid gap-1">
                <span className="font-medium">字号</span>
                <div className="grid grid-cols-2 gap-1 rounded-lg border border-line bg-canvas p-1">
                  {FONT_SIZE_OPTIONS.map((option) => <button key={option.value} type="button"
                    aria-pressed={editor.fontSize === option.value}
                    onClick={() => setEditor((current) => updateManualEditor(current, { fontSize: option.value }))}
                    className={`rounded-md border px-2.5 py-1 text-sm font-medium transition-colors disabled:cursor-not-allowed disabled:opacity-50 ${editor.fontSize === option.value ? selectedSegmentClass : idleSegmentClass}`}>
                    {option.label}
                  </button>)}
                </div>
              </div>
              <div role="group" aria-label="模式" className="grid gap-1">
                <span className="font-medium">模式</span>
                <div className="grid grid-cols-3 gap-1 rounded-lg border border-line bg-canvas p-1">
                  {MODE_OPTIONS.map((option) => <button key={option.value} type="button"
                    aria-pressed={editor.mode === option.value}
                    onClick={() => setEditor((current) => updateManualEditor(current, { mode: option.value }))}
                    className={`rounded-md border px-2.5 py-1 text-sm font-medium transition-colors disabled:cursor-not-allowed disabled:opacity-50 ${editor.mode === option.value ? selectedSegmentClass : idleSegmentClass}`}>
                    {option.label}
                  </button>)}
                </div>
              </div>
            </div>

            {editor.error && editor.error !== timeError && <p role="alert" className="shrink-0 rounded-lg border border-danger-line bg-danger-tint px-3 py-2.5 text-danger">{editor.error}</p>}

            <div className="mt-auto flex shrink-0 flex-wrap items-center gap-2 border-t border-line-subtle pt-2">
              <button type="submit" className={`${primaryActionClass} min-w-32`} disabled={!canAdd}>
                {editor.editingId ? "保存修改" : "添加到预览队列"}
              </button>
              {editor.editingId && <button type="button" className="secondary py-1.5" disabled={busy}
                onClick={() => setEditor(resetManualEntry)}>取消编辑</button>}
              <span className="ml-auto hidden text-xs font-normal text-ink-quiet sm:inline">Ctrl / ⌘ + Enter</span>
            </div>
          </fieldset>
        </form>

        <section aria-labelledby="manual-preview-title"
          className="flex min-h-0 min-w-0 flex-col gap-3 border-t border-line bg-canvas p-4 md:h-full md:overflow-hidden md:border-l md:border-t-0">
          <div className="flex shrink-0 items-center justify-between gap-3">
            <div>
              <h3 id="manual-preview-title" className="font-semibold">待添加预览</h3>
              <p className="mt-0.5 text-xs text-ink-muted">确认后会按以下内容创建快照</p>
            </div>
            <span className="rounded-full border border-line bg-panel px-2.5 py-1 text-xs font-medium tabular-nums text-ink-secondary">共 {editor.draft.length} 条</span>
          </div>

          {!editor.draft.length
            ? <div className="flex min-h-56 flex-1 flex-col items-center justify-center rounded-xl border border-dashed border-line-strong bg-panel px-4 py-8 text-center md:min-h-0">
              <p className="text-sm font-medium text-ink-secondary">还没有待添加的弹幕</p>
              <p className="mt-2 whitespace-nowrap text-xs leading-5 text-ink-muted">输入后按 <kbd className="rounded border border-line bg-canvas px-1.5 py-0.5 font-sans text-[0.7rem] text-ink-secondary">Ctrl / ⌘ + Enter</kbd> 快速添加</p>
            </div>
            : <ol aria-label="待添加弹幕列表" className="flex max-h-[min(24rem,calc(90vh_-_15rem))] min-h-0 flex-col gap-2 overflow-y-auto overscroll-contain pr-1">
              {editor.draft.map((item) => {
                const editing = item.id === editor.editingId;
                return <li key={item.id} aria-current={editing ? "true" : undefined}
                  className={`shrink-0 rounded-xl border p-3 transition-colors ${editing ? "border-accent-line bg-accent-tint ring-1 ring-accent-line" : "border-line bg-panel"}`}>
                  <div className="flex items-start justify-between gap-3">
                    <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                      <span className="rounded-md border border-line bg-canvas px-2 py-1 font-mono text-xs tabular-nums text-ink-secondary">{formatManualTime(item.time_ms)}</span>
                      {editing && <span className="rounded-full bg-accent-selected px-2 py-0.5 text-[0.7rem] font-semibold text-accent-strong">编辑中</span>}
                    </div>
                    <div className="flex shrink-0 gap-1">
                      <button type="button" className="secondary px-2 py-1 text-xs" disabled={busy}
                        onClick={() => setEditor((current) => beginManualEdit(current, item))}>编辑</button>
                      <button type="button" className="secondary px-2 py-1 text-xs text-danger hover:bg-danger-tint" disabled={busy}
                        onClick={() => setEditor((current) => deleteManualDraft(current, item.id))}>删除</button>
                    </div>
                  </div>
                  <div className="mt-2.5 min-w-0 max-w-full break-words">
                    <DanmakuText text={item.text} rgb={Number.parseInt(item.color.slice(1), 16)} fontSize={item.font_size} />
                  </div>
                  <div className="mt-2 flex flex-wrap gap-1.5">
                    <span className="rounded-full border border-line bg-panel-muted px-2 py-0.5 text-[0.7rem] text-ink-muted">{item.font_size} 号</span>
                    <span className="rounded-full border border-line bg-panel-muted px-2 py-0.5 text-[0.7rem] text-ink-muted">{modeLabel(item.mode)}</span>
                  </div>
                </li>;
              })}
            </ol>}
        </section>
      </div>

      <footer className="flex shrink-0 items-center justify-end gap-2 border-t border-line bg-panel px-5 py-2">
        <button type="button" className="secondary min-w-20 py-1.5" disabled={busy} onClick={close}>取消</button>
        <button type="button" className={`${primaryActionClass} min-w-24`} disabled={busy || !editor.draft.length}
          onClick={() => void save()}>{busy ? "正在创建快照…" : "创建快照"}</button>
      </footer>
    </div>
  </dialog>;
}
