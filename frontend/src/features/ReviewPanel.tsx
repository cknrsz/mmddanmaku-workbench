import { ExtraFilters, LocalTools } from "./ReviewTools";
import { Tooltip } from "../components/Tooltip";
import { FormEvent, ReactNode, useEffect, useLayoutEffect, useRef, useState } from "react";
import {
  AnalysisRun, analysisReviewable, ApiError, FilterDecision, getAnalysisRun, listReviewableRuns, loadReviewResults,
  ReviewCue, ReviewFilters, resetReview, ReviewReady, ReviewResults, ReviewRow, updateReview, updateReviewOffset,
  updateReviewSelection, Task, updateReviewText,
} from "../api/workbench";
import { useQuestion } from "../components/QuestionDialog";
import { formatDuration } from "../formatDuration";
import { danmakuColorLabel, danmakuModeLabel, DanmakuText } from "./DanmakuAppearance";
import { Pagination } from "./Pagination";

const REVIEW_PAGE_SIZE = 100;

export function reviewPageItems<T>(items: T[], page: number, pageSize = REVIEW_PAGE_SIZE) {
  const totalPages = Math.max(1, Math.ceil(items.length / pageSize));
  const currentPage = Math.min(Math.max(1, page), totalPages);
  return { items: items.slice((currentPage - 1) * pageSize, currentPage * pageSize), currentPage, totalPages };
}

function categoryLabel(row: ReviewRow) {
  if (row.checkbox_type === 4) return "UP 主弹幕";
  const cls = row.classification;
  if (cls?.result_kind === "generic_filter") {
    if (cls.decision === "keep") return "保留";
    if (cls.decision === "exclude") return "排除";
    if (cls.decision === "review") return "待人工核对";
    return "未分类";
  }
  if (cls?.category === "translation") return "翻译";
  if (cls?.category === "other") return "其他";
  return "未分类";
}

const diagnosticLabels: Record<string, string> = {
  needs_review: "待人工核对",
  translation_request: "求翻译或缺字幕",
  subtitle_or_translation_topic: "字幕或翻译话题",
};

function diagnosticLabel(row: ReviewRow) {
  if (row.classification?.result_kind === "generic_filter") {
    return null;
  }
  const diagnostic = row.classification?.diagnostic;
  if (diagnostic === "needs_review" && row.evidence_cues.length === 0) {
    return "待人工核对 · 缺少字幕依据";
  }
  return diagnostic ? diagnosticLabels[diagnostic] ?? diagnostic : null;
}

function CueList({ cues, empty }: { cues: ReviewCue[]; empty: string }) {
  return cues.length ? <ul className="space-y-2">
    {cues.map((cue) => <li key={cue.id}>
      <div className="text-xs tabular-nums text-ink-muted">
        {cue.id.startsWith("ja:") ? "外语 · " : cue.id.startsWith("zh:") ? "中文 · " : ""}
        {formatDuration(cue.start_ms)} – {formatDuration(cue.end_ms)}
      </div>
      <div className="whitespace-pre-wrap break-words">{cue.plaintext}</div>
    </li>)}
  </ul> : <p className="text-ink-muted">{empty}</p>;
}

export function ReviewDetails({ row, analysisSkipped }: { row: ReviewRow | undefined; analysisSkipped: boolean }) {
  const diagnostic = row && diagnosticLabel(row);
  return <aside aria-label="审核依据" className="flex h-full min-h-0 min-w-0 flex-col bg-canvas text-sm">
    <div className="flex shrink-0 items-center border-b border-line px-3.5 py-2">
      <h4 className="font-semibold text-ink-secondary">审核依据</h4>
    </div>
    <div className="min-h-0 flex-1 space-y-4 overflow-auto overscroll-contain p-3.5">
      {row ? <>
        <div className="space-y-1 rounded-md border border-line bg-panel p-2.5">
          <p className="[overflow-wrap:anywhere] font-medium">
            <DanmakuText text={row.text} rgb={row.color_rgb} fontSize={row.font_size} />
          </p>
          <p className="text-ink-muted">
            字号 {row.font_size} · 色号 {danmakuColorLabel(row.color_rgb)} · 类型 {danmakuModeLabel(row.mode)}
          </p>
          <p>{categoryLabel(row)} · {row.selection_source === "manual" ? "人工选择"
            : analysisSkipped ? "默认选择" : "建议选择"}</p>
          {diagnostic && <p className="break-words text-warning">{diagnostic}</p>}
          {row.classification?.reason && <p className="break-words">{row.classification.reason}</p>}
        </div>
        <div className="space-y-2">
          <h5 className="font-medium">同期字幕</h5>
          <CueList cues={row.nearby_cues} empty="附近没有字幕" />
        </div>
        <div className="space-y-2">
          <h5 className="font-medium">分类依据字幕</h5>
          <CueList cues={row.evidence_cues} empty={row.classification?.diagnostic === "needs_review"
            ? "没有可定位的分类依据字幕" : "没有引用字幕"} />
        </div>
      </> : <p className="text-ink-muted">选择一条弹幕查看依据。</p>}
    </div>
  </aside>;
}

export function ReviewCategoryOptions({
  hasNeedsReview, genericFilter = false,
}: {
  hasNeedsReview: boolean; genericFilter?: boolean;
}) {
  if (genericFilter) {
    return <>
      <option value="">全部</option>
      <option value="keep">保留</option>
      <option value="exclude">排除</option>
      <option value="review">待人工核对</option>
    </>;
  }
  return <>
    <option value="">全部</option>
    <option value="translation">翻译</option>
    {hasNeedsReview && <option value="needs_review">待人工核对</option>}
    <option value="other">其他</option>
  </>;
}

function ReviewRunSelection({ runs, runId, loading, cursor, onSelect, onLoadMore }: {
  runs: AnalysisRun[]; runId: string; loading: boolean; cursor: string | null;
  onSelect: (runId: string) => void; onLoadMore: () => void;
}) {
  const nameCounts = new Map<string, number>();
  for (const run of runs) nameCounts.set(run.name, (nameCounts.get(run.name) ?? 0) + 1);
  const namesSeen = new Map<string, number>();
  const selectedRun = runs.find((run) => run.id === runId);
  return <div className="flex min-w-0 items-center gap-1.5">
    <label className="flex min-w-0 items-center gap-1.5 text-sm font-medium">
      <span className="whitespace-nowrap">分析运行</span>
      <select aria-label="分析运行" title={selectedRun?.name ?? "选择运行"} value={runId} disabled={loading}
        onChange={(event) => onSelect(event.currentTarget.value)}
        className="w-[min(24rem,42vw)] min-w-0 max-w-[24rem] truncate rounded-md border border-line-strong bg-panel px-2.5 py-2 text-sm text-ink disabled:opacity-50">
        <option value="">选择运行</option>
        {runs.map((run) => {
          const index = (namesSeen.get(run.name) ?? 0) + 1;
          namesSeen.set(run.name, index);
          return <option key={run.id} value={run.id}>
            {run.name}{(nameCounts.get(run.name) ?? 0) > 1 && ` · 第 ${index} 份`}
          </option>;
        })}
      </select>
    </label>
    {cursor && <button type="button" className="secondary shrink-0 whitespace-nowrap" disabled={loading}
      onClick={onLoadMore}>更多运行</button>}
  </div>;
}

function ReviewTable({ projectId, runId, analysisSkipped, genericFilter, csrf, sendInQueue, runSelection, onUnauthorized, onPreview, onDerived }: {
  projectId: string; runId: string; analysisSkipped: boolean; genericFilter: boolean; csrf: string; sendInQueue: boolean;
  runSelection: ReactNode;
  onUnauthorized: () => void;
  onDerived?: (task: Task) => void;
  onPreview: (ready: ReviewReady) => Promise<void>;
}) {
  const { choose, confirm, prompt } = useQuestion();
  const [filters, setFilters] = useState<ReviewFilters>({});
  const [search, setSearch] = useState("");
  const [allRows, setAllRows] = useState<ReviewRow[]>([]);
  const [results, setResults] = useState<ReviewResults>();
  const scrollBox = useRef<HTMLDivElement | null>(null);
  const offsetEdited = useRef(false);
  const [focused, setFocused] = useState<string>();
  const [refresh, setRefresh] = useState(0);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const savingRef = useRef(false);
  const [page, setPage] = useState(1);
  const [loadError, setLoadError] = useState("");
  const [saveError, setSaveError] = useState("");
  const [detailsOpen, setDetailsOpen] = useState(() => !analysisSkipped);
  const busy = loading || saving;

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setLoadError("");
    loadReviewResults(projectId, runId, filters, controller.signal).then((result) => {
      if (controller.signal.aborted) return;
      if (!Object.keys(filters).length) setAllRows(result.items);
      setResults(result);
      setPage((current) => Math.min(current, Math.max(1, Math.ceil(result.items.length / REVIEW_PAGE_SIZE))));
      setFocused((current) => result.items.some((row) => row.item_id === current)
        ? current : result.items[0]?.item_id);
    }).catch((error: unknown) => {
      if (controller.signal.aborted) return;
      if (error instanceof ApiError && error.status === 401) onUnauthorized();
      else setLoadError(error instanceof Error ? error.message : "读取审核数据失败");
    }).finally(() => {
      if (!controller.signal.aborted) setLoading(false);
    });
    return () => controller.abort();
  }, [projectId, runId, filters, refresh, onUnauthorized]);

  function filter(changes: ReviewFilters) {
    setLoading(true);
    setSaveError("");
    if (scrollBox.current) scrollBox.current.scrollTop = 0;
    setFilters({ ...filters, ...changes });
    setPage(1);
  }

  function reloadReview() {
    setLoading(true);
    setRefresh((value) => value + 1);
  }

  async function saveReview(operation: () => Promise<void>, fallback: string) {
    if (savingRef.current) return;
    setSaveError("");
    savingRef.current = true;
    setSaving(true);
    try {
      await operation();
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) onUnauthorized();
      else setSaveError(error instanceof Error ? error.message : fallback);
    } finally {
      savingRef.current = false;
      setSaving(false);
    }
  }

  async function save(itemId: string, selected: boolean) {
    if (!results || busy || loadError) return;
    await saveReview(async () => {
      setSaveError("");
      const commit = await updateReview(projectId, runId, [itemId], selected, csrf);
      const keepChanged = filters.selected === undefined || filters.selected === selected;
      const items = keepChanged
        ? results.items.map((item) => item.item_id === itemId
          ? { ...item, selected, selection_source: "manual" as const } : item)
        : results.items.filter((item) => item.item_id !== itemId);
      setResults({ ...results, items, selected_count: commit.selected_count });
      setPage((current) => Math.min(current, Math.max(1, Math.ceil(items.length / REVIEW_PAGE_SIZE))));
      setFocused((current) => items.some((item) => item.item_id === current) ? current : items[0]?.item_id);
    }, "保存审核选择失败");
  }

  async function toggleSelection() {
    if (!results || busy || loadError || !rows.length) return;
    if (!await confirm({
      title: `${selectionLabel}？`,
      message: `仅${allSelected ? "取消勾选" : "勾选"}符合当前过滤条件的全部 ${rows.length} 条弹幕，涵盖所有页。`
        + (filters.q ? ` 当前搜索词为「${filters.q}」。` : ""),
      confirmLabel: selectionLabel,
    })) return;
    await saveReview(async () => {
      setSaveError("");
      const commit = await updateReviewSelection(projectId, runId, filters, !allSelected, csrf);
      if (commit.changed_count) reloadReview();
    }, "保存批量审核选择失败");
  }

  async function editText(item: ReviewRow) {
    if (!results || busy || loadError) return;
    setFocused(item.item_id);
    let text: string | null = null;
    if (!item.text_edited) {
      const original = item.text.replace(/\r\n?/g, "\n");
      text = await prompt({
        title: "修改弹幕",
        initialValue: original,
        multiline: true,
        confirmLabel: "保存",
      });
      if (text === null || text === original) return;
      if (!text.trim()) {
        setSaveError("弹幕内容不能为空。");
        return;
      }
    }
    setSaveError("");
    await saveReview(async () => {
      const commit = await updateReviewText(projectId, runId, item.item_id, text, csrf);
      if (commit.changed_count) reloadReview();
    }, item.text_edited ? "撤销弹幕修改失败" : "保存弹幕内容失败");
  }

  async function saveOffset(item: ReviewRow, edit: HTMLInputElement) {
    if (!offsetEdited.current) return;
    offsetEdited.current = false;
    const value = edit.value.trim();
    const offset = Number(value);
    edit.value = String(item.offset_ms);
    if (!results || busy || loadError) return;
    if (!/^[+-]?\d+$/.test(value) || !Number.isSafeInteger(offset)) {
      setSaveError("请输入有效的整数毫秒偏移。");
      return;
    }
    setSaveError("");
    const applyToFollowing = await choose({
      title: "将偏移应用到此条及之后的弹幕？",
      message: "范围按原始时间排序，包含筛选隐藏的条目。",
      confirmLabel: "应用到后续",
      alternativeLabel: "仅保存此条",
    });
    if (applyToFollowing === null) return;
    await saveReview(async () => {
      const commit = await updateReviewOffset(
        projectId, runId, item.item_id, offset, applyToFollowing, csrf,
      );
      if (commit.changed_count) reloadReview();
    }, "保存弹幕偏移失败");
  }

  async function reset() {
    if (!results || busy || loadError) return;
    if (!await confirm({
      title: analysisSkipped ? "重置全部人工选择？" : "重置当前分析运行的全部人工选择？",
      message: analysisSkipped ? "所有弹幕将恢复为勾选状态。" : "所有条目将恢复为默认建议。",
      confirmLabel: "重置选择",
    })) return;
    await saveReview(async () => {
      setSaveError("");
      await resetReview(projectId, runId, csrf);
      reloadReview();
    }, "重置人工选择失败");
  }

  function submitSearch(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    filter({ q: search.trim() });
  }

  function clearSearch() {
    if (busy) return;
    setSearch("");
    if (filters.q) filter({ q: undefined });
  }

  const rows = loadError ? [] : results?.items ?? [];
  const row = rows.find((item) => item.item_id === focused);
  const selectedInResults = rows.filter((item) => item.selected).length;
  const allSelected = rows.length > 0 && selectedInResults === rows.length;
  const selectionLabel = allSelected ? "取消全选" : "全选";
  const { items: visibleRows, currentPage, totalPages } = reviewPageItems(rows, page);

  useLayoutEffect(() => {
    if (scrollBox.current) scrollBox.current.scrollTop = 0;
  }, [currentPage]);

  async function openPreview() {
    if (!results || busy || loadError || sendInQueue) return;
    await saveReview(() => {
      setSaveError("");
      return onPreview({ run_id: runId });
    }, "无法打开投递预览");
  }

  return <div className="flex min-h-0 min-w-0 flex-1 flex-col" aria-busy={busy}>
    <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-line/60 px-3 py-1.5">
      <div className="flex min-w-0 flex-1 flex-wrap items-center gap-x-2 gap-y-1">
        {runSelection}
        {(saving || loading || (results && !loadError)) && <p role="status"
          className="inline-flex min-w-0 items-center whitespace-nowrap rounded-full border border-line bg-canvas px-2.5 py-0.5 text-xs tabular-nums text-ink-muted">
          {saving ? "正在保存…" : loading ? "正在读取…" : results && !loadError
            ? <>筛选已选 <span className="font-medium text-ink">{selectedInResults}/{rows.length}</span>
              {" · "}此运行共选 <span className="font-medium text-ink">{results.selected_count}</span> 条</>
            : ""}
        </p>}
      </div>
      <div className="flex shrink-0 flex-wrap items-center justify-end gap-2">
        {sendInQueue && <p role="status"
          className="rounded-full border border-warning-line bg-warning-tint px-3 py-1.5 text-sm font-medium text-warning">
          投递任务正在进行，请先取消该投递
        </p>}
        <button type="button" className="primary whitespace-nowrap"
          disabled={busy || !results || !!loadError || sendInQueue}
          onClick={() => void openPreview()}>前往预览&amp;发送</button>
      </div>
    </div>
    <div className="flex shrink-0 flex-wrap items-center justify-between gap-x-3 gap-y-1.5 border-b border-line px-3 py-1.5">
      <form onSubmit={submitSearch} aria-label="筛选弹幕" className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5 text-sm">
        <div className="review-search w-64 min-w-0 shrink">
          <input aria-label="弹幕文字" placeholder="搜索弹幕文字" value={search} maxLength={200} disabled={busy}
            onChange={(event) => setSearch(event.currentTarget.value)} />
          <button type="submit" disabled={busy}>搜索</button>
          {search && <button type="button" aria-label="清空弹幕文字搜索" disabled={busy} onClick={clearSearch}>清空</button>}
        </div>
        <label className="flex shrink-0 items-center gap-1 text-ink-muted">
          <span>{genericFilter ? "结果" : "分类"}</span>
          <select aria-label={genericFilter ? "筛选结果" : "分类"} disabled={busy}
            value={genericFilter ? (filters.decision ?? "") : (filters.category ?? "")}
            className="w-28 rounded-md border border-line-strong bg-panel px-2.5 py-2 text-sm text-ink disabled:opacity-50"
            onChange={(event) => {
              const value = event.currentTarget.value;
              if (genericFilter) {
                filter({ decision: (value || undefined) as FilterDecision | undefined, category: undefined });
              } else {
                filter({ category: (value || undefined) as ReviewFilters["category"], decision: undefined });
              }
            }}>
            <ReviewCategoryOptions hasNeedsReview={results?.has_needs_review ?? false} genericFilter={genericFilter} />
          </select>
        </label>
        <select aria-label="选择状态" title="选择状态" disabled={busy}
          value={filters.selected === undefined ? "" : String(filters.selected)}
          className="w-24 rounded-md border border-line-strong bg-panel px-2.5 py-2 text-sm text-ink disabled:opacity-50"
          onChange={(event) => {
            const value = event.currentTarget.value;
            filter({ selected: value === "" ? undefined : value === "true" });
          }}>
          <option value="">全部选择</option><option value="true">已选</option><option value="false">未选</option>
        </select>
        <ExtraFilters sources={results?.sources ?? []} rows={allRows} filter={filter} filters={filters} busy={busy} />
      </form>
      <div className="ml-auto flex shrink-0 flex-wrap items-center justify-end gap-1.5">
        <Tooltip text={`${selectionLabel}当前过滤条件下的弹幕`}>
          <button type="button" className="secondary whitespace-nowrap"
            disabled={busy || !rows.length || !!loadError}
            onClick={() => void toggleSelection()}>{selectionLabel}</button>
        </Tooltip>
        <LocalTools key={JSON.stringify(filters)} id={projectId} csrf={csrf}
          busy={busy || !results || !!loadError} perform={saveReview} version={{ run_id: runId }}
          filters={filters} reload={reloadReview} onDerived={onDerived} onReset={reset}
          resetDisabled={busy || !results || !!loadError} />
        <button type="button" aria-expanded={detailsOpen} aria-controls="review-details-pane"
          title={detailsOpen ? "收起审核依据" : "展开审核依据"}
          onClick={() => setDetailsOpen((current) => !current)}
          className={`secondary whitespace-nowrap ${
            detailsOpen ? "border-accent-line bg-accent-tint text-accent-strong hover:bg-accent-selected" : ""
          }`}>
          审核依据 <span aria-hidden="true" className="text-xs">{detailsOpen ? "▾" : "▸"}</span>
        </button>
      </div>
    </div>
    {saveError && <p role="alert" className="shrink-0 border-b border-danger-line bg-danger-tint px-3 py-1.5 text-xs text-danger">{saveError}</p>}
    {loadError && <div className="flex shrink-0 flex-wrap items-center gap-2 border-b border-danger-line bg-danger-tint px-3 py-1.5">
      <p role="alert" className="text-xs text-danger">{loadError}</p>
      <button type="button" className="secondary whitespace-nowrap" disabled={busy} onClick={() => {
        setLoading(true);
        setRefresh((value) => value + 1);
      }}>重试读取</button>
    </div>}
    <div className="flex min-h-0 min-w-0 flex-1">
      <div className="flex min-h-0 min-w-0 flex-1 flex-col">
        {loading && !results && <div className="flex min-h-0 flex-1 items-center justify-center bg-panel p-6 text-sm text-ink-muted">正在读取审核数据…</div>}
        {!loading && !loadError && rows.length === 0 && <div className="flex min-h-0 flex-1 items-center justify-center bg-panel p-6 text-sm text-ink-muted">没有符合条件的弹幕。</div>}
        {rows.length > 0 && <div ref={scrollBox} role="region" aria-label="弹幕审核列表" tabIndex={0}
          className="min-h-0 flex-1 overflow-auto overscroll-contain bg-panel">
          <table aria-label="弹幕审核" className="w-full min-w-[50rem] table-fixed text-left text-sm">
            <colgroup>
              <col className="w-10" /><col className="w-[4.5rem]" /><col className="w-52" /><col />
              <col className="w-14" /><col className="w-24" /><col className="w-28" /><col className="w-20" />
            </colgroup>
            <thead className="sticky top-0 z-10 whitespace-nowrap bg-panel-muted text-ink-secondary">
              <tr>
                <th scope="col" className="px-2 py-2">勾选</th>
                <th scope="col" className="px-2 py-2">时间</th>
                <th scope="col" className="px-2 py-2">弹幕来源</th>
                <th scope="col" className="px-2 py-2">弹幕</th>
                <th scope="col" className="px-2 py-2">操作</th>
                <th scope="col" className="px-2 py-2">{genericFilter ? "筛选结果" : "分类"}</th>
                <th scope="col" className="px-2 py-2">偏移（毫秒）</th>
                <th scope="col" className="px-2 py-2">判断来源</th>
              </tr>
            </thead>
            <tbody>
              {visibleRows.map((item) => <tr key={item.item_id}
                onClick={() => setFocused(item.item_id)}
                data-focused={item.item_id === focused || undefined}
                data-needs-review={item.classification?.diagnostic === "needs_review" || undefined}
                className="border-t data-[focused=true]:bg-review-focus data-[needs-review=true]:bg-warning-tint
                  data-[needs-review=true]:data-[focused=true]:bg-warning-badge">
                <td className="px-2 py-1.5 align-top"><input type="checkbox" aria-label={`勾选弹幕 ${item.text}`}
                  checked={item.selected} disabled={busy}
                  onChange={(event) => {
                    setFocused(item.item_id);
                    void save(item.item_id, event.currentTarget.checked);
                  }} /></td>
                <td className="whitespace-nowrap px-2 py-1.5 align-top tabular-nums text-ink-muted">{formatDuration(item.time_ms)}</td>
                <td className="truncate px-2 py-1.5 align-top text-ink-muted" title={item.source_name ?? undefined}>{item.source_name}</td>
                <td className="px-2 py-1.5 align-top">
                  <button className="line-clamp-2 whitespace-pre-wrap break-all rounded-sm text-left decoration-line-strong underline-offset-2 hover:bg-accent-tint hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent-focus"
                    aria-pressed={item.item_id === focused}
                    onClick={() => setFocused(item.item_id)}>
                    <DanmakuText text={item.text} rgb={item.color_rgb} fontSize={item.font_size} />
                  </button>
                </td>
                <td className="whitespace-nowrap px-2 py-1.5 align-top">
                  <Tooltip text={item.text_edited ? "撤销弹幕内容修改" : "修改弹幕内容"}>
                    <button type="button" disabled={busy} onClick={() => void editText(item)}
                      className="rounded px-1.5 py-0.5 text-sm font-medium text-accent hover:bg-accent-tint hover:text-accent-strong focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent-focus disabled:cursor-not-allowed disabled:opacity-50">
                      {item.text_edited ? "撤销" : "修改"}
                    </button>
                  </Tooltip>
                </td>
                <td className="px-2 py-1.5 align-top">
                  {categoryLabel(item)}
                  {item.classification?.diagnostic === "needs_review" &&
                    <div className="whitespace-normal text-xs leading-snug text-warning">{diagnosticLabel(item)}</div>}
                </td>
                <td className="whitespace-nowrap px-2 py-1.5 align-top">
                  <Tooltip text="负数提前，正数延后。输入偏移量后会询问是否为该行后面的弹幕统一应用该偏移量">
                    <input key={item.offset_ms} type="text" defaultValue={item.offset_ms} disabled={busy}
                      aria-label={`弹幕偏移（毫秒） ${item.text}`}
                      className={`w-20 rounded-md border px-1.5 py-1 text-right text-sm tabular-nums transition-colors focus:border-accent-focus focus:bg-panel focus:text-ink focus:outline-2 focus:outline-offset-1 focus:outline-accent-focus disabled:cursor-not-allowed disabled:opacity-50 ${
                        item.offset_ms !== 0
                          ? "border-accent-line bg-accent-tint text-accent-strong"
                          : "border-transparent bg-transparent text-ink hover:border-line-strong hover:bg-panel-muted"
                      }`}
                      onFocus={() => setFocused(item.item_id)}
                      onChange={() => { offsetEdited.current = true; }}
                      onBlur={(event) => void saveOffset(item, event.currentTarget)} />
                  </Tooltip>
                </td>
                <td className="whitespace-nowrap px-2 py-1.5 align-top text-ink-muted">{item.selection_source === "manual" ? "人工选择"
                  : analysisSkipped ? "默认" : "智能分析"}</td>
              </tr>)}
            </tbody>
          </table>
        </div>}
        {rows.length > 0 && <div className="shrink-0 border-t border-line bg-panel px-3 py-1.5">
          <Pagination label="审核结果分页" page={currentPage} totalPages={totalPages}
            disabled={busy || !!loadError} onPageChange={setPage} />
        </div>}
      </div>
      {detailsOpen && <div id="review-details-pane" className="review-details-pane min-h-0 shrink-0 overflow-hidden border-l border-line">
        <ReviewDetails row={row} analysisSkipped={analysisSkipped} />
      </div>}
    </div>
  </div>;
}

export function ReviewPanel({ projectId, preferredRunId, csrf, sendInQueue, onUnauthorized, onPreview, onDerived }: {
  projectId: string; csrf: string; sendInQueue: boolean; onUnauthorized: () => void;
  onDerived?: (task: Task) => void;
  onPreview: (ready: ReviewReady) => Promise<void>;
  preferredRunId?: string;
}) {
  const [runs, setRuns] = useState<AnalysisRun[]>([]);
  const [runId, setRunId] = useState("");
  const [cursor, setCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const listRequest = useRef<AbortController>();

  async function load(after?: string, preferred = runId || preferredRunId) {
    listRequest.current?.abort();
    const controller = new AbortController();
    listRequest.current = controller;
    const { signal } = controller;
    setLoading(true);
    setError("");
    try {
      const result = await listReviewableRuns(projectId, after, signal);
      const items = result.items.filter((run) => analysisReviewable(run.state));
      if (!after && preferred && !items.some((run) => run.id === preferred)) {
        try {
          const run = await getAnalysisRun(projectId, preferred, signal);
          if (analysisReviewable(run.state)) items.unshift(run);
        } catch (error) {
          if (!(error instanceof ApiError) || error.status !== 404) throw error;
        }
      }
      if (signal?.aborted) return;
      setRuns((current) => after ? [...current, ...items.filter(
        (run) => !current.some((entry) => entry.id === run.id),
      )] : items);
      setCursor(result.next_cursor);
      if (!after) {
        setRunId(items.find((run) => run.id === preferred)?.id ?? items[0]?.id ?? "");
      }
    } catch (error) {
      if (signal?.aborted) return;
      if (error instanceof ApiError && error.status === 401) onUnauthorized();
      else setError(error instanceof Error ? error.message : "读取分析运行失败");
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }

  useEffect(() => {
    void load(undefined, preferredRunId ?? "");
    return () => listRequest.current?.abort();
  }, [projectId, preferredRunId]);

  const selectedRun = runs.find((run) => run.id === runId);
  const runSelection = <ReviewRunSelection runs={runs} runId={runId} loading={loading} cursor={cursor}
    onSelect={setRunId} onLoadMore={() => void load(cursor ?? undefined)} />;

  return <section aria-label="人工审核" className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden rounded-lg border border-line bg-panel">
    {error && <p role="alert" className="shrink-0 border-b border-danger-line bg-danger-tint px-3 py-1.5 text-xs text-danger">{error}</p>}
    {selectedRun ? <ReviewTable key={selectedRun.id} projectId={projectId} runId={selectedRun.id} csrf={csrf} runSelection={runSelection}
      analysisSkipped={selectedRun.strategy === "skipped"} genericFilter={selectedRun.strategy === "generic_filter"}
      sendInQueue={sendInQueue}
      onUnauthorized={onUnauthorized} onPreview={onPreview} onDerived={onDerived} /> :
      <div className="flex min-h-0 flex-1 flex-col">
        <div className="flex shrink-0 items-center border-b border-line/60 px-3 py-1.5">{runSelection}</div>
        {!error && <p className="px-3 py-4 text-sm text-ink-muted">
          {loading ? "正在读取运行…" : "请选择分析成功或已跳过分析的运行。"}
        </p>}
      </div>}
  </section>;
}
