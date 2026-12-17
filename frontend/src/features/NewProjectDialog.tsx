import { FormEvent, useLayoutEffect, useRef, useState } from "react";
import {
  ApiError, createPreloadProject, createProject, listPreloadParts, PreloadPart, Project, VideoPart,
} from "../api/workbench";
import { showModalDialog } from "../dialogLayer";
import { PreloadPicker, preloadPartKey } from "./PreloadPicker";
import { VideoPartPicker } from "./VideoPartPicker";

type CreateMode = "published" | "preload";
type PreloadState = "idle" | "loading" | "ready" | "error";

function errorMessage(error: unknown, fallback: string) {
  return error instanceof Error ? error.message : fallback;
}

function VideoIcon() {
  return <svg aria-hidden="true" viewBox="0 0 20 20" className="size-5" fill="none" stroke="currentColor" strokeWidth="1.6">
    <rect x="2.75" y="4.25" width="11.5" height="11.5" rx="2" />
    <path d="m14.25 8 3-1.75v7.5l-3-1.75" />
  </svg>;
}

function ClockIcon() {
  return <svg aria-hidden="true" viewBox="0 0 20 20" className="size-5" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round">
    <circle cx="10" cy="10" r="7" />
    <path d="M10 6.25V10l2.5 1.5" />
  </svg>;
}

function RefreshIcon() {
  return <svg aria-hidden="true" viewBox="0 0 16 16" className="size-3.5" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round">
    <path d="M13 6.25A5.5 5.5 0 1 0 13.25 10" />
    <path d="M13 2.75v3.5H9.5" />
  </svg>;
}

export function NewProjectDialog({ csrf, onClose, onCreated, onUnauthorized }: {
  csrf: string;
  onClose: () => void;
  onCreated: (project: Project) => void;
  onUnauthorized: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const busyRef = useRef(false);
  const preloadRequested = useRef(false);
  const preloadRequestId = useRef(0);
  const [mode, setMode] = useState<CreateMode>("published");
  const [part, setPart] = useState<VideoPart>();
  const [preloadState, setPreloadState] = useState<PreloadState>("idle");
  const [preloadEntries, setPreloadEntries] = useState<PreloadPart[]>([]);
  const [preloadError, setPreloadError] = useState("");
  const [selectedPreload, setSelectedPreload] = useState<string>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  useLayoutEffect(() => {
    const element = dialog.current!;
    showModalDialog(element);
    return () => { if (element.open) element.close(); };
  }, []);

  function close() {
    if (busyRef.current) return;
    dialog.current?.close();
    onClose();
  }

  function report(error: unknown, fallback: string) {
    if (error instanceof ApiError && error.status === 401) {
      onUnauthorized();
      return;
    }
    setError(errorMessage(error, fallback));
  }

  async function refreshPreload() {
    if (busyRef.current) return;
    const requestId = ++preloadRequestId.current;
    setPreloadState("loading");
    setPreloadError("");
    setError("");
    setSelectedPreload(undefined);
    try {
      const entries = await listPreloadParts();
      if (requestId !== preloadRequestId.current) return;
      setPreloadEntries(entries);
      setPreloadState("ready");
    } catch (error) {
      if (requestId !== preloadRequestId.current) return;
      setPreloadEntries([]);
      setPreloadState("error");
      if (error instanceof ApiError && error.status === 401) onUnauthorized();
      else setPreloadError(errorMessage(error, "读取定时发布稿件失败"));
    }
  }

  function changeMode(next: CreateMode) {
    if (busyRef.current || next === mode) return;
    setMode(next);
    setError("");
    if (next === "preload" && !preloadRequested.current) {
      preloadRequested.current = true;
      void refreshPreload();
    }
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busyRef.current) return;
    const selectedEntry = preloadEntries.find((entry) => preloadPartKey(entry) === selectedPreload);
    if (mode === "published" && !part) return;
    if (mode === "preload" && (!selectedEntry || selectedEntry.already_created)) return;

    busyRef.current = true;
    setBusy(true);
    setError("");
    try {
      const project = mode === "published"
        ? await createProject({ target_bvid: part!.bvid, target_page: part!.page }, csrf, "bilibili")
        : await createPreloadProject(selectedEntry!.part, csrf);
      onCreated(project);
      if (dialog.current?.open) dialog.current.close();
      onClose();
    } catch (error) {
      if (error instanceof ApiError && error.code === "preload_project_exists" && selectedEntry) {
        setPreloadEntries((entries) => entries.map((entry) => preloadPartKey(entry) === selectedPreload
          ? { ...entry, already_created: true } : entry));
        setSelectedPreload(undefined);
      }
      report(error, mode === "published" ? "创建项目失败" : "创建预装项目失败");
    } finally {
      busyRef.current = false;
      setBusy(false);
    }
  }

  const selectedEntry = preloadEntries.find((entry) => preloadPartKey(entry) === selectedPreload);
  const canCreate = !busy && (mode === "published" ? Boolean(part) : Boolean(selectedEntry && !selectedEntry.already_created));
  const modeCardClass = (active: boolean) => `flex min-h-24 items-start gap-3 rounded-xl border p-3 text-left transition-colors focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent-focus disabled:cursor-not-allowed disabled:opacity-60 ${active
    ? "border-accent-line bg-accent-tint"
    : "border-line bg-canvas hover:bg-panel-muted"}`;

  return <dialog ref={dialog} aria-labelledby="new-project-title" aria-busy={busy}
    onCancel={(event) => { event.preventDefault(); close(); }}
    onKeyDown={(event) => { if (event.key === "Escape") event.stopPropagation(); }}
    className="fixed inset-0 m-auto max-h-[calc(100dvh_-_2rem)] w-[calc(100%_-_2rem)] max-w-xl overflow-hidden rounded-xl border border-line bg-panel p-0 text-ink shadow-xl backdrop:bg-scrim">
    <form noValidate onSubmit={(event) => void submit(event)} className="flex max-h-[calc(100dvh_-_2rem)] min-h-0 flex-col">
      <header className="flex shrink-0 items-start justify-between gap-4 border-b border-line bg-panel px-5 py-3.5">
        <div className="min-w-0">
          <h2 id="new-project-title" className="text-lg font-semibold">新建项目</h2>
          <p className="mt-0.5 text-xs leading-5 text-ink-muted sm:text-sm">选择目标视频来源，支持已公开稿件或定时发布预装</p>
        </div>
        <button type="button" aria-label="关闭新建项目弹窗" title="关闭" disabled={busy} onClick={close}
          className="secondary grid size-8 shrink-0 place-items-center p-0 text-lg leading-none">×</button>
      </header>

      <div className="min-h-0 flex-1 space-y-4 overflow-y-auto overscroll-contain bg-canvas px-5 py-4">
        <div role="group" aria-label="创建方式" className="grid grid-cols-2 gap-3">
          <button type="button" aria-pressed={mode === "published"} disabled={busy}
            onClick={() => changeMode("published")} className={modeCardClass(mode === "published")}>
            <span className={`grid size-9 shrink-0 place-items-center rounded-lg border ${mode === "published"
              ? "border-accent-line bg-panel text-accent-strong"
              : "border-line-strong bg-panel text-ink-muted"}`}><VideoIcon /></span>
            <span className="min-w-0">
              <span className={`block font-semibold ${mode === "published" ? "text-accent-strong" : "text-ink"}`}>
                已公开视频（BV 号）
              </span>
              <span className="mt-1 block text-xs leading-5 text-ink-muted">输入目标视频 BV 号并读取分 P</span>
            </span>
          </button>
          <button type="button" aria-pressed={mode === "preload"} disabled={busy}
            onClick={() => changeMode("preload")} className={modeCardClass(mode === "preload")}>
            <span className={`grid size-9 shrink-0 place-items-center rounded-lg border ${mode === "preload"
              ? "border-warning-line bg-warning-tint text-warning"
              : "border-line-strong bg-panel text-ink-muted"}`}><ClockIcon /></span>
            <span className="min-w-0">
              <span className={`block font-semibold ${mode === "preload" ? "text-accent-strong" : "text-ink"}`}>
                预装弹幕（待公开）
              </span>
              <span className="mt-1 block text-xs leading-5 text-ink-muted">从创作中心读取定时发布稿件</span>
            </span>
          </button>
        </div>

        <section aria-label="已公开视频" className={mode === "published" ? "space-y-3" : "hidden"}>
          <div className="grid grid-cols-[minmax(0,1fr)_auto] items-end gap-3 [&>label:last-child]:col-span-2">
            <VideoPartPicker label="目标视频" part={part} disabled={busy} showLabels
              onPart={(next) => { setPart(next); setError(""); }} onError={(reason) => report(reason, "读取分 P 失败")} />
          </div>
        </section>

        <section aria-label="预装弹幕" className={mode === "preload" ? "space-y-3" : "hidden"}>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <p className="text-sm text-ink-secondary">从当前 B 站账号拉取已过审但尚未公开的稿件</p>
            <button type="button" className="secondary inline-flex shrink-0 items-center gap-1.5 px-3 py-1.5 text-xs"
              disabled={busy || preloadState === "loading"} onClick={() => void refreshPreload()}>
              <RefreshIcon />{preloadState === "loading" ? "正在读取…" : "刷新列表"}
            </button>
          </div>
          {preloadState === "loading" && <div role="status" className="grid min-h-28 place-items-center rounded-lg border border-line bg-canvas px-4 text-sm text-ink-muted">
            正在读取定时发布稿件…
          </div>}
          {preloadState === "error" && <div role="alert" className={`rounded-lg border px-4 py-3 text-sm ${preloadError
            ? "border-danger-line bg-danger-tint text-danger"
            : "border-line bg-panel-muted text-ink-muted"}`}>
            {preloadError || "请先登录 B 站账号后刷新列表。"}
          </div>}
          {preloadState === "ready" && (preloadEntries.length === 0
            ? <div className="rounded-lg border border-dashed border-line-strong bg-canvas px-4 py-8 text-center">
              <p className="font-medium text-ink">暂无待公开定时稿件</p>
              <p className="mt-1 text-xs leading-5 text-ink-muted">未找到已过审但尚未公开的视频，过审后点击「刷新列表」即可。</p>
            </div>
            : <PreloadPicker entries={preloadEntries} selected={selectedPreload} disabled={busy}
              onSelect={(key) => { setSelectedPreload(key); setError(""); }} />)}
        </section>

        {error && <p role="alert" className="rounded-lg border border-danger-line bg-danger-tint px-3.5 py-2.5 text-sm text-danger">
          {error}
        </p>}
      </div>

      <footer className="flex shrink-0 items-center justify-end gap-2 border-t border-line bg-panel px-5 py-3">
        <button type="button" className="secondary" disabled={busy} onClick={close}>取消</button>
        <button type="submit"
          className="primary min-w-24 disabled:border disabled:border-line disabled:bg-panel-muted disabled:text-ink-quiet disabled:opacity-100"
          disabled={!canCreate}>
          {mode === "published" ? "创建项目" : "创建预装项目"}
        </button>
      </footer>
    </form>
  </dialog>;
}
