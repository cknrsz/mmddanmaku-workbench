import { Tooltip } from "../components/Tooltip";
import { type ReactNode, useEffect, useRef, useState } from "react";
import {
  ApiError, DownloadSource, getVideoParts, listSnapshotPreview, mergeSnapshots, Project, SnapshotPreviewItem,
  SourceSnapshot, Task, taskActive, exportSnapshots, SnapshotExportFormat,
  VideoPart, controlTask, deleteTask, selectSnapshot,
} from "../api/workbench";
import { confirmDownloadDuration } from "../confirmDownloadDuration";
import { useQuestion } from "../components/QuestionDialog";
import { formatDuration } from "../formatDuration";
import { DanmakuText, danmakuModeLabel } from "./DanmakuAppearance";
import { Pagination } from "./Pagination";
import { ImportPanel } from "./ImportPanel";
import { ManualDanmakuDialog } from "./ManualDanmakuDialog";
import { VideoPartPicker } from "./VideoPartPicker";
import { taskStateLabel } from "./projectTasks";
import { canSaveSnapshotMerge, reconcileSnapshotSelection, toggleSnapshotSelection } from "../snapshotSelection";

export function Spinner() {
  return <span aria-hidden="true" className="mr-2 inline-block size-3 animate-spin rounded-full border-2
    border-current border-r-transparent motion-reduce:animate-none" />;
}

function SnapshotPreview({ projectId, snapshotIds, page, onPageChange, onUnauthorized }: {
  projectId: string; snapshotIds: string[]; page: number; onPageChange: (page: number) => void;
  onUnauthorized: () => void;
}) {
  const tableRegion = useRef<HTMLDivElement>(null);
  const [items, setItems] = useState<SnapshotPreviewItem[]>([]);
  const [totalPages, setTotalPages] = useState(0);
  const [retry, setRetry] = useState(0);
  const [pending, setPending] = useState(true);
  const [error, setError] = useState("");
  const showSources = snapshotIds.length > 1;

  useEffect(() => {
    const controller = new AbortController();
    setPending(true);
    setError("");
    setItems([]);
    setTotalPages(0);
    if (tableRegion.current) tableRegion.current.scrollTop = 0;
    listSnapshotPreview(projectId, [...snapshotIds].sort(), page, controller.signal).then((result) => {
      if (controller.signal.aborted) return;
      setItems(result.items);
      setTotalPages(Math.ceil(result.total_count / 100));
    }).catch((error: unknown) => {
      if (controller.signal.aborted) return;
      if (error instanceof ApiError && error.status === 401) onUnauthorized();
      else setError(error instanceof Error ? error.message : "读取弹幕失败");
    }).finally(() => {
      if (!controller.signal.aborted) setPending(false);
    });
    return () => controller.abort();
  }, [projectId, snapshotIds.join(":"), page, retry, onUnauthorized]);

  return <div className="flex min-h-0 flex-1 flex-col gap-3">
    {error && <p role="alert" className="shrink-0 text-sm text-danger">{error}</p>}
    <div className="snapshot-table-area min-h-0 flex-1">
      <div ref={tableRegion} role="region" aria-label="弹幕快照预览" tabIndex={0}
        className="max-h-full overflow-auto overscroll-contain rounded-lg border border-line">
        <table className={`w-full text-left text-sm ${showSources ? "min-w-[40rem]" : ""}`}>
          <thead className="sticky top-0 bg-panel-muted text-ink-secondary">
            <tr><th className="px-3 py-2">时间</th>{showSources && <th className="w-72 px-3 py-2">来源</th>}
              <th className="w-full px-3 py-2">弹幕</th>
              <th className="whitespace-nowrap px-3 py-2">模式</th></tr>
          </thead>
          <tbody className="divide-y divide-line-subtle">
            {items.map((item) => <tr key={`${item.snapshot_id}:${item.id}`}>
              <td className="whitespace-nowrap px-3 py-2 tabular-nums">{formatDuration(item.time_ms)}</td>
              {showSources && <td className="px-3 py-2 text-xs leading-5 text-ink-muted [overflow-wrap:anywhere]">
                <span className="block">{item.snapshot_name}</span>
                {item.source_name && item.source_name !== item.snapshot_name && <span className="mt-1 block">{item.source_name}</span>}
              </td>}
              <td className="px-3 py-2"><DanmakuText text={item.text} rgb={item.color_rgb} fontSize={item.font_size} /></td>
              <td className="whitespace-nowrap px-3 py-2">{danmakuModeLabel(item.mode)}</td>
            </tr>)}
          </tbody>
        </table>
        {(pending || error || items.length === 0) && <div className="px-3 py-2 text-sm text-ink-muted">
          {pending ? <span role="status">正在读取弹幕…</span>
            : error ? <button type="button" className="secondary" onClick={() => setRetry((value) => value + 1)}>
              重试读取
            </button> : "此快照没有弹幕"}
        </div>}
      </div>
    </div>
    {totalPages > 0 && <Pagination label="弹幕快照分页" page={Math.min(page, totalPages)} totalPages={totalPages}
      disabled={pending} onPageChange={onPageChange} />}
  </div>;
}

function downloadTitle(task: Task) {
  const source = task.checkpoint.source;
  if (source && "source_cid" in source) return `CID ${source.source_cid}`;
  if (source) return `${source.source_bvid} P${source.source_page}`;
  return `下载任务 #${task.creation_order}`;
}

function sameSelection(left: string[], right: string[]) {
  return left.length === right.length && left.every((id) => right.includes(id));
}

export function sourceDescription(s: SourceSnapshot) {
  if (s.range_kind === "merged") return "合并 · " + Object.values(s.member_names ?? {}).join("、");
  if (s.range_kind === "synthetic") return "合成";
  if ("kind" in s.part && s.part.kind === "review") return "审核另存";
  if ("kind" in s.part && s.part.kind === "manual") return "手动添加";
  if ("kind" in s.part) return (s.part.kind === "paste" ? "粘贴" : "文件") + " · " + s.part.format.toUpperCase();
  return "bvid" in s.part ? "视频" : "CID";
}

export function InputPanel({
  project, csrf, snapshots, task, downloads, targetPart, moreAttention,
  onDownload, onMerged, onResume, onUnauthorized, importSources, imports, moreImports, onTask, onDeleted, reload, selectedId,
}: {
  importSources: SourceSnapshot[]; imports: Task[]; moreImports: ReactNode; selectedId?: string;
  onTask: (task: Task) => void; onDeleted: (id: string) => void; reload: () => Promise<void>;
  project: Project; csrf: string; snapshots: SourceSnapshot[]; task?: Task; downloads: Task[]; targetPart?: VideoPart;
  moreAttention: ReactNode;
  onDownload: (source: DownloadSource) => Promise<Task | undefined>; onMerged: (snapshot: SourceSnapshot) => void;
  onResume: (task: Task) => Promise<void>; onUnauthorized: () => void;
}) {
  const { confirm } = useQuestion();
  const [rows, setRows] = useState<Array<{ id: number; inputType: "BV" | "CID"; cid: string; part?: VideoPart }>>(
    [{ id: 0, inputType: "BV", cid: "" }],
  );
  const [nextRowId, setNextRowId] = useState(1);
  const [rowTasks, setRowTasks] = useState<Record<number, string>>({});
  const [pendingRows, setPendingRows] = useState<number[]>([]);
  function updateRow(id: number, update: Partial<(typeof rows)[number]>) {
    setRows((current) => current.map((row) => row.id === id ? { ...row, ...update } : row));
  }
  const [sourceDialog, setSourceDialog] = useState<"import" | "manual">();
  const [selectedSnapshotIds, setSelectedSnapshotIds] = useState<string[]>(() =>
    reconcileSnapshotSelection([], snapshots, selectedId));
  const snapshotIdsKey = snapshots.map((snapshot) => snapshot.id).join(":");
  const selectedSnapshots = snapshots.filter((snapshot) => selectedSnapshotIds.includes(snapshot.id));
  const chosen = selectedSnapshots.filter((snapshot) => snapshot.range_kind !== "merged");
  const durations = chosen.flatMap((s) => s.part.duration_ms === null ? [] : [s.part.duration_ms]);
  const canMerge = canSaveSnapshotMerge(selectedSnapshotIds, snapshots);
  const canExportSnapshots = selectedSnapshots.length > 0 && selectedSnapshots.every((snapshot) => snapshot.state === "complete");
  const [previewPage, setPreviewPage] = useState(1);
  const [requestedPreviewId, setRequestedPreviewId] = useState("");
  const [snapshotMenuOpen, setSnapshotMenuOpen] = useState(false);
  const snapshotMenu = useRef<HTMLDivElement>(null);
  const snapshotTrigger = useRef<HTMLButtonElement>(null);
  const [exportMenuOpen, setExportMenuOpen] = useState(false);
  const exportMenu = useRef<HTMLDivElement>(null);
  const exportTrigger = useRef<HTMLButtonElement>(null);
  const [resuming, setResuming] = useState<string>();
  const [merging, setMerging] = useState(false);
  const [exporting, setExporting] = useState<SnapshotExportFormat>();
  const [error, setError] = useState("");
  const [dismissedError, setDismissedError] = useState<Task>();
  const pending = resuming !== undefined;
  const paused = downloads.filter((entry) => entry.state === "paused");
  const requestedSnapshotId = requestedPreviewId
    ? downloads.find((entry) => entry.id === requestedPreviewId)?.checkpoint.source_snapshot_id ?? requestedPreviewId
    : "";
  const taskError = pending || (task?.id === dismissedError?.id && task?.version === dismissedError?.version)
    ? null : task?.error;
  const errorText = error || (taskError && `${taskError.message}\n错误码 ${taskError.code}`);

  useEffect(() => {
    const available = new Set(snapshots.map((snapshot) => snapshot.id));
    if (requestedSnapshotId && available.has(requestedSnapshotId)) {
      setSelectedSnapshotIds([requestedSnapshotId]);
      setPreviewPage(1);
      setRequestedPreviewId("");
      return;
    }
    const next = reconcileSnapshotSelection(selectedSnapshotIds, snapshots, selectedId);
    if (!sameSelection(selectedSnapshotIds, next)) {
      setSelectedSnapshotIds(next);
      setPreviewPage(1);
    }
  }, [project.id, requestedSnapshotId, selectedId, snapshotIdsKey, selectedSnapshotIds]);

  useEffect(() => {
    if (!snapshotMenuOpen) return;
    function outside(event: PointerEvent) {
      if (event.target instanceof Node && !snapshotMenu.current?.contains(event.target)) setSnapshotMenuOpen(false);
    }
    document.addEventListener("pointerdown", outside, true);
    return () => document.removeEventListener("pointerdown", outside, true);
  }, [snapshotMenuOpen]);

  useEffect(() => {
    if (!exportMenuOpen) return;
    function outside(event: PointerEvent) {
      if (event.target instanceof Node && !exportMenu.current?.contains(event.target)) setExportMenuOpen(false);
    }
    document.addEventListener("pointerdown", outside, true);
    return () => document.removeEventListener("pointerdown", outside, true);
  }, [exportMenuOpen]);

  function viewSnapshot(snapshotId: string) {
    const exists = snapshots.some((snapshot) => snapshot.id === snapshotId);
    if (exists) {
      setSelectedSnapshotIds([snapshotId]);
      setRequestedPreviewId("");
    } else setRequestedPreviewId(snapshotId);
    setPreviewPage(1);
  }

  function toggleSnapshot(snapshotId: string) {
    setSelectedSnapshotIds((current) => toggleSnapshotSelection(current, snapshotId));
    setRequestedPreviewId("");
    setPreviewPage(1);
  }

  function report(error: unknown) {
    if (error instanceof ApiError && error.status === 401) onUnauthorized();
    else if (error instanceof ApiError) {
      const detail = error.code ? ` · 错误码 ${error.code}` : "";
      setError(`${error.message}\n本地 API HTTP ${error.status}${detail}`);
    }
    else setError(error instanceof Error ? error.message : "请求失败");
  }

  async function download(row?: (typeof rows)[number], resume?: Task) {
    const source = row?.inputType === "CID"
      ? (/^[1-9][0-9]{0,19}$/.test(row.cid) ? { source_cid: row.cid } : undefined)
      : (row?.part ? { source_bvid: row.part.bvid, source_page: row.part.page } : undefined);
    if (!resume && !source) return;
    if (row) setPendingRows((current) => [...current, row.id]);
    else setResuming(resume?.id);
    setError("");
    try {
      if (!resume && row?.inputType === "BV" && row.part) {
        const target = targetPart ?? (await getVideoParts(project.target_bvid, "bilibili"))
          .find((entry) => entry.page === project.target_page);
        if (!target) throw new Error("找不到项目的目标分 P，无法比较视频时长");
        if (!await confirmDownloadDuration(row.part.duration_ms, target.duration_ms, (message) => confirm({
          title: "源视频与目标视频时长不同", message, confirmLabel: "继续下载",
        }))) return;
      }
      setDismissedError(task);
      if (resume) {
        await onResume(resume);
        viewSnapshot(resume.id);
      } else if (source) {
        const download = await onDownload(source);
        if (!download) return;
        if (row) setRowTasks((current) => ({ ...current, [row.id]: download.id }));
        viewSnapshot(download.id);
      }
    } catch (error) {
      report(error);
    } finally {
      if (row) setPendingRows((current) => current.filter((id) => id !== row.id));
      else setResuming(undefined);
    }
  }

  async function remove(id: string, name: string) {
    if (!await confirm({ title: "删除来源或任务", message: `确定删除「${name}」？此操作无法撤销。`, confirmLabel: "删除" })) return;
    try {
      await deleteTask(id, csrf);
      onDeleted(id);
      setSelectedSnapshotIds((items) => {
        const remaining = items.filter((item) => item !== id);
        if (remaining.length) return remaining;
        const fallback = snapshots.find((snapshot) => snapshot.id === selectedId && snapshot.id !== id)
          ?? snapshots.find((snapshot) => snapshot.id !== id);
        return fallback ? [fallback.id] : [];
      });
      setPreviewPage(1);
      setError("");
      await reload();
    } catch (reason) { report(reason); }
  }

  async function merge() {
    if (!canMerge) return;
    setMerging(true);
    setError("");
    const ids = chosen.map((snapshot) => snapshot.id);
    try {
      let merged: SourceSnapshot;
      try {
        merged = await mergeSnapshots(project.id, ids, csrf, false, true);
      } catch (error) {
        if (!(error instanceof ApiError) || error.code !== "snapshot_duration_mismatch") throw error;
        if (!await confirm({
          title: "是否继续合并？", message: error.message, confirmLabel: "继续合并",
        })) return;
        merged = await mergeSnapshots(project.id, ids, csrf, true, true);
      }
      onMerged(merged);
      setSelectedSnapshotIds([merged.id]);
      setPreviewPage(1);
      setRequestedPreviewId("");
      setSnapshotMenuOpen(false);
      setExportMenuOpen(false);
    } catch (error) {
      report(error);
    } finally {
      setMerging(false);
    }
  }

  async function saveSnapshots(format: SnapshotExportFormat) {
    if (!canExportSnapshots || exporting) return;
    setExporting(format);
    setError("");
    try {
      const file = await exportSnapshots(project.id, selectedSnapshotIds, format, csrf);
      const link = document.createElement("a");
      link.href = URL.createObjectURL(file);
      link.download = `snapshot-danmaku.${format}`;
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 30000);
      setExportMenuOpen(false);
    } catch (reason) {
      report(reason);
    } finally {
      setExporting(undefined);
    }
  }

  return <section aria-label="弹幕来源" className="workflow-panel flex h-full min-h-full flex-col snapshot-layout-panel">
    <div className="flex shrink-0 flex-wrap gap-2">
      <button type="button" className="secondary" onClick={() => { setSourceDialog("import"); setError(""); }}>导入文件</button>
      <button type="button" className="secondary" onClick={() => { setSourceDialog("manual"); setError(""); }}>手动添加弹幕</button>
    </div>
    {sourceDialog === "import" && <ImportPanel projectId={project.id} csrf={csrf} onClose={() => setSourceDialog(undefined)}
      report={(reason) => reason ? report(reason) : setError("")}
      onResult={({ task, snapshot }) => {
        if (task) onTask(task);
        viewSnapshot(task?.id ?? snapshot?.id ?? "");
        void reload().catch(report);
      }} />}
    {sourceDialog === "manual" && <ManualDanmakuDialog projectId={project.id} csrf={csrf}
      onClose={() => setSourceDialog(undefined)} report={(reason) => reason ? report(reason) : setError("")}
      onResult={(snapshot) => {
        setSelectedSnapshotIds([snapshot.id]);
        setPreviewPage(1);
        setRequestedPreviewId("");
        void reload().catch(report);
      }} />}
    <div className="shrink-0 space-y-2">{rows.map((row, index) => {
      const rowTask = downloads.find((entry) => entry.id === rowTasks[row.id]);
      const rowPending = pendingRows.includes(row.id) || (!!rowTask && taskActive(rowTask));
      const valid = row.inputType === "CID" ? /^[1-9][0-9]{0,19}$/.test(row.cid) : !!row.part;
      return <form key={row.id} className={`grid items-end gap-3 ${row.inputType === "CID"
        ? "sm:grid-cols-[auto_auto_minmax(9rem,18rem)_auto] sm:justify-start"
        : "sm:grid-cols-2 lg:grid-cols-[auto_auto_minmax(9rem,1fr)_auto_minmax(10rem,1.5fr)_auto]"}`}
        onSubmit={(event) => { event.preventDefault(); void download(row); }}>
        <div className="flex h-10 w-8 items-center justify-center"><button type="button" aria-label={index === 0 ? "新增输入行" : `删除输入行 ${index + 1}`}
          title={index === 0 ? "新增输入行" : "删除输入行"}
          className="grid size-[1.375rem] place-items-center rounded-full border border-line-strong bg-panel text-ink-secondary shadow-sm transition-colors hover:border-accent-focus hover:bg-accent-tint hover:text-accent focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent-focus disabled:cursor-not-allowed disabled:opacity-40 disabled:hover:border-line-strong disabled:hover:bg-panel disabled:hover:text-ink-secondary"
          disabled={index === 0 ? rows.length >= 4 : rowPending}
          onClick={() => {
            if (index === 0) {
              setRows((current) => current.length >= 4 ? current : [...current, { id: nextRowId, inputType: "BV", cid: "" }]);
              setNextRowId((current) => current + 1);
            } else setRows((current) => current.filter((item) => item.id !== row.id));
          }}><svg aria-hidden="true" viewBox="0 0 16 16" className="size-3" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round">
            <path d="M3.5 8h9" />{index === 0 && <path d="M8 3.5v9" />}
          </svg></button></div>
        <div className="field"><span id={`input-type-${row.id}`} className={index === 0 ? "" : "sr-only"}>输入类型</span>
          <details className="input-type-menu" onKeyDown={(event) => {
            if (event.key === "Escape") { event.currentTarget.open = false; event.currentTarget.querySelector("summary")?.focus(); }
          }} onBlur={(event) => { if (!event.currentTarget.contains(event.relatedTarget)) event.currentTarget.open = false; }}>
            <summary aria-labelledby={`input-type-${row.id}`} aria-disabled={rowPending}
              onClick={(event) => { if (rowPending) event.preventDefault(); }}>{row.inputType}</summary>
            <div className="input-type-options">{(["BV", "CID"] as const).map((type) =>
              <Tooltip key={type} text={type === "BV" ? "视频的BV号" : "具体到分p的视频唯一标识，即使视频已删除仍能获取到弹幕"}>
                <button type="button" onClick={(event) => {
                  updateRow(row.id, { inputType: type }); setError("");
                  const menu = event.currentTarget.closest("details");
                  if (menu) { menu.open = false; menu.querySelector("summary")?.focus(); }
                }}>{type}</button>
              </Tooltip>)}</div>
          </details>
        </div>
        <div className={row.inputType === "BV" ? "contents" : "hidden"}>
          <VideoPartPicker label="源视频" showLabels={index === 0} initialBvid={index === 0 ? project.source_bvid ?? "" : ""} part={row.part}
            initialPage={index === 0 ? project.source_page : undefined}
            disabled={rowPending || row.inputType !== "BV"}
            onPart={(part) => { updateRow(row.id, { part }); setError(""); }} onError={report} />
        </div>
        {row.inputType === "CID" && <label className="field"><span className={index === 0 ? "" : "sr-only"}>源视频 CID 号</span>
          <input value={row.cid} inputMode="numeric" maxLength={20} disabled={rowPending}
            onChange={(event) => { updateRow(row.id, { cid: event.currentTarget.value.trim() }); setError(""); }} />
        </label>}
        <button className="primary whitespace-nowrap" disabled={!valid || rowPending}>
          {rowPending && <Spinner />}{rowPending ? "弹幕下载中" : "拉取弹幕"}
        </button>
      </form>;
    })}</div>
    {errorText && <p role="alert"
      className="shrink-0 whitespace-pre-wrap rounded-md border border-danger-line bg-danger-tint p-3 text-sm text-danger [overflow-wrap:anywhere]">
      {errorText}
    </p>}
    {(imports.length > 0 || moreImports) && <section aria-label="导入记录" className="shrink-0 space-y-2 text-sm">
      <h3 className="font-semibold">导入与另存记录</h3>
      {imports.map((entry) => <div key={entry.id} className="flex flex-wrap items-center gap-2">
        <span>{importSources.find((s) => s.id === entry.id)?.name ?? `导入任务 #${entry.creation_order}`} · {taskStateLabel(entry)}
          {" "}· {entry.progress.done} / {entry.progress.total} 条</span>
        {entry.error && <span className="text-danger">{entry.error.message}</span>}
        {taskActive(entry) && <button className="secondary" disabled={entry.state === "pausing"}
          onClick={() => void controlTask(entry, "pause", csrf).then(onTask).catch(report)}>暂停任务</button>}
        {entry.state === "paused" && <button className="secondary" onClick={() => void onResume(entry).catch(report)}>继续任务</button>}
        {["failed", "paused", "queued"].includes(entry.state) && <button className="secondary"
          onClick={() => void remove(entry.id, "导入任务")}>删除任务</button>}
      </div>)}
      {moreImports}
    </section>}
    {(paused.length > 0 || moreAttention) && <section aria-label="可继续的下载" className="shrink-0 space-y-2">
      <h3 className="font-semibold">可继续的下载</h3>
      {paused.map((entry) => <article key={entry.id} className="space-y-1 rounded-md border border-line p-3 text-sm">
        <h4 className="font-medium">{downloadTitle(entry)}</h4>
        <p className="text-ink-muted">已下载 {entry.checkpoint.completed_batches ?? 0} 段 · {entry.progress.done} 条弹幕</p>
        {entry.error && <p className="whitespace-pre-wrap break-words text-danger">
          {entry.error.message} · 错误码 {entry.error.code}
        </p>}
        <button type="button" className="secondary" disabled={pending}
          onClick={() => void download(undefined, entry)}>{resuming === entry.id ? "正在恢复…" : "继续下载"}</button>
      </article>)}
      {moreAttention}
    </section>}
    {!!snapshots.length && <section className="flex min-h-0 flex-1 flex-col gap-3 border-t border-line-subtle pt-4 text-sm" aria-label="弹幕快照">
      <div className="relative grid shrink-0 items-start gap-y-3 sm:grid-cols-2 sm:gap-x-0">
        <div aria-hidden="true" className="pointer-events-none absolute inset-y-0 left-1/2 hidden border-l border-line-subtle sm:block" />
        <div className="min-w-0">
          <h3 className="text-[1.2375rem] leading-7 font-semibold">弹幕快照</h3>
          <div className="mt-1 flex flex-wrap items-baseline gap-x-2 gap-y-1 text-ink-muted">
            <p className="min-w-0 break-words">{selectedSnapshots.length === 1
              ? selectedSnapshots[0].name : `已选 ${selectedSnapshots.length} 个快照`}</p>
            <span className="shrink-0 whitespace-nowrap">共 {selectedSnapshots.reduce(
              (total, snapshot) => total + snapshot.item_count, 0,
            )} 条弹幕</span>
          </div>
          {durations.length > 1 && <p className="mt-1 text-warning">已知片长相差 {formatDuration(Math.max(...durations) - Math.min(...durations))}</p>}
        </div>
        <div className="flex min-w-0 flex-wrap items-end gap-2 sm:pl-4" onKeyDown={(event) => {
          if (event.key === "Escape" && snapshotMenuOpen) {
            event.preventDefault();
            setSnapshotMenuOpen(false);
            snapshotTrigger.current?.focus();
          } else if (event.key === "Escape" && exportMenuOpen) {
            event.preventDefault();
            setExportMenuOpen(false);
            exportTrigger.current?.focus();
          }
        }}>
          <div ref={snapshotMenu} className="relative min-w-0 flex-1">
            <span id="snapshot-preview-label" className="field">查看快照</span>
            <button ref={snapshotTrigger} type="button" className="secondary flex w-full items-center justify-between gap-2"
              aria-labelledby="snapshot-preview-label snapshot-preview-value" aria-expanded={snapshotMenuOpen}
              aria-controls="snapshot-preview-options" onClick={() => { if (!snapshotMenuOpen) setSnapshotMenuOpen(true); }}>
              <span id="snapshot-preview-value" className="truncate">{selectedSnapshots.length === 1
                ? selectedSnapshots[0].name : `已选 ${selectedSnapshots.length} 个快照`}</span>
              <svg aria-hidden="true" viewBox="0 0 16 16" className="size-3 shrink-0" fill="none" stroke="currentColor" strokeWidth="1.7">
                <path d="m3.5 6 4.5 4.5L12.5 6" />
              </svg>
            </button>
            {snapshotMenuOpen && <div id="snapshot-preview-options" role="group" aria-label="选择要查看的快照"
              className="absolute inset-x-0 top-full z-20 mt-1 max-h-80 overflow-auto rounded-lg border border-line-strong bg-panel p-1 shadow-lg">
              <ul className="divide-y divide-line-subtle">
                {snapshots.map((snapshot) => {
                  const selected = selectedSnapshotIds.includes(snapshot.id);
                  return <li key={snapshot.id} className="flex items-start gap-1">
                    <button type="button" aria-pressed={selected} onClick={() => toggleSnapshot(snapshot.id)}
                      className={`min-w-0 flex-1 rounded-md px-2 py-2 text-left transition-colors ${selected
                        ? "bg-accent-tint text-ink" : "hover:bg-panel-muted"}`}>
                      <span className="block break-all">{snapshot.name}</span>
                      <span className="mt-1 block text-xs text-ink-muted">{sourceDescription(snapshot)} · {snapshot.item_count} 条
                        {snapshot.range_kind !== "merged" && (snapshot.part.duration_ms === null ? " · 片长未知"
                          : ` · ${formatDuration(snapshot.part.duration_ms)}`)}
                        {!!snapshot.outside_count && <span className="text-warning"> · {snapshot.outside_count} 条越界</span>}
                      </span>
                    </button>
                    <div className="flex shrink-0 items-center gap-1 py-2">
                      <button type="button" className="secondary px-2 text-xs" disabled={snapshot.id === selectedId} onClick={() => {
                        setError("");
                        void selectSnapshot(project.id, snapshot.id, csrf).then(() => {
                          viewSnapshot(snapshot.id); return reload();
                        }).catch(report);
                      }}>{snapshot.id === selectedId ? "当前输入" : "选用"}</button>
                      <button type="button" className="secondary px-2 text-xs"
                        onClick={() => void remove(snapshot.id, snapshot.name)}>删除</button>
                    </div>
                  </li>;
                })}
              </ul>
            </div>}
          </div>
          <button type="button" className="secondary shrink-0 whitespace-nowrap"
            disabled={!canMerge || merging}
            title={chosen.length !== selectedSnapshots.length ? "已合并的快照可以组合查看，但不能再次保存合并"
              : chosen.length < 2 ? "至少选择两个快照" : undefined}
            onClick={() => void merge()}>{merging ? "正在合并…" : "合并所选"}</button>
          <div ref={exportMenu} className="relative shrink-0">
            <button ref={exportTrigger} type="button" className="secondary whitespace-nowrap"
              disabled={!canExportSnapshots || !!exporting} aria-expanded={exportMenuOpen}
              aria-controls="snapshot-export-options"
              title={!selectedSnapshots.length ? "请先选择快照" : !canExportSnapshots ? "只能另存已完成的快照" : undefined}
              onClick={() => setExportMenuOpen((open) => !open)}>{exporting ? "正在另存…" : "快照另存为"}</button>
            {exportMenuOpen && <div id="snapshot-export-options" role="menu" aria-label="选择快照另存格式"
              className="absolute right-0 top-full z-30 mt-1 grid min-w-28 rounded-lg border border-line-strong bg-panel p-1 shadow-lg">
              {(["csv", "tsv", "json"] as const).map((format) => <button key={format} type="button" role="menuitem"
                className="project-menu-item" disabled={!!exporting} onClick={() => void saveSnapshots(format)}>
                {format.toUpperCase()}
              </button>)}
            </div>}
          </div>
        </div>
      </div>
      {!!selectedSnapshots.length && <SnapshotPreview projectId={project.id} snapshotIds={selectedSnapshots.map((snapshot) => snapshot.id)}
        page={previewPage} onPageChange={setPreviewPage} onUnauthorized={onUnauthorized} />}
    </section>}
  </section>;
}
