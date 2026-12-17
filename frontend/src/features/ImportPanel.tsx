import { type ChangeEvent, type DragEvent, useEffect, useLayoutEffect, useRef, useState } from "react";
import { confirmImport, ImportInput, ImportPreview, ImportResult, previewImport } from "../api/workbench";
import { showModalDialog } from "../dialogLayer";
import { DanmakuText, danmakuModeLabel } from "./DanmakuAppearance";
import { formatDuration } from "../formatDuration";

const FIELDS = ["time_ms", "text", "color", "font_size", "mode"] as const;
type ExampleFormat = "json" | "csv" | "tsv";
const EXAMPLE_FORMATS: ExampleFormat[] = ["json", "csv", "tsv"];

export const IMPORT_EXAMPLES: Record<ExampleFormat, string> = {
  json: [
    "{",
    '  "items": [',
    "    {",
    '      "time_ms": 3500,',
    '      "text": "开幕雷击",',
    '      "color": "#FFFFFF",',
    '      "font_size": 25,',
    '      "mode": 1',
    "    }",
    "  ]",
    "}",
  ].join("\n"),
  csv: "time_ms,text,color,font_size,mode\n3500,开幕雷击,#FFFFFF,25,1",
  tsv: "time_ms\ttext\tcolor\tfont_size\tmode\n3500\t开幕雷击\t#FFFFFF\t25\t1",
};

export function fileTypeLabel(fileName: string) {
  const match = fileName.match(/\.(csv|tsv|json)$/i);
  return match ? match[1].toUpperCase() : "文件";
}

export function formatFileSize(bytes: number) {
  if (!Number.isFinite(bytes) || bytes < 0) return "0 B";
  if (bytes < 1024) return `${Math.round(bytes)} B`;
  const units = ["KiB", "MiB", "GiB"];
  let value = bytes / 1024;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  const digits = value >= 100 ? 0 : value >= 10 ? 1 : 2;
  const formatted = value.toFixed(digits).replace(/\.?0+$/, "");
  return `${formatted} ${units[unit]}`;
}

async function copyToClipboard(text: string) {
  if (navigator.clipboard?.writeText) {
    await navigator.clipboard.writeText(text);
    return;
  }
  const textarea = document.createElement("textarea");
  textarea.value = text;
  textarea.setAttribute("readonly", "");
  textarea.style.position = "fixed";
  textarea.style.opacity = "0";
  document.body.appendChild(textarea);
  textarea.select();
  let copied = false;
  try {
    copied = document.execCommand("copy");
  } finally {
    textarea.remove();
  }
  if (!copied) throw new Error("复制失败");
}

function UploadIcon() {
  return <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8"
    strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" focusable="false" className="size-5">
    <path d="M12 16V4" />
    <path d="m7 9 5-5 5 5" />
    <path d="M5 15v3a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2v-3" />
  </svg>;
}

function ChevronIcon() {
  return <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8"
    strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" focusable="false" className="size-4">
    <path d="m6 9 6 6 6-6" />
  </svg>;
}

function CheckIcon() {
  return <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"
    strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" focusable="false" className="size-4 shrink-0">
    <path d="m5 12 4 4L19 6" />
  </svg>;
}

function AlertIcon() {
  return <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8"
    strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" focusable="false" className="mt-0.5 size-4 shrink-0">
    <path d="M12 9v4" />
    <path d="M12 17h.01" />
    <path d="M10.3 3.8 2.6 17a2 2 0 0 0 1.7 3h15.4a2 2 0 0 0 1.7-3L13.7 3.8a2 2 0 0 0-3.4 0Z" />
  </svg>;
}

function ExampleCode({ format }: { format: ExampleFormat }) {
  if (format === "tsv") {
    const [header, row] = IMPORT_EXAMPLES.tsv.split("\n").map((line) => line.split("\t"));
    return <table aria-label="TSV 示例" className="w-max border-collapse text-left font-mono text-xs text-ink-body">
      <thead>
        <tr>
          {header.map((value) => <th key={value} scope="col"
            className="whitespace-nowrap px-3 py-1 font-semibold text-ink-muted">{value}</th>)}
        </tr>
      </thead>
      <tbody>
        <tr className="border-t border-line-subtle">
          {row.map((value) => <td key={value}
            className="whitespace-nowrap px-3 py-1.5">{value}</td>)}
        </tr>
      </tbody>
    </table>;
  }
  return <pre className="font-mono text-xs leading-5 text-ink-body"><code>{IMPORT_EXAMPLES[format]}</code></pre>;
}

export function ImportPanel({ projectId, csrf, onResult, onClose, report }: {
  projectId: string; csrf: string;
  onResult: (result: ImportResult) => void; onClose: () => void; report: (error?: unknown) => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const copyTimer = useRef<number | undefined>(undefined);
  const [file, setFile] = useState<File>();
  const [preview, setPreview] = useState<ImportPreview>();
  const [independent, setIndependent] = useState(false);
  const [accept, setAccept] = useState(false);
  const [errorStart, setErrorStart] = useState(0);
  const [busy, setBusy] = useState(false);
  const [localError, setLocalError] = useState("");
  const [dragActive, setDragActive] = useState(false);
  const [fieldsOpen, setFieldsOpen] = useState(false);
  const [exampleFormat, setExampleFormat] = useState<ExampleFormat>("json");
  const [copyStatus, setCopyStatus] = useState<"idle" | "copied" | "failed">("idle");

  useLayoutEffect(() => {
    const element = dialog.current;
    showModalDialog(element);
    return () => { if (element?.open) element.close(); };
  }, []);

  useEffect(() => () => {
    if (copyTimer.current !== undefined) window.clearTimeout(copyTimer.current);
  }, []);

  function invalidate() {
    setPreview(undefined);
    setErrorStart(0);
    setAccept(false);
    setIndependent(false);
    setLocalError("");
    report();
  }

  function close() {
    if (!busy) onClose();
  }

  function chooseFile(next: File | undefined) {
    if (!next || busy) return;
    setFile(next);
    setDragActive(false);
    invalidate();
  }

  function removeFile() {
    if (busy) return;
    setFile(undefined);
    setDragActive(false);
    if (fileInput.current) fileInput.current.value = "";
    invalidate();
  }

  function openFilePicker() {
    if (busy || !fileInput.current) return;
    fileInput.current.value = "";
    fileInput.current.click();
  }

  function handleInputChange(event: ChangeEvent<HTMLInputElement>) {
    chooseFile(event.currentTarget.files?.[0]);
  }

  function handleDragOver(event: DragEvent<HTMLElement>) {
    if (busy) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "copy";
    setDragActive(true);
  }

  function handleDragLeave(event: DragEvent<HTMLElement>) {
    if (busy) return;
    const related = event.relatedTarget as Node | null;
    if (related && event.currentTarget.contains(related)) return;
    setDragActive(false);
  }

  function handleDrop(event: DragEvent<HTMLElement>) {
    event.preventDefault();
    if (busy) return;
    setDragActive(false);
    chooseFile(event.dataTransfer.files?.[0]);
  }

  function selectExample(format: ExampleFormat) {
    setExampleFormat(format);
    setCopyStatus("idle");
    if (copyTimer.current !== undefined) {
      window.clearTimeout(copyTimer.current);
      copyTimer.current = undefined;
    }
  }

  async function copyExample() {
    try {
      await copyToClipboard(IMPORT_EXAMPLES[exampleFormat]);
      setCopyStatus("copied");
    } catch {
      setCopyStatus("failed");
    }
    if (copyTimer.current !== undefined) window.clearTimeout(copyTimer.current);
    copyTimer.current = window.setTimeout(() => {
      setCopyStatus("idle");
      copyTimer.current = undefined;
    }, 1600);
  }

  async function submit(confirm: boolean) {
    if (busy || !file) return;
    setBusy(true);
    setLocalError("");
    report();
    try {
      const input: ImportInput = {
        projectId, csrf, body: file, options: file.name ? { filename: file.name } : {},
      };
      if (input.body.size > 10 * 1024 * 1024) throw new Error("导入内容超过 10 MiB");
      if (!confirm || !preview) {
        setPreview(await previewImport(input));
        return;
      }
      const storage = `danmaku:import:${preview.token}:${independent}:${accept}`;
      const key = sessionStorage.getItem(storage) ?? crypto.randomUUID();
      sessionStorage.setItem(storage, key);
      const result = await confirmImport(input, key, preview.token, independent, accept);
      sessionStorage.removeItem(storage);
      onResult(result);
      onClose();
    } catch (error) {
      setLocalError(error instanceof Error ? error.message : "导入失败");
    } finally {
      setBusy(false);
    }
  }

  const needsAccept = !!preview?.possible.length && (!preview.duplicate || independent);
  const encodingFailure = preview?.errors.some((issue) => issue.field === "encoding") ?? false;
  const mainDisabled = !preview
    ? busy || !file
    : busy || preview.errors.length > 0 || (needsAccept && !accept);
  const mainLabel = !preview
    ? (busy ? "正在校验…" : "校验文件")
    : (busy ? "正在提交…" : preview.duplicate && !independent ? "复用已有来源" : "确认导入");
  const fileType = file ? fileTypeLabel(file.name) : "";

  return <dialog ref={dialog} aria-labelledby="import-file-title" aria-busy={busy}
    onCancel={(event) => { event.preventDefault(); close(); }}
    onKeyDown={(event) => { if (event.key === "Escape") event.stopPropagation(); }}
    className="fixed inset-0 m-auto max-h-[calc(100dvh_-_2rem)] w-[calc(100%_-_2rem)] max-w-2xl overflow-hidden rounded-xl border border-line bg-panel p-0 text-ink shadow-xl backdrop:bg-scrim">
    <div className="flex max-h-[calc(100dvh_-_2rem)] min-h-0 flex-col">
      <header className="flex shrink-0 items-start justify-between gap-4 border-b border-line bg-panel px-5 py-3.5">
        <div className="min-w-0">
          <h2 id="import-file-title" className="text-lg font-semibold">导入文件</h2>
          <p className="mt-0.5 text-xs leading-5 text-ink-muted sm:text-sm">支持 CSV、TSV、JSON；程序自动识别格式和编码。</p>
        </div>
        <button type="button" aria-label="关闭导入弹窗" title="关闭" disabled={busy} onClick={close}
          className="secondary grid size-8 shrink-0 place-items-center p-0 text-lg leading-none">×</button>
      </header>
      <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-5 py-4">
        <fieldset disabled={busy} className="min-w-0 space-y-4 text-sm">
          <input ref={fileInput} type="file" aria-label="选择弹幕文件" className="sr-only" accept=".csv,.tsv,.json"
            onChange={handleInputChange} />
          {!file ? <button type="button" aria-label="点击选择或拖拽弹幕文件到此处"
            onClick={openFilePicker} onDragOver={handleDragOver} onDragLeave={handleDragLeave} onDrop={handleDrop}
            className={`flex w-full flex-col items-center justify-center gap-2.5 rounded-xl border border-dashed px-4 py-7 text-center transition-colors focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent-focus disabled:cursor-not-allowed disabled:opacity-60 ${dragActive
              ? "border-accent-focus bg-accent-tint"
              : "border-line-strong bg-canvas hover:border-accent-line hover:bg-panel-muted"}`}>
            <span className={`grid size-10 place-items-center rounded-full border transition-colors ${dragActive
              ? "border-accent-line bg-panel text-accent-strong"
              : "border-line bg-panel text-ink-muted"}`}>
              <UploadIcon />
            </span>
            <span className="text-sm font-medium text-ink">点击选择或拖拽弹幕文件到此处</span>
            <span className="text-xs leading-5 text-ink-muted">支持 CSV、TSV、JSON · 最多 10 MiB / 50,000 条</span>
          </button> : <div role="group" aria-label="已选择的文件"
            onDragOver={handleDragOver} onDragLeave={handleDragLeave} onDrop={handleDrop}
            className={`flex min-w-0 items-center gap-3 rounded-lg border px-3 py-2.5 transition-colors ${dragActive
              ? "border-accent-focus bg-accent-tint"
              : "border-line bg-canvas"}`}>
            <span aria-label={`文件类型 ${fileType}`}
              className="grid h-9 min-w-14 shrink-0 place-items-center rounded-md border border-accent-line bg-accent-tint px-2 font-mono text-xs font-semibold text-accent-strong">
              {fileType}
            </span>
            <div className="min-w-0 flex-1">
              <p className="truncate font-medium text-ink" title={file.name}>{file.name}</p>
              <p className="mt-0.5 text-xs text-ink-muted">{formatFileSize(file.size)}</p>
            </div>
            <div className="flex shrink-0 items-center gap-1.5">
              <button type="button" className="secondary px-2.5 py-1.5 text-xs" onClick={openFilePicker}>重新选择</button>
              <button type="button" className="rounded-md px-2 py-1.5 text-xs font-medium text-ink-muted hover:bg-danger-tint hover:text-danger focus-visible:outline-2 focus-visible:outline-accent-focus"
                onClick={removeFile}>移除</button>
            </div>
          </div>}

          <div className="overflow-hidden rounded-lg border border-line bg-canvas">
            <button type="button" id="import-field-requirements-trigger" aria-expanded={fieldsOpen}
              aria-controls="import-field-requirements" onClick={() => setFieldsOpen((open) => !open)}
              className="flex w-full items-center justify-between gap-3 px-3 py-2.5 text-left text-sm font-medium text-ink-secondary hover:bg-panel-muted focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-accent-focus">
              <span>查看字段要求</span>
              <span className={`text-ink-muted transition-transform duration-200 motion-reduce:transition-none ${fieldsOpen ? "rotate-180" : ""}`}>
                <ChevronIcon />
              </span>
            </button>
            <div id="import-field-requirements" aria-hidden={!fieldsOpen}
              className={`grid transition-[grid-template-rows,opacity] duration-200 ease-out motion-reduce:transition-none ${fieldsOpen
                ? "grid-rows-[1fr] opacity-100"
                : "pointer-events-none grid-rows-[0fr] opacity-0"}`}>
              <div className="min-h-0 overflow-hidden">
                <div className="space-y-4 border-t border-line px-3 py-3">
                  <section>
                    <h3 className="text-xs font-semibold text-ink">必填字段</h3>
                    <div className="mt-2 flex flex-wrap gap-1.5">
                      {FIELDS.map((field) => <code key={field}
                        className="rounded border border-line bg-panel-muted px-1.5 py-0.5 font-mono text-xs text-ink-body">{field}</code>)}
                    </div>
                    <p className="mt-2 text-xs leading-5 text-ink-muted">CSV、TSV 的表头和 JSON 的每个条目都必须完整提供以上 5 个字段。</p>
                  </section>
                  <section>
                    <h3 className="text-xs font-semibold text-ink">限制与编码</h3>
                    <p className="mt-2 text-xs leading-5 text-ink-muted">最多 10 MiB、50,000 条。程序会自动识别编码：UTF-8、UTF-16（带 BOM）、GB18030、Shift_JIS。</p>
                  </section>
                  <div className="overflow-hidden rounded-lg border border-line bg-panel">
                    <div className="flex flex-wrap items-center justify-between gap-2 border-b border-line bg-panel-muted px-2.5 py-2">
                      <div role="group" aria-label="示例格式" className="inline-flex rounded-md border border-line bg-canvas p-0.5">
                        {EXAMPLE_FORMATS.map((format) => <button key={format} type="button" tabIndex={fieldsOpen ? 0 : -1}
                          aria-pressed={exampleFormat === format} onClick={() => selectExample(format)}
                          className={`rounded-sm px-2.5 py-1 text-xs font-medium uppercase transition-colors focus-visible:outline-2 focus-visible:outline-accent-focus ${exampleFormat === format
                            ? "bg-panel text-accent-strong shadow-sm"
                            : "text-ink-muted hover:bg-panel-muted hover:text-ink"}`}>
                          {format.toUpperCase()}
                        </button>)}
                      </div>
                      <button type="button" tabIndex={fieldsOpen ? 0 : -1} onClick={() => void copyExample()}
                        className={`rounded-md px-2.5 py-1 text-xs font-medium transition-colors focus-visible:outline-2 focus-visible:outline-accent-focus ${copyStatus === "copied"
                          ? "bg-success-tint text-success"
                          : copyStatus === "failed"
                            ? "bg-danger-tint text-danger"
                            : "text-ink-secondary hover:bg-panel-muted hover:text-ink"}`}>
                        <span aria-live="polite">{copyStatus === "copied" ? "已复制" : copyStatus === "failed" ? "复制失败" : "复制示例"}</span>
                      </button>
                    </div>
                    <div role="region" aria-label="格式示例内容" className="overflow-x-auto bg-panel p-3">
                      <ExampleCode format={exampleFormat} />
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </div>

          {localError && <div role="alert" className="flex items-start gap-2.5 rounded-lg border border-danger-line bg-danger-tint px-3.5 py-3 text-danger">
            <AlertIcon />
            <p className="min-w-0 [overflow-wrap:anywhere] text-sm font-medium">{localError}</p>
          </div>}

          {preview && <div className="space-y-3">
            {preview.errors.length === 0 ? <div role="status" aria-label="校验结果"
              className="rounded-lg border border-success-line bg-success-tint px-3.5 py-3">
              <div className="flex items-center gap-2 text-success">
                <CheckIcon />
                <p className="font-semibold">文件校验通过</p>
              </div>
              <dl className={`mt-3 grid grid-cols-2 gap-2 border-t border-success-line pt-3 text-xs ${preview.blank_count > 0 ? "sm:grid-cols-5" : "sm:grid-cols-4"}`}>
                <div>
                  <dt className="text-ink-muted">格式</dt>
                  <dd className="mt-0.5 font-mono font-semibold text-ink">{preview.format?.toUpperCase() ?? "未识别"}</dd>
                </div>
                <div>
                  <dt className="text-ink-muted">编码</dt>
                  <dd className="mt-0.5 font-mono font-semibold text-ink">{preview.encoding?.toUpperCase() ?? "未识别"}</dd>
                </div>
                <div>
                  <dt className="text-ink-muted">总条数</dt>
                  <dd className="mt-0.5 font-mono font-semibold tabular-nums text-ink">{preview.total}</dd>
                </div>
                <div>
                  <dt className="text-ink-muted">有效条数</dt>
                  <dd className="mt-0.5 font-mono font-semibold tabular-nums text-ink">{preview.valid}</dd>
                </div>
                {preview.blank_count > 0 && <div>
                  <dt className="text-ink-muted">空行数</dt>
                  <dd className="mt-0.5 font-mono font-semibold tabular-nums text-ink">{preview.blank_count}</dd>
                </div>}
              </dl>
            </div> : <div className="overflow-hidden rounded-lg border border-danger-line bg-danger-tint">
              <div role="alert" className="flex items-start gap-2.5 px-3.5 py-3 text-danger">
                <AlertIcon />
                <div className="min-w-0 flex-1">
                  <p className="font-semibold">校验未通过</p>
                  <p className="mt-1 text-xs leading-5 text-ink-secondary">
                    {preview.format?.toUpperCase() ?? "未识别格式"} · {preview.encoding?.toUpperCase() ?? "未识别编码"}
                    {" · "}共 {preview.total} 条 · 有效 {preview.valid} 条 · 错误 {preview.errors.length} 条
                    {preview.blank_count > 0 && ` · 空行 ${preview.blank_count} 条`}
                  </p>
                  {encodingFailure && <p className="mt-2 font-medium text-danger">无法识别文件编码，请确认文件没有损坏。</p>}
                </div>
              </div>
              <ol aria-label="错误列表" className="max-h-44 space-y-1.5 overflow-y-auto border-t border-danger-line bg-panel p-2.5">
                {preview.errors.slice(errorStart, errorStart + 100).map((issue, index) => <li key={index}
                  className="grid gap-1.5 rounded-md border border-danger-line bg-danger-tint px-2.5 py-2 text-xs sm:grid-cols-[auto_auto_minmax(0,1fr)] sm:items-start sm:gap-2">
                  {issue.line !== null && <span className="w-fit rounded bg-panel px-1.5 py-0.5 font-mono font-semibold text-danger">
                    第 {issue.line} {preview.format === "json" ? "项" : "行"}
                  </span>}
                  <code className="w-fit rounded bg-panel px-1.5 py-0.5 font-mono text-ink-secondary">{issue.field}</code>
                  <span className="min-w-0 [overflow-wrap:anywhere] leading-5 text-ink-body">{issue.message}</span>
                </li>)}
              </ol>
              {preview.errors.length > 100 && <div className="flex items-center justify-between gap-2 border-t border-danger-line bg-panel px-2.5 py-2 text-xs text-ink-muted">
                <button type="button" className="secondary px-2 py-1" disabled={!errorStart}
                  onClick={() => setErrorStart(errorStart - 100)}>上一页</button>
                <span>错误 {errorStart + 1}–{Math.min(errorStart + 100, preview.errors.length)}</span>
                <button type="button" className="secondary px-2 py-1" disabled={errorStart + 100 >= preview.errors.length}
                  onClick={() => setErrorStart(errorStart + 100)}>下一页</button>
              </div>}
            </div>}

            {preview.outside_count > 0 && <div role="status"
              className="flex items-start gap-2.5 rounded-lg border border-warning-line bg-warning-tint px-3.5 py-3 text-warning">
              <AlertIcon />
              <p className="text-sm font-medium">{preview.outside_count} 条超出目标片长，发送前请调整偏移或取消勾选。</p>
            </div>}

            {preview.duplicate && <section className="rounded-lg border border-warning-line bg-warning-tint px-3.5 py-3">
              <div className="flex items-start gap-2.5 text-warning">
                <AlertIcon />
                <div className="min-w-0">
                  <h3 className="font-semibold text-ink">已有相同来源</h3>
                  <p className="mt-0.5 break-words text-xs leading-5 text-ink-secondary">已有相同来源「{preview.duplicate}」，默认复用。</p>
                </div>
              </div>
              <label className="mt-3 flex cursor-pointer items-start gap-2.5 rounded-md border border-warning-line bg-panel px-3 py-2 text-xs leading-5 text-ink-body hover:bg-panel-muted">
                <input type="checkbox" className="mt-0.5 size-3.5 shrink-0" checked={independent}
                  onChange={(event) => setIndependent(event.target.checked)} />
                <span>作为独立来源导入，可能重复发送</span>
              </label>
            </section>}

            {needsAccept && <section className="rounded-lg border border-warning-line bg-warning-tint px-3.5 py-3">
              <div className="flex items-start gap-2.5 text-warning">
                <AlertIcon />
                <div className="min-w-0">
                  <h3 className="font-semibold text-ink">确认疑似重复</h3>
                  <p className="mt-0.5 break-words text-xs leading-5 text-ink-secondary">与「{preview.possible.join("、")}」可能重复，确认另存并保留旧记录。</p>
                </div>
              </div>
              <label className="mt-3 flex cursor-pointer items-start gap-2.5 rounded-md border border-warning-line bg-panel px-3 py-2 text-xs leading-5 text-ink-body hover:bg-panel-muted">
                <input type="checkbox" className="mt-0.5 size-3.5 shrink-0" checked={accept}
                  onChange={(event) => setAccept(event.target.checked)} />
                <span>确认另存并保留旧记录</span>
              </label>
            </section>}

            {preview.sample.length > 0 && <section className="overflow-hidden rounded-lg border border-line bg-panel">
              <div className="flex items-center justify-between gap-2 border-b border-line bg-canvas px-3 py-2">
                <h3 className="text-xs font-semibold text-ink-secondary">内容预览</h3>
                <span className="text-xs text-ink-muted">显示前 {preview.sample.length} 条</span>
              </div>
              <ol className="max-h-52 divide-y divide-line overflow-y-auto">
                {preview.sample.map((row, index) => <li key={index} className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1.5 px-3 py-2">
                  <span className="font-mono text-xs tabular-nums text-ink-muted">{formatDuration(row.time_ms)}</span>
                  <span className="text-xs text-ink-muted">{row.font_size} 号 · {danmakuModeLabel(row.mode)}</span>
                  <DanmakuText text={row.text} rgb={typeof row.color === "number" ? row.color : null} fontSize={row.font_size} />
                </li>)}
              </ol>
            </section>}
          </div>}
        </fieldset>
      </div>
      <footer className="flex shrink-0 items-center justify-end gap-2 border-t border-line bg-panel px-5 py-3">
        <button type="button" className="secondary" disabled={busy} onClick={close}>取消</button>
        <button type="button" disabled={mainDisabled} onClick={() => void submit(!!preview)}
          className="primary min-w-24 shadow-sm disabled:border disabled:border-line disabled:bg-panel-muted disabled:text-ink-muted disabled:opacity-100 disabled:shadow-none">
          {mainLabel}
        </button>
      </footer>
    </div>
  </dialog>;
}
