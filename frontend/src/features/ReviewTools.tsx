import { useId, useMemo, useLayoutEffect, useRef, useState } from "react";
import {
  commitDedup, commitText, deriveSnapshot, Duplicate, exportFile, previewDedup, previewText,
  ReviewFilters, ReviewRow, ReviewTarget, Task, TextOptions, TextPreview,
} from "../api/workbench";
import { showModalDialog } from "../dialogLayer";
import { formatDuration } from "../formatDuration";
import { rootRemPx } from "../uiScale";
import { danmakuColorLabel, danmakuColorStyle, danmakuModeLabel } from "./DanmakuAppearance";

export function timeValue(hours: string, minutes: string, seconds: string) {
  if (!hours && !minutes && !seconds) return undefined;
  return Number(hours) * 3600000 + Number(minutes) * 60000 + Math.round(Number(seconds) * 1000);
}

function TimeFields({ label, prefix }: { label: string; prefix: string }) {
  return <fieldset className="grid min-w-0 grid-cols-[1fr_1fr_1.6fr] gap-1">
    <legend className="mb-1 font-medium">{label}</legend>
    {["时", "分", "秒"].map((unit, i) => <input key={unit} name={prefix + i} placeholder={unit}
      aria-label={label + unit} inputMode={i === 2 ? "decimal" : "numeric"}
      pattern={i === 2 ? "[0-5]?[0-9]([.][0-9]{1,3})?" : i === 1 ? "[0-5]?[0-9]" : "[0-9]{1,6}"}
      title={i === 2 ? "0 到 59 秒，最多三位小数" : i === 1 ? "0 到 59 分" : "请输入整小时"}
      className="min-w-0 w-full rounded-md border border-line-strong bg-panel px-2.5 py-2 text-sm tabular-nums" />)}
  </fieldset>;
}

type Choice = { name: string; rgb?: number };

function MultiFilter({ label, choices, selected, change }: {
  label: string; choices: Choice[]; selected: string[]; change: (names: string[]) => void;
}) {
  const [open, setOpen] = useState(false);
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const menu = useRef<HTMLDivElement>(null);
  const id = useId();
  const checked = new Set(selected);
  const all = choices.length > 0 && choices.every(c => checked.has(c.name));
  const summary = all ? "全部" : "未选择";
  const first = all ? undefined : choices.find(c => c.name === selected[0]);
  const suffix = !all && selected.length > 1 ? "…+" + (selected.length - 1) : "";

  useLayoutEffect(() => {
    if (!open) return;
    const position = () => {
      const rect = trigger.current!.getBoundingClientRect();
      const panel = menu.current!;
      const rem = rootRemPx();
      const edge = 0.625 * rem;
      const above = rect.top - edge;
      const below = window.innerHeight - rect.bottom - edge;
      const maxHeight = 16 * rem;
      const up = below < Math.min(panel.scrollHeight + 0.125 * rem, maxHeight) && above > below;
      panel.style.maxHeight = Math.min(maxHeight, up ? above : below) + "px";
      panel.style.left = Math.max(0.25 * rem,
        Math.min(rect.left, window.innerWidth - panel.offsetWidth - 0.375 * rem)) + "px";
      panel.style.top = (up ? rect.top - panel.offsetHeight - 0.25 * rem : rect.bottom + 0.25 * rem) + "px";
    };
    const outside = (e: Event) => {
      if (!root.current?.contains(e.target as Node)) setOpen(false);
    };
    position();
    document.addEventListener("pointerdown", outside, true);
    document.addEventListener("focusin", outside);
    window.addEventListener("resize", position);
    window.addEventListener("scroll", position, true);
    return () => {
      document.removeEventListener("pointerdown", outside, true);
      document.removeEventListener("focusin", outside);
      window.removeEventListener("resize", position);
      window.removeEventListener("scroll", position, true);
    };
  }, [open]);

  return <div ref={root} className="grid grid-cols-[3rem_minmax(0,1fr)] items-center gap-1"
    onKeyDown={e => {
      if (open && e.key === "Escape") {
        e.stopPropagation(); setOpen(false); trigger.current?.focus();
      }
    }}>
    <span>{label}</span>
    <button ref={trigger} type="button" aria-label={label} aria-expanded={open} aria-controls={id}
      title={first ? selected.join("、") : summary} onClick={() => setOpen(!open)}
      className="flex min-w-0 items-center rounded-md border border-line-strong px-2.5 py-2 text-left text-sm"
      style={first?.rgb !== undefined ? danmakuColorStyle(first.rgb) : undefined}>
      <span className="truncate">{first?.name ?? summary}</span>
      {suffix && <span className="shrink-0">{suffix}</span>}
      <span aria-hidden="true" className="ml-auto pl-1 text-xs">▾</span>
    </button>
    <div hidden={!open} ref={menu} role="group" aria-label={label + "选项"} id={id}
      className="fixed z-50 m-0 w-48 overflow-y-auto overscroll-contain rounded-md border border-line-strong bg-panel p-1 shadow-xl">
      <label className="flex cursor-pointer items-center gap-2 rounded px-2 py-1.5 hover:bg-panel-muted">
        <input type="checkbox" checked={all} disabled={!choices.length}
          onChange={e => change(e.target.checked ? choices.map(c => c.name) : [])} />全选
      </label>
      {choices.map(({ name, rgb }) => <label key={name}
        className="flex cursor-pointer items-center gap-2 rounded px-2 py-1 hover:bg-panel-muted">
        <input type="checkbox" checked={checked.has(name)} onChange={e =>
          change(e.target.checked ? [...selected, name] : selected.filter(n => n !== name))} />
        {rgb === undefined ? name : <span className="rounded px-2 py-0.5" style={danmakuColorStyle(rgb)}>■ {name}</span>}
      </label>)}
    </div>
  </div>;
}

export function ExtraFilters({ sources, rows, filter, filters = {}, busy }: {
  sources: string[]; rows: ReviewRow[]; filter: (changes: ReviewFilters) => void;
  filters?: ReviewFilters; busy: boolean;
}) {
  const [colorSelection, setColors] = useState<string[]>();
  const [modeSelection, setModes] = useState<string[]>();
  const [open, setOpen] = useState(false);
  const box = useRef<HTMLFieldSetElement>(null);
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const popover = useRef<HTMLDivElement>(null);
  const popoverId = useId();
  const { modes, colors } = useMemo(() => appearanceOptions(rows), [rows]);
  const selectedColors = colorSelection ?? Array.from(colors.keys());
  const selectedModes = modeSelection ?? Array.from(modes.keys());
  const activeCount = activeAdvancedFilterCount(filters);

  useLayoutEffect(() => {
    if (!open) return;
    const panel = popover.current!;
    const position = () => {
      const rect = trigger.current!.getBoundingClientRect();
      const rem = rootRemPx();
      const edge = 0.375 * rem;
      const below = window.innerHeight - rect.bottom - edge * 2;
      panel.style.maxHeight = Math.max(0, Math.min(34 * rem, below)) + "px";
      panel.style.left = Math.max(edge,
        Math.min(rect.left, window.innerWidth - panel.offsetWidth - edge)) + "px";
      panel.style.top = (rect.bottom + 0.25 * rem) + "px";
    };
    const outside = (event: Event) => {
      if (!root.current?.contains(event.target as Node)) setOpen(false);
    };
    const escape = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      event.stopPropagation();
      setOpen(false);
      trigger.current?.focus();
    };
    position();
    document.addEventListener("pointerdown", outside, true);
    document.addEventListener("focusin", outside);
    document.addEventListener("keydown", escape);
    window.addEventListener("resize", position);
    window.addEventListener("scroll", position, true);
    return () => {
      document.removeEventListener("pointerdown", outside, true);
      document.removeEventListener("focusin", outside);
      document.removeEventListener("keydown", escape);
      window.removeEventListener("resize", position);
      window.removeEventListener("scroll", position, true);
    };
  }, [open]);

  function appearanceOptions(items: ReviewRow[]) {
    const modes = new Map<string, Set<number>>();
    const colors = new Map<string, number>();
    for (const row of items) {
      const name = danmakuModeLabel(row.mode);
      if (!modes.has(name)) modes.set(name, new Set());
      modes.get(name)!.add(row.mode);
      colors.set(danmakuColorLabel(row.color_rgb).toUpperCase(), row.color_rgb ?? -1);
    }
    return { modes, colors };
  }
  function apply(reset: boolean) {
    const form = box.current!.form!;
    if (reset) {
      setColors(undefined);
      setModes(undefined);
      for (const field of Array.from(box.current!.querySelectorAll<HTMLInputElement>("input[name]"))) {
        if (field instanceof HTMLInputElement && field.type === "checkbox") field.checked = true;
        else field.value = "";
      }
    }
    if (!form.reportValidity()) return;
    const data = new FormData(form);
    const get = (name: string) => String(data.get(name) ?? "");
    const time = (p: string) => timeValue(get(p + 0), get(p + 1), get(p + 2));
    const selected = data.getAll("source").map(String);
    const sizes = data.getAll("size");
    filter({
      sources: selected.length === sources.length ? undefined : selected,
      match_none: !sizes.length || (!!sources.length && !selected.length) ||
        (!reset && (!selectedModes.length || !selectedColors.length)),
      start_ms: time("start"), end_ms: time("end"),
      font_size: sizes.length === 1 ? Number(sizes[0]) : undefined,
      modes: reset || selectedModes.length === modes.size ? undefined : selectedModes.flatMap(name => Array.from(modes.get(name)!)),
      colors: reset || selectedColors.length === colors.size ? undefined : selectedColors.map(name => colors.get(name)!),
    });
    setOpen(false);
  }
  return <div ref={root} className="relative"
    onKeyDown={(event) => {
      if (open && event.key === "Escape") {
        event.stopPropagation();
        setOpen(false);
        trigger.current?.focus();
      }
    }}>
    <button ref={trigger} type="button" aria-expanded={open} aria-controls={popoverId} disabled={busy}
      title={activeCount ? `已启用 ${activeCount} 项高级筛选条件` : "展开高级筛选条件"}
      onClick={() => setOpen((current) => !current)}
      className={`secondary flex items-center gap-1.5 whitespace-nowrap ${
        activeCount ? "border-accent-line bg-accent-tint text-accent-strong hover:bg-accent-selected" : ""
      }`}>
      <span>高级筛选</span>
      {activeCount > 0 && <span aria-label={`已启用 ${activeCount} 项`}
        className="inline-grid min-w-5 place-items-center rounded-full bg-accent-selected px-1.5 text-xs font-semibold tabular-nums">{activeCount}</span>}
      <span aria-hidden="true" className="text-xs">▾</span>
    </button>
    <div hidden={!open} ref={popover} id={popoverId} role="dialog" aria-label="高级筛选"
      className="review-filter-popover fixed z-50 overflow-y-auto overscroll-contain rounded-lg border border-line-strong bg-panel p-3 text-sm text-ink shadow-xl">
      <fieldset ref={box} disabled={busy} className="grid min-w-0 grid-cols-2 gap-x-4 gap-y-3">
        <div className="min-w-0 space-y-3">
          <div className="min-w-0">
            <div className="mb-1 font-medium">来源</div>
            <div className="max-h-24 space-y-0.5 overflow-x-hidden overflow-y-auto rounded-md border border-line bg-canvas p-1.5">
              {sources.map(name => <label key={name} title={name} className="flex items-center gap-1.5">
                <input type="checkbox" name="source" value={name} defaultChecked className="shrink-0" />
                <span className="truncate">{name}</span></label>)}
            </div>
          </div>
          <TimeFields label="生效起点" prefix="start" />
          <TimeFields label="生效终点" prefix="end" />
        </div>
        <div className="min-w-0 space-y-3">
          <div>
            <div className="mb-1 font-medium">字号</div>
            <div className="flex items-center gap-4">
              <label className="flex items-center gap-1.5"><input type="checkbox" name="size" value="18" defaultChecked /> 小</label>
              <label className="flex items-center gap-1.5"><input type="checkbox" name="size" value="25" defaultChecked /> 标准</label>
            </div>
          </div>
          <MultiFilter label="模式" choices={[...modes.keys()].map(name => ({ name }))}
            selected={selectedModes} change={setModes} />
          <MultiFilter label="颜色" choices={[...colors].map(([name, value]) => ({ name, rgb: value < 0 ? undefined : value }))}
            selected={selectedColors} change={setColors} />
        </div>
        <div className="col-span-2 flex justify-end gap-2 border-t border-line-subtle pt-3">
          <button type="button" className="secondary" onClick={() => apply(true)}>重置</button>
          <button type="button" className="primary" onClick={() => apply(false)}>应用</button>
        </div>
      </fieldset>
    </div>
  </div>;
}

export function activeAdvancedFilterCount(filters: ReviewFilters) {
  const keys = ["sources", "colors", "modes", "start_ms", "end_ms", "font_size", "mode", "color_rgb"] as const;
  return keys.filter((key) => filters[key] !== undefined).length + (filters.match_none ? 1 : 0);
}

const tools = ["导出弹幕", "批量替换", "弹幕去重", "另存为新快照"] as const;
type Tool = typeof tools[number];
type Props = {
  id: string; version: ReviewTarget; csrf: string; busy: boolean; filters: ReviewFilters;
  perform: (operation: () => Promise<void>, fallback: string) => Promise<void>;
  reload: () => void; onDerived?: (task: Task) => void;
  onReset?: () => void; resetDisabled?: boolean;
};

export function LocalTools(props: Props) {
  const [tool, setTool] = useState<Tool>();
  const [open, setOpen] = useState(false);
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const menu = useRef<HTMLDivElement>(null);
  const menuId = useId();

  useLayoutEffect(() => {
    if (!open) return;
    const panel = menu.current!;
    const position = () => {
      const rect = trigger.current!.getBoundingClientRect();
      const rem = rootRemPx();
      const edge = 0.375 * rem;
      panel.style.left = Math.max(edge,
        Math.min(rect.right - panel.offsetWidth, window.innerWidth - panel.offsetWidth - edge)) + "px";
      panel.style.top = (rect.bottom + 0.25 * rem) + "px";
      panel.style.maxHeight = Math.max(0, window.innerHeight - rect.bottom - edge * 2) + "px";
    };
    const outside = (event: Event) => {
      if (!root.current?.contains(event.target as Node)) setOpen(false);
    };
    const escape = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      event.stopPropagation();
      setOpen(false);
      trigger.current?.focus();
    };
    position();
    document.addEventListener("pointerdown", outside, true);
    document.addEventListener("focusin", outside);
    document.addEventListener("keydown", escape);
    window.addEventListener("resize", position);
    window.addEventListener("scroll", position, true);
    return () => {
      document.removeEventListener("pointerdown", outside, true);
      document.removeEventListener("focusin", outside);
      document.removeEventListener("keydown", escape);
      window.removeEventListener("resize", position);
      window.removeEventListener("scroll", position, true);
    };
  }, [open]);

  return <div ref={root} className="relative">
    <button ref={trigger} type="button" className="secondary whitespace-nowrap"
      aria-haspopup="menu" aria-expanded={open} aria-controls={menuId} disabled={props.busy}
      onClick={() => setOpen((current) => !current)}>批量工具 <span aria-hidden="true" className="text-xs">▾</span></button>
    <div ref={menu} id={menuId} role="menu" aria-label="批量工具" hidden={!open}
      className="fixed z-50 grid w-44 overflow-y-auto overscroll-contain rounded-md border border-line-strong bg-panel p-1 shadow-xl">
      {tools.map(t => <button key={t} type="button" role="menuitem" className="project-menu-item" disabled={props.busy}
        onClick={() => { setOpen(false); setTool(t); }}>{t}</button>)}
      <div role="separator" className="my-1 border-t border-line" />
      <button type="button" role="menuitem" className="project-menu-item text-danger"
        disabled={props.busy || props.resetDisabled}
        onClick={() => { setOpen(false); props.onReset?.(); }}>重置选择</button>
    </div>
    {tool && <ToolDialog {...props} tool={tool} close={() => setTool(undefined)} />}
  </div>;
}

function ToolDialog({ id, version, csrf, busy, perform, filters, reload, onDerived, tool, close }:
  Props & { tool: Tool; close: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [format, setFormat] = useState<"json" | "csv" | "tsv" | "txt">("json");
  const [options, setOptions] = useState<TextOptions>({
    ...version, filters, action: "replace", find: "", replacement: "", include_edited: false,
  });
  const [seconds, setSeconds] = useState("5");
  const [error, setError] = useState("");
  const [preview, setPreview] = useState<TextPreview | { token: string; pairs: Duplicate[] }>();
  const [key, setKey] = useState(() => crypto.randomUUID());
  const [limit, setLimit] = useState(50);
  const query = { ...version, filters, window_ms: Math.round(Number(seconds) * 1000) };
  useLayoutEffect(() => {
    const el = dialog.current!;
    showModalDialog(el);
    return () => el.close();
  }, []);

  function run(action: () => Promise<void>) {
    setError("");
    void perform(async () => {
      try { await action(); }
      catch (e) {
        setError(e instanceof Error ? e.message : "操作失败");
        throw e;
      }
    }, "操作失败");
  }

  function download(selected_only: boolean) {
    run(async () => {
      const file = await exportFile(id, { ...version, selected_only, format,
        original_time: false, original_text: false, compatible_only: false }, csrf);
      const link = document.createElement("a");
      link.href = URL.createObjectURL(file);
      link.download = "danmaku." + format;
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 30000);
      close();
    });
  }
  const changed = preview && ("pairs" in preview ? preview.pairs.length : preview.changed);
  return <dialog ref={dialog} aria-label={tool} onCancel={e => { e.preventDefault(); if (!busy) close(); }}
    onKeyDown={e => { if (e.key === "Escape") e.stopPropagation(); }}
    className="w-[calc(100%_-_2rem)] max-w-md rounded-xl border border-line bg-panel p-5 text-ink shadow-xl backdrop:bg-scrim">
    <h2 className="mb-4 text-lg font-semibold">{tool}{preview && "预览"}</h2>
    <fieldset className="space-y-4 text-sm" disabled={busy}>
      {preview ? "pairs" in preview ? <>
        <p>将取消勾选 {changed} 条，保留每组最早的弹幕。</p>
        <div className="max-h-64 space-y-2 overflow-auto break-all">
          {preview.pairs.slice(0, limit).map((p, i) => <div key={i}>{p.text}
            <p className="text-ink-muted">保留 {p.previous_source} {formatDuration(p.previous_ms)}</p>
            <p>取消勾选 {p.source} {formatDuration(p.time_ms)}</p></div>)}
          {preview.pairs.length > limit && <button className="secondary" onClick={() => setLimit(limit + 50)}>查看更多</button>}
        </div></> : <>
          <p>匹配 {preview.matched} 条，将替换 {changed} 条，涉及已有改写 {preview.conflicts} 条。</p>
          {Object.entries(preview.skipped).map(([why, n]) => <p key={why}>跳过 {n} 条 · {why}</p>)}
          <div className="max-h-64 space-y-2 overflow-auto whitespace-pre-wrap break-all">
            {preview.sample.map((r, i) => <p key={i}>{formatDuration(r.time_ms)} · {r.text} → {r.after}</p>)}
          </div></>
        : tool === "导出弹幕" ? <label className="field">导出格式
          <select value={format} onChange={e => setFormat(e.target.value as typeof format)}>
            {["json","csv","tsv","txt"].map(f => <option value={f} key={f}>{f.toUpperCase()}</option>)}
          </select></label>
        : tool === "另存为新快照" ? <p>将本次审核中已勾选的弹幕另存为新快照，应用改写和时间偏移。完成后自动选用新快照，原运行仍可查看。</p>
        : tool === "批量替换" ? <>
          <p>替换当前筛选结果中的文字，包含其他页。</p>
          <label className="field">查找<input maxLength={500} value={options.find} onChange={e => setOptions({...options, find:e.target.value})} /></label>
          <label className="field">替换为<input maxLength={500} placeholder="留空即删除" value={options.replacement} onChange={e => setOptions({...options, replacement:e.target.value})} /></label>
          <label><input type="checkbox" checked={options.include_edited} onChange={e => setOptions({...options, include_edited:e.target.checked})} /> 包含已有改写</label>
        </> : <>
          <p>在筛选结果中检查已勾选的相同弹幕，保留时间窗口内最早的一条。</p>
          <label className="field">时间窗口（秒）<input type="number" step="0.001" min="0" value={seconds} onChange={e => setSeconds(e.target.value)} /></label>
        </>}
      {error && <p role="alert" className="text-danger">{error}</p>}
      <div className="flex flex-wrap justify-end gap-2">
        {preview ? <>
          <button className="secondary" onClick={() => { setPreview(undefined); setError(""); setKey(crypto.randomUUID()); }}>返回</button>
          <button className="primary" disabled={!changed} onClick={() => run(async () => {
            if ("pairs" in preview) await commitDedup(id, query, csrf, preview.token, key);
            else await commitText(id, options, csrf, preview.token, key);
            close(); reload();
          })}>确认</button>
        </> : <>
          <button className="secondary" onClick={close}>取消</button>
          {tool === "导出弹幕" ? <>
            <button className="secondary" onClick={() => download(false)}>导出全部</button>
            <button className="primary" onClick={() => download(true)}>导出已勾选</button>
          </> : tool === "另存为新快照" ? <button className="primary" onClick={() => run(async () => {
            onDerived?.(await deriveSnapshot(id, version, csrf, key)); close();
          })}>确认另存</button> : <button className="primary"
            disabled={tool === "批量替换" ? !options.find : !seconds || Number(seconds) < 0}
            onClick={() => run(async () => setPreview(tool === "批量替换"
              ? await previewText(id, options, csrf) : await previewDedup(id, query, csrf)))}>预览</button>}
        </>}
      </div>
    </fieldset>
  </dialog>;
}
