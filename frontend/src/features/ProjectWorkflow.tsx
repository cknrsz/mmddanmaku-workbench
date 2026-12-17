import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import {
  AnalysisInput, AnalysisRun, analysisReviewable, ApiError, controlTask, createAnalysis, createTask, DownloadSource,
  getProjectInputs, getTask, listReviewableRuns, listTasks, markReviewReady, Project, ProjectInputs, ReviewReady,
  reconfirmSend, SendRate, SendReconfirmation, SourceSnapshot, stopAnalysis, Task, taskActive, TaskKind, TaskView,
  terminal, Workflow,
} from "../api/workbench";
import { watchTask } from "../api/taskEvents";
import { AnalysisPanel } from "./AnalysisPanel";
import { InputPanel } from "./InputPanel";
import { ProjectName } from "./ProjectName";
import {
  acceptsTaskResult, emptyProjectTasks, nextTaskPage, ProjectTaskChange, TaskPageStart, taskIdsToVerify, taskView, updateProjectTasks,
} from "./projectTasks";
import { ReviewPanel } from "./ReviewPanel";
import { SendPreview } from "./SendPreview";
import { SendProgress } from "./SendProgress";

const stages = ["① 弹幕来源", "② 弹幕智能分析", "③ 人工审核", "④ 弹幕发送"];
const taskKinds: TaskKind[] = ["download", "import", "classify", "send"];
const taskViews: TaskView[] = ["attention", "history"];
const taskLists = taskKinds.flatMap((kind) => taskViews.map((view) => ({ kind, view, key: `${kind}:${view}` })));
type TaskListPosition = { next: TaskPageStart | null; loading?: true };

function sendComplete(task: Task) {
  const { done, total, failed, unknown } = task.progress;
  return task.state !== "cancelled" && done === total && failed === 0 && unknown === 0;
}

function sendingInProject(task: Task) {
  const { done, total, unknown } = task.progress;
  return !terminal(task) && task.checkpoint.started === true && !task.checkpoint.waiting_after_priority &&
    !sendComplete(task) && !task.checkpoint.publication_first_needs_review && !(unknown > 0 && done + unknown === total);
}

async function submitTask(storageKey: string, submit: (key: string) => Promise<Task>) {
  const key = sessionStorage.getItem(storageKey) ?? crypto.randomUUID();
  sessionStorage.setItem(storageKey, key);
  try {
    const task = await submit(key);
    sessionStorage.removeItem(storageKey);
    return task;
  } catch (error) {
    if (error instanceof ApiError && error.status >= 400 && error.status < 500 && error.status !== 401) {
      sessionStorage.removeItem(storageKey);
    }
    throw error;
  }
}

export function ProjectWorkflow({
  project, csrf, modelSettingsRevision, presetsRevision = 0, bilibiliVersion, openDelivery, openReconfirmation,
  onReconfirmationOpened, onActivity, sendRate, onSendControl, onPublicationChange, onUnauthorized,
}: {
  project: Project; csrf: string; modelSettingsRevision: number; presetsRevision?: number; bilibiliVersion: number;
  openDelivery?: Task; openReconfirmation?: SendReconfirmation;
  onReconfirmationOpened?: (request: SendReconfirmation) => void;
  onActivity: (id: string, activity?: Project["activity"]) => void; onUnauthorized: () => void;
  sendRate: SendRate | null;
  onSendControl: () => void;
  onPublicationChange: (projectId: string, status: Project["publication_status"], publishAt: number | null) => void;
}) {
  const id = project.id;
  const stageStorageKey = `danmaku:project-stage:${id}`;
  const [inputs, setInputs] = useState<ProjectInputs>();
  const [{ tasks, resets: taskResets }, setProjectTasks] = useState(emptyProjectTasks);
  const projectTasks = useRef(emptyProjectTasks);
  const [stage, setStage] = useState<number | undefined>(() => {
    const saved = sessionStorage.getItem(stageStorageKey);
    const index = stages.findIndex((_, index) => String(index) === saved);
    return index === -1 ? undefined : index;
  });
  const [sendPane, setSendPane] = useState<string>();
  const [reconfirmation, setReconfirmation] = useState<SendReconfirmation>();
  const handledReconfirmation = useRef<SendReconfirmation>();
  const [listPositions, setListPositions] = useState<Record<string, TaskListPosition>>({});
  const requestedLists = useRef(new Map<string, AbortController>());
  const loadedPageStarts = useRef(new Map<string, TaskPageStart[]>());
  const [latestReviewRun, setLatestReviewRun] = useState<AnalysisRun>();
  const [reviewRun, setReviewRun] = useState<string>();
  const [error, setError] = useState("");
  const [refresh, setRefresh] = useState(0);
  const inputGeneration = useRef(0);
  const visibleSend = useRef<Task>();

  const applyTaskChange = useCallback((change: ProjectTaskChange) => {
    const current = projectTasks.current;
    const next = updateProjectTasks(current, change);
    if (next === current) return false;
    projectTasks.current = next;
    setProjectTasks(next);
    if (next.generation !== current.generation) {
      inputGeneration.current += 1;
      setSendPane((current) => current && next.missing.has(current) ? undefined : current);
      setReviewRun((current) => current && next.missing.has(current) ? undefined : current);
      setRefresh((value) => value + 1);
    }
    return true;
  }, []);

  const removeTask = useCallback((taskId: string, resetRevision?: number) => {
    applyTaskChange({ type: "remove", id: taskId, resetRevision });
  }, [applyTaskChange]);

  function acceptTaskResult(task: Task) {
    if (!acceptsTaskResult(projectTasks.current, taskResets, task)) return false;
    applyTaskChange({ type: "update", task });
    return true;
  }

  function updateInputs(next: (current: ProjectInputs) => ProjectInputs) {
    inputGeneration.current += 1;
    setInputs((current) => current ? next(current) : current);
  }

  function updateWorkflow(workflow: Workflow) {
    updateInputs((current) => ({ ...current, workflow }));
  }

  function showReconfirmation(request: SendReconfirmation) {
    updateWorkflow(request.workflow);
    setReconfirmation(request);
    setSendPane("preview");
    setStage(3);
  }

  async function reconfirm(task: Task) {
    setError("");
    try {
      showReconfirmation(await reconfirmSend({ task_id: task.id, expected_version: task.version }, csrf));
    } catch (reason) {
      if (reason instanceof ApiError && reason.status === 401) onUnauthorized();
      else setError(reason instanceof Error ? reason.message : "投递重新确认失败");
    }
  }

  function markSendInQueue() {
    updateInputs((current) => ({ ...current, send_in_queue: true }));
    setRefresh((value) => value + 1);
  }

  const readTask = useCallback(async (taskId: string, signal?: AbortSignal) => {
    const startedFrom = projectTasks.current;
    try {
      const task = await getTask(taskId, signal);
      if (!signal?.aborted && task.project_id === id && acceptsTaskResult(projectTasks.current, startedFrom.resets, task)) {
        applyTaskChange({ type: "update", task });
      }
    } catch (error) {
      if (signal?.aborted) return;
      if (!(error instanceof ApiError) || error.status !== 404) throw error;
      if (startedFrom.tasks[taskId] === projectTasks.current.tasks[taskId]) {
        removeTask(taskId, startedFrom.resets[taskId] ?? 0);
      }
    }
  }, [id, applyTaskChange, removeTask]);

  async function readInputs(signal?: AbortSignal) {
    const generation = ++inputGeneration.current;
    const next = await getProjectInputs(id, signal);
    if (signal?.aborted || generation !== inputGeneration.current) return;
    const referencedTasks = new Set([next.workflow?.analysis_id, next.workflow?.review?.run_id]);
    await Promise.all([...referencedTasks].filter((taskId): taskId is string => !!taskId).map(
      (taskId) => readTask(taskId, signal),
    ));
    if (!signal?.aborted && generation === inputGeneration.current) setInputs(next);
  }

  useEffect(() => () => {
    for (const controller of requestedLists.current.values()) controller.abort();
    requestedLists.current.clear();
  }, []);

  async function loadOlder(kind: TaskKind, view: TaskView) {
    const key = `${kind}:${view}`;
    const start = listPositions[key]?.next;
    if (!start || requestedLists.current.has(key)) return;
    const controller = new AbortController();
    requestedLists.current.set(key, controller);
    const startedFrom = projectTasks.current;
    setListPositions((current) => ({ ...current, [key]: { ...current[key], loading: true } }));
    try {
      const page = await listTasks(id, start.cursor, kind, controller.signal, view);
      if (!controller.signal.aborted && applyTaskChange({ type: "list", pages: [page], startedFrom })) {
        loadedPageStarts.current.set(key, [...(loadedPageStarts.current.get(key) ?? []), start]);
        setListPositions((current) => ({ ...current, [key]: { next: nextTaskPage(page) } }));
      }
    } catch (error) {
      if (controller.signal.aborted) return;
      if (error instanceof ApiError && error.status === 401) onUnauthorized();
      else setError(error instanceof Error ? error.message : "读取任务记录失败");
    } finally {
      requestedLists.current.delete(key);
      if (!controller.signal.aborted) setListPositions((current) => {
        const { loading: _, ...position } = current[key];
        return { ...current, [key]: position };
      });
    }
  }

  function moreTasks(kind: TaskKind, view: TaskView, label: string) {
    const position = listPositions[`${kind}:${view}`];
    return position?.next && <button className="secondary self-start" type="button" disabled={position.loading}
      onClick={() => void loadOlder(kind, view)}>{position.loading ? "正在读取…" : label}</button>;
  }

  useEffect(() => {
    const controller = new AbortController();
    let timer: number;
    async function load() {
      const startedFrom = projectTasks.current;
      let generation = startedFrom.generation;
      try {
        const starts = new Map(loadedPageStarts.current);
        const queries = taskLists.flatMap((scope) => [undefined, ...(starts.get(scope.key) ?? [])].map(
          (start) => ({ ...scope, start }),
        ));
        const [pages, reviewable] = await Promise.all([
          Promise.all(queries.map(async (scope) => ({
            ...scope, page: await listTasks(id, scope.start?.cursor, scope.kind, controller.signal, scope.view),
          }))),
          listReviewableRuns(id, undefined, controller.signal, 1),
        ]);
        if (controller.signal.aborted || !applyTaskChange({ type: "list", pages: pages.map(({ page }) => page), startedFrom })) return;
        generation = projectTasks.current.generation;
        setLatestReviewRun(reviewable.items.find((run) => analysisReviewable(run.state)));
        setListPositions((current) => {
          const positions = { ...current };
          for (const { key, page } of pages) {
            if (!positions[key]?.loading && starts.get(key) === loadedPageStarts.current.get(key)) {
              positions[key] = { next: nextTaskPage(page) };
            }
          }
          return positions;
        });

        // Confirm omissions by ID. A task can move between views while the pages are being read.
        const verify = taskIdsToVerify(startedFrom, projectTasks.current, pages, visibleSend.current);
        await Promise.all([readInputs(controller.signal), ...[...verify].map((taskId) => readTask(taskId, controller.signal))]);
        if (!controller.signal.aborted) setError("");
      } catch (error) {
        if (controller.signal.aborted || generation !== projectTasks.current.generation) return;
        if (error instanceof ApiError && error.status === 401) onUnauthorized();
        else setError(error instanceof Error ? error.message : "读取项目失败");
      } finally {
        if (!controller.signal.aborted) timer = window.setTimeout(load, 3000);
      }
    }
    void load();
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [id, refresh, bilibiliVersion, onUnauthorized, applyTaskChange, readTask]);

  useEffect(() => {
    if (!openDelivery || projectTasks.current.missing.has(openDelivery.id)) return;
    applyTaskChange({ type: "seed", task: openDelivery });
    setSendPane(openDelivery.id);
    setStage(3);
  }, [openDelivery, applyTaskChange]);

  const snapshots = inputs?.snapshots.filter((snapshot) => snapshot.state === "complete") ?? [];
  const ordered = Object.values(tasks).sort((left, right) => right.creation_order - left.creation_order);
  const downloads = ordered.filter((task) => task.kind === "download" &&
    !snapshots.some((snapshot) => snapshot.id === task.id && snapshot.range_kind === "merged"));
  const imports = ordered.filter((task) => task.kind === "import" &&
    !snapshots.some((snapshot) => snapshot.id === task.id && snapshot.range_kind === "merged"));
  const activeImport = imports.find(taskActive);
  const analyses = ordered.filter((task) => task.kind === "classify");
  const formalAnalyses = analyses.filter((task) => !task.checkpoint.trial);
  const trialAnalyses = analyses.filter((task) => !!task.checkpoint.trial);
  const sends = ordered.filter((task) => task.kind === "send");
  const activeDownload = downloads.find(taskActive);
  const activeFormalAnalysis = formalAnalyses.find(taskActive);
  const activeAnalysis = analyses.find(taskActive);
  const activeSend = sends.filter(taskActive).at(-1);
  const sendPlan = activeSend?.checkpoint;
  const previewPlanKey = `${activeSend?.id ?? ""}:${sendPlan?.secondary_upgrade_id ?? ""}:${sendPlan?.primary_only ?? false}:${!!sendPlan?.accounts?.secondary}:${sendPlan?.share_count ?? 0}`;
  const sending = sends.find(sendingInProject);
  const activeTasks = [activeSend, activeAnalysis, activeDownload, activeImport];
  const runningTask = sending ?? [activeAnalysis, activeDownload, activeImport].find(
    (task) => task?.state === "running" || task?.state === "pausing",
  );
  const stageRunning = !!runningTask;
  const stageActive = activeTasks.some(Boolean);
  const currentAnalysis = inputs?.workflow?.analysis_id ? tasks[inputs.workflow.analysis_id] : undefined;
  const review = inputs?.workflow?.review;
  const sendInQueue = inputs?.send_in_queue ?? false;
  const replacement = reconfirmation?.workflow.review?.token === review?.token ? reconfirmation?.task : undefined;
  const canPreviewPending = !!review && !sendInQueue;
  const canShowPreview = canPreviewPending || !!replacement;
  const currentAnalysisReviewable = !!currentAnalysis && !currentAnalysis.checkpoint.trial && analysisReviewable(currentAnalysis.state);
  const canReview = !!latestReviewRun || currentAnalysisReviewable;
  const latestDeliveryStep = ordered.find((task) => task.kind === "send" ||
    (task.kind === "classify" && !task.checkpoint.trial && analysisReviewable(task.state)));
  const readyToSend = !!review || latestDeliveryStep?.kind === "send";
  const hasDeliveryStep = readyToSend || !!latestDeliveryStep || canReview;
  const waitingStage = inputs && hasDeliveryStep && !ordered.some((task) => task.state === "paused")
    ? (readyToSend ? "send" : "review") : undefined;
  const activityStage = (runningTask ?? activeTasks.find(Boolean))?.kind ?? waitingStage;

  useEffect(() => {
    onActivity(id, activityStage ? { stage: activityStage, running: stageRunning, active: stageActive } : undefined);
    return () => onActivity(id);
  }, [id, activityStage, stageRunning, stageActive, onActivity]);

  function acceptProgress(next: Task, reset?: true) {
    const accepted = applyTaskChange({ type: reset ? "reset" : "update", task: next });
    if (accepted && !reset && next.kind !== "send" && next.state === "succeeded") {
      void readInputs().catch((error: unknown) => {
        if (error instanceof ApiError && error.status === 401) onUnauthorized();
      });
    }
  }

  const watchedDownloads = [...downloads, ...imports].filter(taskActive);
  const pausedAnalyses = formalAnalyses.filter((task) => task.state === "paused");
  useEffect(() => {
    const listeners = watchedDownloads.map((task) => watchTask(task, acceptProgress, () => {}, onUnauthorized,
      { onMissing: removeTask }));
    return () => listeners.forEach((stop) => stop());
  }, [watchedDownloads.map((task) => task.id).sort().join(","), onUnauthorized]);

  async function download(source: DownloadSource) {
    const identifier = "source_cid" in source ? `cid:${source.source_cid}` : `${source.source_bvid}:${source.source_page}`;
    const key = `danmaku:download:${id}:${identifier}`;
    const task = await submitTask(key, (key) => createTask(id, key, csrf, "bilibili", source));
    if (!acceptTaskResult(task)) return;
    if (task.state === "succeeded") void readInputs().catch(() => setRefresh((value) => value + 1));
    return task;
  }

  function addMerged(snapshot: SourceSnapshot) {
    updateInputs((current) => ({
      ...current, snapshots: [snapshot, ...current.snapshots.filter((item) => item.id !== snapshot.id)],
    }));
  }

  async function analyse(input: AnalysisInput, rerunFrom?: string) {
    const key = rerunFrom ? `danmaku:classify:${id}:rerun:${rerunFrom}` : `danmaku:classify:${id}`;
    const task = await submitTask(`${key}:${JSON.stringify(input)}`,
      (key) => createAnalysis(id, key, csrf, input));
    if (!acceptTaskResult(task)) return;
    if ("trial" in input && input.trial) return;
    updateWorkflow({
      snapshot_id: input.snapshot_id, chinese_subtitle_id: input.subtitle_version_id ?? null,
      foreign_subtitle_id: input.foreign_subtitle_version_id ?? null, analysis_id: task.id, review: null,
    });
    setReviewRun("skip_analysis" in input && input.skip_analysis ? task.checkpoint.run_id ?? task.id : undefined);
    if ("skip_analysis" in input && input.skip_analysis) setStage(2);
  }

  async function resume(task: Task) {
    acceptTaskResult(await controlTask(task, "resume", csrf));
  }

  async function openPreview(ready: ReviewReady) {
    updateWorkflow(await markReviewReady(id, ready, csrf));
    setReviewRun(ready.run_id);
    setSendPane("preview");
    setStage(3);
  }

  const available = [true, snapshots.length > 0 || formalAnalyses.length > 0, canReview, !!review || sends.length > 0];
  const sentAfterAnalysis = !!sends[0] && (!currentAnalysis || sends[0].creation_order > currentAnalysis.creation_order);
  const [settlingSendId, setSettlingSendId] = useState<string>();
  const [settledSendId, setSettledSendId] = useState<string>();
  const observedSendCompletion = useRef<{ initialized: boolean; id?: string }>({ initialized: false });
  const completedSendId = sentAfterAnalysis && sendComplete(sends[0]) ? sends[0].id : undefined;
  const done = [available[1], currentAnalysisReviewable || !!review, !!review || sentAfterAnalysis,
    sentAfterAnalysis && sendComplete(sends[0]) && settlingSendId !== sends[0].id];
  const current = done.findIndex((complete) => !complete);
  const reviewCurrent = currentAnalysis ? currentAnalysisReviewable : canReview;
  const initialStage = sentAfterAnalysis || review ? 3 : reviewCurrent ? 2 : available[1] ? 1 : 0;
  const visible = stage !== undefined && available[stage] ? stage : initialStage;
  const returnedSendId = sends[0]?.checkpoint.publication === "returned" ? sends[0].id : undefined;
  const showPreview = canShowPreview &&
    (sendPane === "preview" || (!sendPane && (!sentAfterAnalysis || !!returnedSendId)));
  const selectedSend = showPreview ? undefined : tasks[sendPane ?? ""] ?? sends[0];
  const completionSettling = !!selectedSend && settlingSendId === selectedSend.id;
  const projectCompletionReady = (project.completed || done[3]) && !completionSettling;
  const completionJustSettled = !!selectedSend && settledSendId === selectedSend.id && !completionSettling;

  useLayoutEffect(() => {
    const observed = observedSendCompletion.current;
    if (!observed.initialized) {
      if (!sends.length) return;
      observedSendCompletion.current = { initialized: true, id: completedSendId };
      return;
    }
    const previousId = observed.id;
    observed.id = completedSendId;
    if (!completedSendId) {
      setSettlingSendId(undefined);
      setSettledSendId(undefined);
      return;
    }
    if (previousId !== completedSendId) {
      setSettlingSendId(visible === 3 && selectedSend?.id === completedSendId ? completedSendId : undefined);
      setSettledSendId(undefined);
      return;
    }
    if (settlingSendId === completedSendId && (visible !== 3 || selectedSend?.id !== completedSendId)) {
      setSettlingSendId(undefined);
      setSettledSendId(undefined);
    }
  }, [sends.length, completedSendId, visible, selectedSend?.id, settlingSendId]);

  const inputsLoaded = inputs !== undefined;
  useEffect(() => {
    if (!inputsLoaded || !openReconfirmation || handledReconfirmation.current === openReconfirmation) return;
    handledReconfirmation.current = openReconfirmation;
    showReconfirmation(openReconfirmation);
    onReconfirmationOpened?.(openReconfirmation);
  }, [inputsLoaded, openReconfirmation, onReconfirmationOpened]);

  useLayoutEffect(() => {
    visibleSend.current = visible === 3 && inputsLoaded ? selectedSend : undefined;
  }, [visible, inputsLoaded, selectedSend]);
  const watchedSend = sending ?? activeSend;
  const backgroundSend = visible === 3 && inputsLoaded && selectedSend?.id === watchedSend?.id ? undefined : watchedSend;
  useEffect(() => {
    if (!backgroundSend) return;
    return watchTask(backgroundSend, acceptProgress, () => {}, onUnauthorized, { onMissing: removeTask });
  }, [backgroundSend?.id, onUnauthorized]);

  useEffect(() => {
    if (returnedSendId && review) setSendPane((current) => current === returnedSendId ? "preview" : current);
  }, [returnedSendId, review?.run_id]);

  useEffect(() => {
    if (!inputsLoaded) return;
    if (stage === undefined) setStage(visible);
    sessionStorage.setItem(stageStorageKey, String(visible));
  }, [inputsLoaded, stage, stageStorageKey, visible]);

  const sendRecordSelector = sends.length > 0 && <div className="flex max-w-full flex-wrap items-center justify-end gap-2">
    <label className="flex items-center gap-2 text-sm">发送记录
      <select className="min-w-0 rounded-md border border-line-strong bg-panel px-2 py-1"
        value={selectedSend?.id ?? "preview"} onChange={(event) => setSendPane(event.currentTarget.value)}>
        {canPreviewPending && <option value="preview">预览待发送弹幕</option>}
        {sendInQueue && replacement && <option value="preview">重新确认投递</option>}
        {sends.map((task, index) => <option key={task.id} value={task.id}>
          {index === 0 ? "最近一次发送" : `倒数第 ${index + 1} 次发送`}
        </option>)}
      </select>
    </label>
    {moreTasks("send", "attention", "更多待处理发送")}
    {moreTasks("send", "history", "更多发送记录")}
  </div>;

  return <div className="flex min-h-0 min-w-0 flex-1 flex-col gap-3 overflow-hidden">
    <header className="shrink-0">
      <h2 className="text-lg font-semibold sm:text-xl"><ProjectName name={project.name} lines={1} /></h2>
      <p className="mt-0.5 text-sm text-ink-muted">目标视频 · {project.target_bvid} P{project.target_page}</p>
    </header>
    <nav aria-label="项目工作区" className="grid shrink-0 grid-cols-2 gap-2 px-1 sm:grid-cols-4">
      {stages.map((label, index) => <button key={label} type="button" aria-pressed={visible === index}
        disabled={!available[index]} className={`workflow-tab ${done[index] ? "workflow-done" :
          current === index ? "workflow-current" : "workflow-available"}`}
        onClick={() => setStage(index)}>
        <span>{label}</span>
        {available[index] && <span className="block text-xs font-normal">
          {index === 1 && currentAnalysis?.checkpoint.analysis_skipped ? "已跳过"
            : index === 3 && sentAfterAnalysis &&
              (sends[0].state === "needs_review" || sends[0].error?.code === "send_partial") && sends[0].progress.failed > 0
              ? <span className="text-warning"><span aria-hidden="true">? </span>部分弹幕发送失败，待核对</span>
            : index === 3 && sends[0]?.state === "needs_review" ? "需人工核对"
            : done[index] ? "已完成" : current === index ? <>正在进行{index === 0 ? " · 输入想要迁移其弹幕的视频。" : index === 1 ? " · 智能识别弹幕翻译内容" : ""}</> : "可查看"}
        </span>}
      </button>)}
    </nav>
    {error && <p role="alert" className="text-sm text-danger">{error}{" "}
      <button className="secondary" onClick={() => setRefresh((value) => value + 1)}>重试读取</button>
    </p>}
    {!inputs && !error && <p data-backend-notice role="status" className="text-sm text-ink-muted">正在读取项目…</p>}
    {inputs && <div className={visible === 1 || visible === 2
      ? "flex min-h-0 flex-1 flex-col overflow-hidden"
      : "min-h-0 flex-1 overflow-y-auto overscroll-contain"}>
        <div hidden={visible !== 0} className="h-full min-h-full">
          <InputPanel importSources={inputs.snapshots} imports={imports} selectedId={inputs.workflow?.snapshot_id ?? undefined}
            moreImports={(listPositions["import:attention"]?.next || listPositions["import:history"]?.next) &&
              <>{moreTasks("import", "attention", "更多待导入任务")}{moreTasks("import", "history", "更多导入记录")}</>}
            onTask={acceptProgress} onDeleted={removeTask} reload={readInputs}
            project={project} csrf={csrf} snapshots={snapshots}
            task={activeDownload ?? downloads.find((task) => task.state !== "paused")} downloads={downloads}
            targetPart={inputs.parts?.target}
            moreAttention={moreTasks("download", "attention", "更多未结束下载")}
            onDownload={download} onMerged={addMerged} onResume={resume} onUnauthorized={onUnauthorized} />
        </div>
        {available[1] && <div hidden={visible !== 1} className={visible === 1 ? "flex min-h-0 flex-1 flex-col" : undefined}>
          <AnalysisPanel projectId={id} csrf={csrf} inputs={inputs} snapshots={snapshots}
            task={activeFormalAnalysis ?? (currentAnalysis?.state === "paused" ? undefined : currentAnalysis)}
            trialTasks={trialAnalyses}
            pausedTasks={pausedAnalyses} history={formalAnalyses.filter((task) => taskView(task) === "history")}
            moreAttention={moreTasks("classify", "attention", "更多未结束分析")}
            moreHistory={moreTasks("classify", "history", "更多分析记录")}
            modelSettingsRevision={modelSettingsRevision} presetsRevision={presetsRevision}
            onSubmit={analyse} onResume={resume}
            onStop={async (task) => { acceptTaskResult(await stopAnalysis(task.id, csrf)); }}
            onTask={acceptProgress} onTaskMissing={removeTask}
            onInputsChanged={readInputs} onWorkflow={updateWorkflow} onUnauthorized={onUnauthorized} />
        </div>}
        {visible === 2 && <ReviewPanel projectId={id} preferredRunId={reviewRun ?? review?.run_id}
          csrf={csrf} sendInQueue={sendInQueue} onUnauthorized={onUnauthorized} onPreview={openPreview}
          onDerived={task => { acceptProgress(task); setStage(0); }} />}
      {visible === 3 && <div className={`flex h-full flex-col ${selectedSend ? "min-h-[22rem]" : ""}`}>
          {selectedSend ? <SendProgress key={selectedSend.id} task={selectedSend} csrf={csrf} sendRate={sendRate}
            publicationStatus={project.publication_status} publishAt={project.preload_publish_at}
            resetRevision={taskResets[selectedSend.id]} onProgress={acceptProgress} onTask={acceptTaskResult}
            onTaskMissing={removeTask}
            onControl={onSendControl} onPublicationChange={onPublicationChange}
            onUnauthorized={onUnauthorized} onReconfirm={reconfirm} recordSelector={sendRecordSelector}
            projectCompleted={projectCompletionReady} completionSettling={completionSettling}
            completionJustSettled={completionJustSettled}
            onCompletionSettled={(taskId) => {
              setSettlingSendId((current) => current === taskId ? undefined : current);
              setSettledSendId(taskId);
            }} />
            : canShowPreview && review && <SendPreview key={`${review.run_id}:${review.token}:${bilibiliVersion}:${sendInQueue}:${previewPlanKey}`}
              projectId={id} runId={review.run_id} reviewConfirmation={review.token} csrf={csrf}
              sendInQueue={sendInQueue && !replacement}
              replaces={replacement}
              recordSelector={sendRecordSelector}
              onReplacementConflict={() => {
                setReconfirmation(undefined);
                setSendPane(replacement?.task_id);
                setRefresh((value) => value + 1);
                setError("原投递批次已更新，请刷新后重新确认");
              }}
              publishAt={project.preload_publish_at}
              onSendConflict={markSendInQueue}
              onCreated={(task) => {
                if (!acceptTaskResult(task)) return;
                setReconfirmation(undefined);
                setSendPane(task.id);
                if (!terminal(task)) markSendInQueue();
              }}
              onUnauthorized={onUnauthorized}
              onStale={() => {
                setReconfirmation(undefined);
                setReviewRun(review.run_id);
                updateWorkflow({ ...inputs.workflow!, review: null });
                setStage(2);
              }} />}
        </div>}
    </div>}
  </div>;
}
