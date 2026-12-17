import { type ReactNode, useEffect, useLayoutEffect, useRef, useState } from "react";
import {
  AnalysisInput, AnalysisPreflightInput, AnalysisPreflightResponse, AnalysisRun, analysisStopped, ApiError,
  BUILTIN_TRANSLATION_PRESET_ID, CHATGPT_USAGE_URL, clearSubtitleLanguage, FilterDecision, getAnalysisRun,
  getModelSettings, getTrialRunItems, listPresets, ModelSettings, preflightAnalysis, PresetView, ProjectInputs,
  SampleSelection, selectSnapshot, SourceSnapshot, SubtitleLanguage, Task, taskActive, TokenUsage, TrialRunResult,
  uploadSubtitle, Workflow,
} from "../api/workbench";
import { useQuestion } from "../components/QuestionDialog";
import { showModalDialog } from "../dialogLayer";
import { formatDuration } from "../formatDuration";
import { AnalysisLimitDialog } from "./AnalysisLimitDialog";
import { AnalysisTerminal } from "./AnalysisTerminal";
import { Spinner } from "./InputPanel";
import { subtitlePolicyLabels } from "./PresetDialog";
import { taskStateLabel } from "./projectTasks";

const subtitleFields = [
  { language: "foreign", label: "外语字幕" },
  { language: "chinese", label: "中文字幕" },
] as const;

const decisionLabels: Record<FilterDecision, string> = {
  keep: "保留",
  exclude: "排除",
  review: "待人工核对",
};

type AnalysisTab = "terminal" | "trial" | "history";
type StatusTone = "idle" | "running" | "success" | "warning" | "danger";

const actionSecondary = "secondary whitespace-nowrap";
const actionPrimary = "primary whitespace-nowrap";
const actionDanger = "secondary whitespace-nowrap border-danger-line text-danger hover:bg-danger-tint";

function statusDotClass(tone: StatusTone) {
  if (tone === "running") return "bg-accent-dot";
  if (tone === "success") return "bg-success-dot";
  if (tone === "warning") return "bg-warning";
  if (tone === "danger") return "bg-danger-dot";
  return "bg-idle";
}

function taskStatus(
  task: Task | undefined,
  running: boolean,
  runningLabel: string,
  completedLabel = "分析完成",
): { tone: StatusTone; label: string } {
  if (running) return { tone: "running", label: runningLabel };
  if (!task) return { tone: "idle", label: "尚未开始" };
  if (analysisStopped(task)) return { tone: "idle", label: "已停止" };
  if (task.state === "succeeded") return { tone: "success", label: completedLabel };
  if (task.state === "failed") return { tone: "danger", label: "分析失败" };
  if (task.state === "backoff") return { tone: "warning", label: "等待重试" };
  if (task.state === "paused") return { tone: "warning", label: "已暂停" };
  return { tone: "warning", label: taskStateLabel(task) };
}

function RunRequirementsDialog({ value, onDismiss, onSave }: {
  value: string;
  onDismiss: () => void;
  onSave: (value: string) => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const editor = useRef<HTMLTextAreaElement>(null);
  const [draft, setDraft] = useState(value);

  useLayoutEffect(() => {
    const element = dialog.current;
    showModalDialog(element);
    editor.current?.focus();
    return () => { if (element?.open) element.close(); };
  }, []);

  return <dialog ref={dialog} aria-labelledby="run-requirements-title"
    aria-describedby="run-requirements-description"
    onCancel={(event) => { event.preventDefault(); onDismiss(); }}
    className="w-[calc(100%_-_2rem)] max-w-lg rounded-xl border border-line bg-panel p-5 text-ink shadow-xl backdrop:bg-scrim">
    <form className="space-y-3" onSubmit={(event) => {
      event.preventDefault();
      onSave(draft);
    }}>
      <div className="flex items-start justify-between gap-3">
        <div>
          <h2 id="run-requirements-title" className="font-semibold">临时补充要求</h2>
          <p id="run-requirements-description" className="mt-1 text-xs leading-5 text-ink-muted">
            仅用于下一次试运行或正式分析，不修改处理预设。
          </p>
        </div>
        <button type="button" aria-label="关闭临时补充要求"
          className="rounded px-2 py-1 text-lg leading-none text-ink-muted hover:bg-panel-muted hover:text-ink"
          onClick={onDismiss}>×</button>
      </div>
      <textarea ref={editor} aria-label="临时补充要求内容" rows={5} maxLength={2000}
        className="w-full rounded-md border border-line-strong bg-canvas px-3 py-2 text-sm text-ink"
        value={draft} placeholder="例如：额外去除纯标点符号等没有实际内容的弹幕"
        onChange={(event) => setDraft(event.currentTarget.value)} />
      <div className="flex items-center justify-between gap-3">
        <span className="text-xs tabular-nums text-ink-muted">{draft.length}/2000</span>
        <div className="flex items-center gap-2">
          <button type="button" className={actionSecondary} onClick={onDismiss}>取消</button>
          <button type="submit" className={actionPrimary}>保存</button>
        </div>
      </div>
    </form>
  </dialog>;
}

function SavedAnalysis({ task, inputs, resume, disabled, resuming, onTask, onTaskMissing, onUnauthorized }: {
  task: Task; inputs: ProjectInputs; resume?: () => void; disabled?: boolean; resuming?: boolean;
  onTask: (task: Task, reset?: true) => void; onTaskMissing: (taskId: string) => void; onUnauthorized: () => void;
}) {
  const [run, setRun] = useState<AnalysisRun>();
  const [error, setError] = useState("");
  const [terminalOpen, setTerminalOpen] = useState(false);
  const paused = task.state === "paused";
  const runId = task.checkpoint.run_id ?? task.id;

  useEffect(() => {
    const controller = new AbortController();
    getAnalysisRun(task.project_id, runId, controller.signal).then((result) => {
      if (!controller.signal.aborted) setRun(result);
    }).catch((error: unknown) => {
      if (controller.signal.aborted) return;
      if (error instanceof ApiError && error.status === 401) onUnauthorized();
      else setError(error instanceof Error ? error.message : "读取原分析输入失败");
    });
    return () => controller.abort();
  }, [task.project_id, runId, onUnauthorized]);

  function subtitle(id: string | null) {
    return id ? inputs.subtitles.find((entry) => entry.subtitle_version_id === id)?.filename ?? id : "未选择";
  }

  return <article className="space-y-2 rounded-md border border-line p-3 text-sm">
    <h4 className="break-words font-medium">
      {run?.trial && <span className="mr-1.5 rounded bg-warning-tint px-1.5 py-0.5 text-xs text-warning">试运行</span>}
      {run?.name ?? `分析任务 #${task.creation_order}`} · {taskStateLabel(task)}
    </h4>
    {run && <dl className="grid gap-1 break-words text-ink-muted sm:grid-cols-[auto_1fr]">
      <dt>弹幕快照</dt><dd>{inputs.snapshots.find(({ id }) => id === run.snapshot_id)?.name ?? run.snapshot_id}</dd>
      {run.preset && <><dt>处理预设</dt><dd>{run.preset.name}（v{run.preset.version}）</dd></>}
      {run.preset?.subtitle_policy !== "none" && <>
        <dt>外语字幕</dt><dd>{subtitle(run.foreign_subtitle_version_id)}</dd>
        <dt>中文字幕</dt><dd>{subtitle(run.subtitle_version_id)}</dd>
      </>}
      {run.config && <><dt>模型</dt><dd>{run.config.model}</dd></>}
      {(task.checkpoint.total_batches ?? 1) > 1 && (
        <><dt>分批进度</dt><dd>已完成 {task.checkpoint.completed_batches ?? 0}/{task.checkpoint.total_batches} 批（{task.progress.done}/{task.progress.total ?? 0} 条）</dd></>
      )}
      {run.run_requirements && <><dt>临时要求</dt><dd className="whitespace-pre-wrap">{run.run_requirements}</dd></>}
    </dl>}
    {(error || task.error) && <p className="whitespace-pre-wrap break-words text-danger">
      {error || (task.error && `${task.error.message} · 本地错误码 ${task.error.code}`)}
    </p>}
    {paused && task.error?.code === "chatgpt_usage_limit" && <a className="primary inline-block w-fit"
      target="_blank" rel="noreferrer" href={CHATGPT_USAGE_URL}>管理 ChatGPT 用量</a>}
    {resume && <button type="button" className="secondary" disabled={disabled}
      onClick={resume}>{resuming ? "正在恢复…" : "继续分析"}</button>}
    {run?.strategy !== "skipped" && <details onToggle={(event) => setTerminalOpen(event.currentTarget.open)}>
      <summary className="w-fit cursor-pointer">查看分析终端</summary>
      {terminalOpen && <div className="mt-2 h-64 min-h-64 overflow-hidden rounded-md border border-line">
        <AnalysisTerminal task={task} visible={terminalOpen}
          onTask={onTask} onTaskMissing={onTaskMissing} onUnauthorized={onUnauthorized} />
      </div>}
    </details>}
  </article>;
}

export function AnalysisPanel({
  projectId, csrf, inputs, snapshots, task, trialTasks = [], pausedTasks, history, moreAttention, moreHistory,
  modelSettingsRevision, presetsRevision = 0, onSubmit, onResume, onStop, onTask, onTaskMissing, onInputsChanged, onWorkflow, onUnauthorized,
}: {
  projectId: string; csrf: string; inputs: ProjectInputs; snapshots: SourceSnapshot[]; task?: Task;
  trialTasks?: Task[];
  modelSettingsRevision: number; presetsRevision?: number; pausedTasks: Task[]; history: Task[]; moreAttention: ReactNode; moreHistory: ReactNode;
  onSubmit: (input: AnalysisInput, rerunFrom?: string) => Promise<void>;
  onResume: (task: Task) => Promise<void>;
  onStop: (task: Task) => Promise<void>;
  onTask: (task: Task, reset?: true) => void;
  onTaskMissing: (taskId: string) => void;
  onInputsChanged: () => Promise<void>; onWorkflow: (workflow: Workflow) => void; onUnauthorized: () => void;
}) {
  const { confirm } = useQuestion();
  const [settings, setSettings] = useState<ModelSettings>();
  const [presets, setPresets] = useState<PresetView[]>([]);
  const [presetId, setPresetId] = useState(BUILTIN_TRANSLATION_PRESET_ID);
  const [presetsError, setPresetsError] = useState("");
  const [refresh, setRefresh] = useState(0);
  const [runRequirements, setRunRequirements] = useState("");
  const [sampleMode, setSampleMode] = useState<"first" | "random" | "time_range">("first");
  const [sampleCount, setSampleCount] = useState("20");
  const [sampleSeed, setSampleSeed] = useState("");
  const [sampleStartSeconds, setSampleStartSeconds] = useState("0");
  const [sampleEndSeconds, setSampleEndSeconds] = useState("60");
  const [sampleMaxCount, setSampleMaxCount] = useState("50");
  const [selectedTrialId, setSelectedTrialId] = useState("");
  const [trialResult, setTrialResult] = useState<TrialRunResult>();
  const [trialLoading, setTrialLoading] = useState(false);
  const [trialError, setTrialError] = useState("");
  const [action, setAction] = useState<"analyse" | "trial" | "stop" | "skip" | "upload" | "select">();
  const [pendingLimit, setPendingLimit] = useState<{
    preflight: AnalysisPreflightResponse;
    payload: AnalysisPreflightInput;
    rerunFrom?: string;
    isTrial: boolean;
  }>();
  const [preflightUsage, setPreflightUsage] = useState<TokenUsage>();
  const [resuming, setResuming] = useState<string>();
  const [historyId, setHistoryId] = useState("");
  const [activeTab, setActiveTab] = useState<AnalysisTab>("terminal");
  const [requirementsOpen, setRequirementsOpen] = useState(false);
  const [error, setError] = useState("");
  const [dismissedFailure, setDismissedFailure] = useState<string>();
  const [settingsError, setSettingsError] = useState("");

  const workflow = inputs.workflow;
  const snapshot = snapshots.find((entry) => entry.id === workflow?.snapshot_id) ?? snapshots[0];
  const subtitles = {
    foreign: inputs.subtitles.find((entry) => entry.subtitle_version_id === workflow?.foreign_subtitle_id),
    chinese: inputs.subtitles.find((entry) => entry.subtitle_version_id === workflow?.chinese_subtitle_id),
  };
  const selectedPreset = presets.find((entry) => entry.id === presetId) ?? presets[0];
  const subtitlePolicy = selectedPreset?.subtitle_policy ?? "required";

  const activeFormal = !!task && taskActive(task);
  const activeTrial = trialTasks.find(taskActive);
  const pausedTrial = trialTasks.find((entry) => entry.state === "paused");
  const latestTrial = trialTasks[0];
  const latestFailedTrial = latestTrial && latestTrial.state === "failed" && !analysisStopped(latestTrial)
    ? latestTrial : undefined;
  const active = activeFormal || !!activeTrial;
  const succeeded = task?.id === workflow?.analysis_id && task?.state === "succeeded";
  const skipped = succeeded && task.checkpoint.analysis_skipped;
  const complete = succeeded && !skipped;
  const running = action === "analyse" || activeFormal;
  const trialRunning = action === "trial" || !!activeTrial;
  const disabled = !!action || !!resuming || active;

  const chinese = subtitles.chinese?.cue_count ? subtitles.chinese.subtitle_version_id : null;
  const foreign = subtitles.foreign?.cue_count ? subtitles.foreign.subtitle_version_id : null;
  const duplicate = subtitlePolicy !== "none" && !!chinese && chinese === foreign;
  const subtitleConditionMet = subtitlePolicy === "none"
    ? true
    : subtitlePolicy === "optional"
      ? !duplicate
      : !!(chinese || foreign) && !duplicate;
  const current = settings;
  const canSubmit = !!snapshot && !!current?.configured && subtitleConditionMet;
  const reused = succeeded && task.checkpoint.analysis_reused;
  const failureKey = task?.error ? `${task.id}:${task.version}` : undefined;
  const taskError = !running && !analysisStopped(task) && failureKey !== dismissedFailure ? task?.error : undefined;

  const completedTrials = trialTasks.filter((entry) => entry.state === "succeeded");
  const activeTrialViewId = completedTrials.some((entry) => entry.id === selectedTrialId)
    ? selectedTrialId
    : completedTrials[0]?.id ?? "";

  function report(error: unknown) {
    if (error instanceof ApiError && error.status === 401) onUnauthorized();
    else setError(error instanceof Error ? error.message : "请求失败");
  }

  useEffect(() => {
    const controller = new AbortController();
    setSettings(undefined);
    setSettingsError("");
    getModelSettings(controller.signal).then((next) => {
      if (!controller.signal.aborted) setSettings(next);
    }).catch((error: unknown) => {
      if (controller.signal.aborted) return;
      if (error instanceof ApiError && error.status === 401) onUnauthorized();
      else setSettingsError(error instanceof Error ? error.message : "读取模型设置失败");
    });
    return () => controller.abort();
  }, [modelSettingsRevision, refresh, onUnauthorized]);

  useEffect(() => {
    const controller = new AbortController();
    setPresetsError("");
    listPresets(false, controller.signal).then((items) => {
      if (controller.signal.aborted) return;
      setPresets(items);
      setPresetId((currentId) => items.some((item) => item.id === currentId)
        ? currentId
        : items[0]?.id ?? BUILTIN_TRANSLATION_PRESET_ID);
    }).catch((err: unknown) => {
      if (controller.signal.aborted) return;
      if (err instanceof ApiError && err.status === 401) onUnauthorized();
      else setPresetsError(err instanceof Error ? err.message : "读取预设失败");
    });
    return () => controller.abort();
  }, [presetsRevision, onUnauthorized]);

  useEffect(() => {
    if (!activeTrialViewId) {
      setTrialResult(undefined);
      return;
    }
    const controller = new AbortController();
    setTrialLoading(true);
    setTrialError("");
    getTrialRunItems(projectId, activeTrialViewId, controller.signal).then((res) => {
      if (!controller.signal.aborted) setTrialResult(res);
    }).catch((err: unknown) => {
      if (controller.signal.aborted) return;
      if (err instanceof ApiError && err.status === 401) onUnauthorized();
      else setTrialError(err instanceof Error ? err.message : "读取试运行结果失败");
    }).finally(() => {
      if (!controller.signal.aborted) setTrialLoading(false);
    });
    return () => controller.abort();
  }, [projectId, activeTrialViewId, onUnauthorized]);

  async function upload(language: SubtitleLanguage, file: File) {
    setError("");
    const format = file.name.split(".").pop()?.toLowerCase();
    if (format !== "ass" && format !== "srt" && format !== "txt") {
      setError("请选择 ASS、SRT 或内含 ASS、SRT 字幕的 TXT 文件");
      return;
    }
    setAction("upload");
    try {
      await uploadSubtitle(projectId, file, format, csrf, language);
      await onInputsChanged();
    } catch (error) {
      report(error);
    } finally {
      setAction(undefined);
    }
  }

  async function choose(id: string) {
    setError("");
    setAction("select");
    try {
      onWorkflow(await selectSnapshot(projectId, id, csrf));
    } catch (error) {
      report(error);
    } finally {
      setAction(undefined);
    }
  }

  async function clear(language: SubtitleLanguage) {
    setError("");
    setAction("upload");
    try {
      onWorkflow(await clearSubtitleLanguage(projectId, language, csrf));
    } catch (error) {
      report(error);
    } finally {
      setAction(undefined);
    }
  }

  function buildSampleSelection(): SampleSelection | string {
    if (sampleMode === "first") {
      const count = Number(sampleCount.trim());
      if (!Number.isInteger(count) || count < 1 || count > 200) return "抽样条数须为 1 到 200 的整数。";
      return { mode: "first", count };
    }
    if (sampleMode === "random") {
      const count = Number(sampleCount.trim());
      if (!Number.isInteger(count) || count < 1 || count > 200) return "抽样条数须为 1 到 200 的整数。";
      const seedText = sampleSeed.trim();
      if (!seedText) return { mode: "random", count };
      const seed = Number(seedText);
      if (!Number.isInteger(seed) || seed < 0 || seed > 2147483647) {
        return "随机种子须为 0 到 2147483647 的整数。";
      }
      return { mode: "random", count, seed };
    }
    const startSec = Number(sampleStartSeconds.trim());
    const endSec = Number(sampleEndSeconds.trim());
    const maxCount = Number(sampleMaxCount.trim());
    if (!Number.isFinite(startSec) || startSec < 0 || !Number.isFinite(endSec) || endSec < startSec) {
      return "请输入合法的起止时间（秒），且结束时间不能早于开始时间。";
    }
    if (!Number.isInteger(maxCount) || maxCount < 1 || maxCount > 200) {
      return "最多条数须为 1 到 200 的整数。";
    }
    return {
      mode: "time_range",
      start_ms: Math.round(startSec * 1000),
      end_ms: Math.round(endSec * 1000),
      max_count: maxCount,
    };
  }

  function buildAnalysisPayload(isTrial: boolean, sample?: SampleSelection): AnalysisPreflightInput {
    assertSnapshotAndSettings();
    const cleanedRequirements = runRequirements.trim();
    return {
      snapshot_id: snapshot!.id,
      subtitle_version_id: subtitlePolicy === "none" ? null : chinese,
      foreign_subtitle_version_id: subtitlePolicy === "none" ? null : foreign,
      llm_config_version: current!.version,
      ...(selectedPreset ? { preset_id: selectedPreset.id, preset_version: selectedPreset.current_version } : {}),
      ...(cleanedRequirements ? { run_requirements: cleanedRequirements } : {}),
      ...(isTrial ? { trial: true, sample } : {}),
    };
  }

  function assertSnapshotAndSettings() {
    if (!snapshot || !current) throw new Error("配置尚未就绪");
  }

  async function submitChecked(
    payload: AnalysisPreflightInput,
    options: { batchMode: "single" | "auto"; forceSingleBatch?: boolean; rerunFrom?: string; isTrial: boolean },
  ) {
    setActiveTab(options.isTrial ? "trial" : "terminal");
    setAction(options.isTrial ? "trial" : "analyse");
    try {
      await onSubmit({
        ...payload,
        batch_mode: options.batchMode,
        ...(options.forceSingleBatch ? { force_single_batch: true } : {}),
      }, options.rerunFrom);
    } catch (error) {
      report(error);
    } finally {
      setAction(undefined);
    }
  }

  async function analyse(mode: "start" | "rerun" = "start") {
    if (disabled || !canSubmit || complete !== (mode === "rerun")) return;
    setError("");
    setDismissedFailure(failureKey);
    const payload = buildAnalysisPayload(false);
    const rerunFrom = mode === "rerun" ? task?.id : undefined;
    setActiveTab("terminal");
    setAction("analyse");
    try {
      const check = await preflightAnalysis(projectId, payload, csrf);
      setPreflightUsage({ input_tokens: check.input_tokens, input_source: check.input_source });
      if (check.would_exceed) {
        setAction(undefined);
        setPendingLimit({ preflight: check, payload, rerunFrom, isTrial: false });
        return;
      }
      await onSubmit({ ...payload, batch_mode: "single" }, rerunFrom);
    } catch (error) {
      report(error);
    } finally {
      setAction(undefined);
    }
  }

  async function startTrial() {
    if (disabled || !canSubmit) return;
    const sample = buildSampleSelection();
    if (typeof sample === "string") {
      setError(sample);
      return;
    }
    setError("");
    const payload = buildAnalysisPayload(true, sample);
    setActiveTab("trial");
    setAction("trial");
    try {
      const check = await preflightAnalysis(projectId, payload, csrf);
      setPreflightUsage({ input_tokens: check.input_tokens, input_source: check.input_source });
      if (check.would_exceed) {
        setAction(undefined);
        setPendingLimit({ preflight: check, payload, isTrial: true });
        return;
      }
      await onSubmit({ ...payload, batch_mode: "single" });
    } catch (error) {
      report(error);
    } finally {
      setAction(undefined);
    }
  }

  async function resume(paused: Task) {
    if (disabled) return;
    setError("");
    setActiveTab(paused.checkpoint.trial ? "trial" : "terminal");
    setResuming(paused.id);
    try {
      await onResume(paused);
    } catch (error) {
      report(error);
    } finally {
      setResuming(undefined);
    }
  }

  async function stop(target = task) {
    if (!target || !taskActive(target) || action) return;
    setError("");
    setAction("stop");
    try {
      await onStop(target);
    } catch (error) {
      report(error);
    } finally {
      setAction(undefined);
    }
  }

  async function skip() {
    if (disabled || !snapshot || complete || skipped) return;
    if (!await confirm({
      title: "跳过弹幕智能分析？",
      message: "进入人工审核时，所有弹幕都会默认勾选，你可以逐条取消。",
      confirmLabel: "跳过分析",
    })) return;
    setError("");
    setDismissedFailure(failureKey);
    setAction("skip");
    try {
      await onSubmit({
        skip_analysis: true, snapshot_id: snapshot.id,
        subtitle_version_id: subtitles.chinese?.subtitle_version_id ?? null,
        foreign_subtitle_version_id: subtitles.foreign?.subtitle_version_id ?? null,
      });
    } catch (error) {
      report(error);
    } finally {
      setAction(undefined);
    }
  }

  const historyTask = history.find((entry) => entry.id === historyId);
  const terminalTask = (action === "analyse" && !activeFormal) || skipped || reused ? undefined : task;
  const formalCompletedLabel = reused ? "已复用结果" : skipped ? "已跳过" : "分析完成";
  const formalStatus = action === "stop" && activeFormal
    ? { tone: "warning" as StatusTone, label: "正在停止" }
    : taskStatus(task, running, action === "analyse" ? "正在提交" : "分析中", formalCompletedLabel);
  const trialStatus = action === "stop" && activeTrial
    ? { tone: "warning" as StatusTone, label: "正在停止" }
    : taskStatus(activeTrial ?? latestFailedTrial ?? latestTrial, trialRunning,
      action === "trial" ? "正在提交" : "试运行中", "试运行完成");
  const overallStatus = running ? formalStatus : trialRunning ? trialStatus
    : formalStatus.tone === "idle" && trialStatus.tone !== "idle" ? trialStatus : formalStatus;
  const errorText = [
    error,
    taskError ? `${taskError.message} · 本地错误码 ${taskError.code}` : "",
    presetsError,
    settingsError,
  ].filter(Boolean).join(" · ");
  const statusNotice = errorText
    || (!current ? "正在读取模型配置…"
      : !current.configured
        ? current.provider === "chatgpt_subscription"
          ? "请在设置中登录此模型使用的 ChatGPT 账户。"
          : "请在设置中保存模型 API 密钥。"
        : subtitlePolicy === "required" && !chinese && !foreign
          ? "当前预设需要至少选择一份中文或外语字幕。"
          : duplicate
            ? "请选择不同的外语和中文字幕。"
            : complete
              ? `${snapshot?.name ?? "当前快照"}${reused ? " · 已复用分析结果" : "分析"}`
              : skipped
                ? "已跳过智能分析"
                : "临时补充要求仅用于下一次试运行或正式分析，不修改预设。");
  const statusRole: "alert" | "status" | undefined = errorText ? "alert" : duplicate ? "status" : undefined;
  const statusTone = errorText ? "text-danger" : duplicate ? "text-warning" : "text-ink-muted";
  const requirementsFilled = !!runRequirements.trim();
  const tabButtonClass = (tab: AnalysisTab) => `inline-flex h-9 shrink-0 items-center gap-1.5 border-b-2 px-3
    text-xs font-medium transition-colors ${activeTab === tab
      ? "border-accent-line bg-canvas text-accent-strong"
      : "border-transparent text-ink-muted hover:bg-panel hover:text-ink"}`;

  return <>
    <section aria-label="弹幕智能分析"
      className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden rounded-lg border border-line bg-panel">
      <div className="shrink-0 space-y-2 border-b border-line bg-panel p-3">
        <div className="flex min-w-0 items-center gap-2 text-sm">
          <label htmlFor="analysis-preset" className="shrink-0 font-medium">处理预设</label>
          <select id="analysis-preset"
            className="min-w-0 flex-1 rounded-md border border-line-strong bg-panel px-2.5 py-2 text-sm text-ink disabled:opacity-50 md:max-w-[28rem]"
            value={selectedPreset?.id ?? ""} disabled={disabled || presets.length === 0}
            onChange={(event) => setPresetId(event.currentTarget.value)}>
            {presets.map((entry) => (
              <option key={entry.id} value={entry.id}>
                {entry.name}{entry.builtin ? "（内置）" : `（v${entry.current_version}）`}
              </option>
            ))}
          </select>
        </div>

        <div className="flex min-w-0 items-center gap-3 overflow-hidden rounded-md border border-line bg-panel-muted px-3 py-1 text-xs text-ink-muted">
          {selectedPreset ? <>
            <span className="shrink-0 whitespace-nowrap">字幕要求：{subtitlePolicyLabels[selectedPreset.subtitle_policy]}</span>
            <span className="min-w-0 max-w-[14rem] truncate whitespace-nowrap" title={current?.model}>
              当前模型：{current?.model ?? "未读取"}
            </span>
            <span className="shrink-0 whitespace-nowrap">正式范围：共 {snapshot?.item_count ?? 0} 条弹幕</span>
            <span className="min-w-0 flex-1 truncate whitespace-nowrap text-ink-secondary"
              title={selectedPreset.description || undefined}>
              {selectedPreset.description || "未填写预设说明"}
            </span>
          </> : <span className="truncate">正在读取处理预设…</span>}
        </div>

        <form aria-label="分析配置与操作" className="space-y-2"
          onSubmit={(event) => { event.preventDefault(); void analyse(); }}>
          <div className="grid min-w-0 items-center gap-2 md:grid-cols-[minmax(10rem,1.15fr)_minmax(10rem,1fr)_minmax(10rem,1fr)]">
            {snapshots.length > 1 ? <label className="flex min-h-9 min-w-0 items-center gap-2 rounded-md border border-line-strong bg-panel px-2.5 focus-within:border-accent-focus focus-within:ring-1 focus-within:ring-accent-focus">
              <span className="shrink-0 text-xs text-ink-muted">弹幕快照</span>
              <select className="min-w-0 flex-1 border-0 bg-transparent py-2 text-sm text-ink outline-none disabled:opacity-50"
                value={snapshot?.id ?? ""} disabled={disabled} onChange={(event) => void choose(event.currentTarget.value)}>
                {snapshots.map((entry) => <option key={entry.id} value={entry.id}>{entry.name}</option>)}
              </select>
            </label> : <div className="flex min-h-9 min-w-0 items-center gap-2 rounded-md border border-line-strong bg-panel px-2.5">
              <span className="shrink-0 text-xs text-ink-muted">弹幕快照</span>
              <span className="min-w-0 flex-1 truncate py-2 text-sm text-ink" title={snapshot?.name}>
                {snapshot?.name ?? "未选择"}
              </span>
            </div>}

            {subtitlePolicy === "none" ? (
              <div className="min-h-9 min-w-0 rounded-md border border-line bg-panel-muted px-3 py-2 text-sm leading-5 text-ink-muted md:col-span-2">
                当前预设不使用字幕，已上传字幕不会发送给模型。
              </div>
            ) : subtitleFields.map(({ language, label }) => {
              const subtitle = subtitles[language];
              const value = subtitle?.filename ?? subtitle?.format.toUpperCase();
              const shownLabel = subtitlePolicy === "optional" ? `${label}（可选）` : label;
              return <div key={language}
                className="flex min-h-9 min-w-0 items-center gap-2 rounded-md border border-line-strong bg-panel px-2.5">
                <span className="shrink-0 text-xs text-ink-muted">{shownLabel}</span>
                <label className="relative min-w-0 flex-1">
                  <input className="peer sr-only" type="file" aria-label={label} accept=".ass,.srt,.txt"
                    disabled={disabled} onChange={(event) => {
                      const file = event.currentTarget.files?.[0];
                      event.currentTarget.value = "";
                      if (file) void upload(language, file);
                    }} />
                  <span className={`block cursor-pointer truncate rounded px-1.5 py-2 text-sm hover:bg-accent-tint
                    peer-focus-visible:ring-2 peer-focus-visible:ring-accent-focus peer-disabled:cursor-not-allowed
                    peer-disabled:opacity-50 ${value ? "text-ink" : "text-ink-muted"}`}
                    title={value ?? "支持 ASS、SRT 及内含 ASS 或 SRT 字幕的 TXT 文件"}>{value ?? "选择文件"}</span>
                </label>
                {subtitle && <button type="button"
                  className="shrink-0 rounded px-2 py-1.5 text-sm text-ink-muted hover:bg-panel-muted hover:text-ink disabled:opacity-50"
                  title={`清除${label}`} aria-label={`清除${label}`} disabled={disabled} onClick={() => void clear(language)}>×</button>}
              </div>;
            })}
          </div>

          <div className="flex min-h-8 min-w-0 items-center justify-between gap-2">
            <div className="flex min-w-0 flex-1 items-center gap-2 text-xs">
              <span className="shrink-0 text-ink-muted">当前分析快照</span>
              <span className="min-w-0 truncate font-medium text-ink" title={snapshot?.name}>
                {snapshot?.name ?? "未选择"}
              </span>
              {reused && <span className="shrink-0 rounded bg-accent-tint px-1.5 py-0.5 text-[0.6875rem] text-accent">
                已复用
              </span>}
            </div>
            <div className="flex shrink-0 items-center gap-1.5">
              <button type="button"
                className={requirementsFilled
                  ? "secondary whitespace-nowrap border-accent-line bg-accent-tint text-accent-strong hover:bg-accent-selected"
                  : actionSecondary}
                disabled={disabled} aria-haspopup="dialog" aria-expanded={requirementsOpen}
                aria-label={requirementsFilled ? "临时补充要求（已填写）" : "临时补充要求"}
                title={requirementsFilled ? runRequirements.trim() : "仅本次运行生效"}
                onClick={() => setRequirementsOpen(true)}>
                {requirementsFilled && <span aria-hidden="true" className="mr-1.5 inline-block size-1.5 rounded-full bg-accent-dot" />}
                临时补充要求
                {requirementsFilled && <span className="sr-only">（已填写）</span>}
              </button>
              {!complete && !skipped && !active && <button type="button" className={actionSecondary}
                disabled={disabled || !snapshot} onClick={() => void skip()}>
                {action === "skip" ? "正在跳过…" : "跳过分析"}
              </button>}
              {complete && <button type="button" className={actionSecondary}
                disabled={disabled || !canSubmit} onClick={() => void analyse("rerun")}>
                重新分析
              </button>}
              {activeFormal || action === "stop" ? <button type="button" className={actionDanger}
                disabled={!!action} onClick={() => void stop(task)}>
                {action === "stop" ? "正在停止…" : "停止分析"}
              </button> : <button type="submit"
                className={complete
                  ? "rounded-md border border-success-line bg-success-tint px-3 py-2 text-sm font-medium text-success disabled:cursor-not-allowed disabled:opacity-50"
                  : actionPrimary}
                disabled={disabled || complete || !canSubmit}>
                {running && <Spinner />}
                {complete ? "分析已完成" : running ? "正在提交…" : task?.state === "failed" ? "重新分析" : "开始分析"}
              </button>}
            </div>
          </div>
        </form>

        <div className="flex h-7 min-w-0 items-center gap-2 overflow-hidden text-xs text-ink-muted">
          <p role={statusRole} title={statusNotice} className={`min-w-0 truncate ${statusTone}`}>{statusNotice}</p>
          {settingsError && <button type="button"
            className="shrink-0 rounded border border-line-strong bg-panel px-2 py-0.5 text-xs font-medium text-ink hover:bg-panel-muted"
            onClick={() => setRefresh((value) => value + 1)}>重新读取模型配置</button>}
          {taskError?.code === "chatgpt_usage_limit" && <a
            className="shrink-0 font-medium text-accent hover:text-accent-strong"
            target="_blank" rel="noreferrer" href={CHATGPT_USAGE_URL}>管理 ChatGPT 用量</a>}
        </div>
      </div>

      <div className="flex min-h-0 flex-1 flex-col overflow-hidden">
        <div role="tablist" aria-label="分析面板" className="flex shrink-0 items-stretch justify-between border-b border-line bg-panel-muted">
          <div className="flex min-w-0 items-stretch">
            <button id="analysis-tab-terminal" type="button" role="tab"
              aria-selected={activeTab === "terminal"} aria-controls="analysis-panel-terminal"
              tabIndex={activeTab === "terminal" ? 0 : -1} className={tabButtonClass("terminal")}
              onClick={() => setActiveTab("terminal")}>
              <span aria-hidden="true" className={`size-1.5 rounded-full ${statusDotClass(formalStatus.tone)}`} />
              分析终端
            </button>
            <button id="analysis-tab-trial" type="button" role="tab"
              aria-selected={activeTab === "trial"} aria-controls="analysis-panel-trial"
              tabIndex={activeTab === "trial" ? 0 : -1} className={tabButtonClass("trial")}
              onClick={() => setActiveTab("trial")}>
              <span aria-hidden="true" className={`size-1.5 rounded-full ${statusDotClass(trialStatus.tone)}`} />
              试运行
            </button>
            <button id="analysis-tab-history" type="button" role="tab"
              aria-selected={activeTab === "history"} aria-controls="analysis-panel-history"
              tabIndex={activeTab === "history" ? 0 : -1} className={tabButtonClass("history")}
              onClick={() => setActiveTab("history")}>
              分析记录
            </button>
          </div>
          <div className="flex shrink-0 items-center gap-2 px-3 text-xs text-ink-muted">
            <span aria-hidden="true" className={`size-2 rounded-full ${statusDotClass(overallStatus.tone)}`} />
            <span role="status" className="whitespace-nowrap">{overallStatus.label}</span>
          </div>
        </div>

        <div id="analysis-panel-terminal" role="tabpanel" aria-labelledby="analysis-tab-terminal"
          hidden={activeTab !== "terminal"} className="min-h-0 flex-1 overflow-hidden">
          <div className="flex h-full min-h-0 flex-col overflow-hidden">
            {running || terminalTask ? <AnalysisTerminal key={terminalTask?.id ?? "submitting"} task={terminalTask}
              visible={activeTab === "terminal"} preflightUsage={preflightUsage}
              onTask={onTask} onTaskMissing={onTaskMissing} onUnauthorized={onUnauthorized} /> : (
              <div className="flex h-full min-h-0 flex-col items-center justify-center gap-2 overflow-y-auto bg-canvas p-6 text-center">
                <p className="text-sm font-medium text-ink-secondary">
                  {skipped ? "已跳过智能分析" : reused ? "已复用之前的分析结果" : "还没有分析输出"}
                </p>
                <p className="text-xs text-ink-muted">
                  {skipped || reused ? "本次运行没有新的模型输出。" : "开始分析后，模型输出会实时显示在这里。"}
                </p>
              </div>
            )}
          </div>
        </div>

        <div id="analysis-panel-trial" role="tabpanel" aria-labelledby="analysis-tab-trial"
          hidden={activeTab !== "trial"} className="min-h-0 flex-1 overflow-hidden">
          <div className="h-full min-h-0 space-y-4 overflow-y-auto overscroll-contain bg-canvas p-4 text-sm">
            <div className="flex min-w-0 items-baseline justify-between gap-3">
              <h3 className="font-semibold text-ink">小样本试运行</h3>
              <p className="truncate text-xs text-ink-muted">不影响正式审核与发送</p>
            </div>
            <div className="flex flex-wrap items-end gap-3">
              <label className="field">抽样方式
                <select value={sampleMode} disabled={disabled}
                  onChange={(event) => setSampleMode(event.currentTarget.value as typeof sampleMode)}>
                  <option value="first">前若干条</option>
                  <option value="random">可重现随机抽样</option>
                  <option value="time_range">指定时间范围</option>
                </select>
              </label>
              {sampleMode !== "time_range" ? (
                <label className="field w-28">抽样条数
                  <input type="number" min={1} max={200} value={sampleCount} disabled={disabled}
                    onChange={(event) => setSampleCount(event.currentTarget.value)} />
                </label>
              ) : (
                <>
                  <label className="field w-28">开始（秒）
                    <input type="number" min={0} step="1" value={sampleStartSeconds} disabled={disabled}
                      onChange={(event) => setSampleStartSeconds(event.currentTarget.value)} />
                  </label>
                  <label className="field w-28">结束（秒）
                    <input type="number" min={0} step="1" value={sampleEndSeconds} disabled={disabled}
                      onChange={(event) => setSampleEndSeconds(event.currentTarget.value)} />
                  </label>
                  <label className="field w-28">最多条数
                    <input type="number" min={1} max={200} value={sampleMaxCount} disabled={disabled}
                      onChange={(event) => setSampleMaxCount(event.currentTarget.value)} />
                  </label>
                </>
              )}
              {sampleMode === "random" && (
                <>
                  <label className="field w-36">随机种子（可选）
                    <input type="number" min={0} max={2147483647} placeholder="留空自动生成" value={sampleSeed}
                      disabled={disabled} onChange={(event) => setSampleSeed(event.currentTarget.value)} />
                  </label>
                  {trialResult?.run.sample?.seed != null && (
                    <button type="button" className="secondary" disabled={disabled}
                      onClick={() => setSampleSeed(String(trialResult.run.sample!.seed))}>
                      沿用上次种子（{trialResult.run.sample.seed}）
                    </button>
                  )}
                </>
              )}
              {activeTrial ? (
                <button type="button"
                  className="secondary border-danger-line text-danger hover:bg-danger-tint"
                  disabled={!!action} onClick={() => void stop(activeTrial)}>
                  {action === "stop" ? "正在停止…" : "停止试运行"}
                </button>
              ) : (
                <button type="button" className="secondary" disabled={disabled || !canSubmit}
                  onClick={() => void startTrial()}>
                  {trialRunning ? "正在试运行…" : "开始试运行"}
                </button>
              )}
            </div>

            {pausedTrial && (
              <SavedAnalysis task={pausedTrial} inputs={inputs}
                resume={() => void resume(pausedTrial)} disabled={disabled} resuming={resuming === pausedTrial.id}
                onTask={onTask} onTaskMissing={onTaskMissing} onUnauthorized={onUnauthorized} />
            )}

            {latestFailedTrial && !activeTrial && (
              <SavedAnalysis task={latestFailedTrial} inputs={inputs}
                onTask={onTask} onTaskMissing={onTaskMissing} onUnauthorized={onUnauthorized} />
            )}

            {activeTrial && (
              <div className="h-72 min-h-72 overflow-hidden rounded-md border border-line">
                <AnalysisTerminal key={`trial:${activeTrial.id}`} task={activeTrial} visible={activeTab === "trial"}
                  preflightUsage={preflightUsage}
                  onTask={onTask} onTaskMissing={onTaskMissing} onUnauthorized={onUnauthorized} />
              </div>
            )}

            {completedTrials.length > 0 && (
              <div className="space-y-2 border-t border-line pt-4">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <label className="flex items-center gap-2">
                    <span className="font-medium">查看试运行结果</span>
                    <select className="rounded-md border border-line-strong bg-panel px-2.5 py-2 text-sm"
                      value={activeTrialViewId} onChange={(event) => setSelectedTrialId(event.currentTarget.value)}>
                      {completedTrials.map((entry) => (
                        <option key={entry.id} value={entry.id}>
                          第 {entry.creation_order} 个任务 · {entry.progress.done} 条
                        </option>
                      ))}
                    </select>
                  </label>
                </div>
                {trialLoading && <p className="text-ink-muted">正在读取试运行明细…</p>}
                {trialError && <p role="alert" className="text-danger">{trialError}</p>}
                {trialResult && (
                  <div className="space-y-2">
                    <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-ink-muted">
                      <span>[试运行] {trialResult.run.preset?.name ?? "默认翻译过滤"}</span>
                      {trialResult.run.sample && (
                        <span>
                          抽样 {trialResult.run.sample.sampled_count}/{trialResult.run.sample.total_items} 条
                          {trialResult.run.sample.seed != null ? ` · 种子 ${trialResult.run.sample.seed}` : ""}
                        </span>
                      )}
                      {trialResult.run.strategy === "generic_filter" ? (
                        <span>
                          保留 {trialResult.counts.keep} · 排除 {trialResult.counts.exclude} · 待核对 {trialResult.counts.review}
                        </span>
                      ) : (
                        <span>
                          翻译 {trialResult.counts.translation} · 其他 {trialResult.counts.other} · 待核对 {trialResult.counts.needs_review}
                        </span>
                      )}
                    </div>
                    <div className="overflow-x-auto rounded border border-line">
                      <table className="w-full text-left text-xs">
                        <thead className="bg-panel-muted">
                          <tr>
                            <th className="p-2">时间</th>
                            <th className="p-2">弹幕</th>
                            <th className="p-2">结果</th>
                            <th className="p-2">理由与依据</th>
                          </tr>
                        </thead>
                        <tbody>
                          {trialResult.items.map((item) => {
                            const cls = item.classification;
                            const label = cls?.result_kind === "generic_filter" && cls.decision
                              ? decisionLabels[cls.decision]
                              : cls?.diagnostic === "needs_review"
                                ? "待人工核对"
                                : cls?.category === "translation"
                                  ? "翻译"
                                  : cls?.category === "other"
                                    ? "其他"
                                    : "未分类";
                            return (
                              <tr key={item.item_id} className="border-t">
                                <td className="whitespace-nowrap p-2 tabular-nums">{formatDuration(item.time_ms)}</td>
                                <td className="p-2 break-words">{item.text}</td>
                                <td className="whitespace-nowrap p-2">{label}</td>
                                <td className="p-2 break-words text-ink-muted">
                                  {cls?.reason ?? ""}
                                  {item.evidence_cues.length > 0 && (
                                    <div className="mt-0.5 text-[0.6875rem]">
                                      依据：{item.evidence_cues.map((cue) => cue.plaintext).join(" / ")}
                                    </div>
                                  )}
                                </td>
                              </tr>
                            );
                          })}
                        </tbody>
                      </table>
                    </div>
                  </div>
                )}
              </div>
            )}
          </div>
        </div>

        <div id="analysis-panel-history" role="tabpanel" aria-labelledby="analysis-tab-history"
          hidden={activeTab !== "history"} className="min-h-0 flex-1 overflow-hidden">
          <div className="h-full min-h-0 space-y-4 overflow-y-auto overscroll-contain bg-canvas p-4 text-sm">
            {(pausedTasks.length > 0 || moreAttention) && <section aria-label="可继续的分析" className="space-y-2">
              <h3 className="font-semibold text-ink">可继续的分析</h3>
              {pausedTasks.map((entry) => <SavedAnalysis key={entry.id} task={entry} inputs={inputs}
                resume={() => void resume(entry)} disabled={disabled} resuming={resuming === entry.id}
                onTask={onTask} onTaskMissing={onTaskMissing} onUnauthorized={onUnauthorized} />)}
              {moreAttention}
            </section>}

            {(history.length > 0 || moreHistory) && <section aria-label="历史分析记录" className="space-y-2">
              <h3 className="font-semibold text-ink">历史分析记录</h3>
              {history.length > 0 && <label className="field max-w-md">选择分析记录
                <select value={historyTask?.id ?? ""} onChange={(event) => setHistoryId(event.currentTarget.value)}>
                  <option value="">请选择</option>
                  {history.map((entry) => <option key={entry.id} value={entry.id}>
                    第 {entry.creation_order} 个任务 · {taskStateLabel(entry)}
                  </option>)}
                </select>
              </label>}
              {historyTask && <SavedAnalysis key={historyTask.id} task={historyTask} inputs={inputs}
                onTask={onTask} onTaskMissing={onTaskMissing} onUnauthorized={onUnauthorized} />}
              {moreHistory}
            </section>}

            {history.length === 0 && !moreHistory && pausedTasks.length === 0 && !moreAttention && (
              <p className="text-xs text-ink-muted">还没有历史分析记录。</p>
            )}
          </div>
        </div>
      </div>
    </section>

    {requirementsOpen && <RunRequirementsDialog value={runRequirements}
      onDismiss={() => setRequirementsOpen(false)}
      onSave={(next) => { setRunRequirements(next); setRequirementsOpen(false); }} />}
    {pendingLimit && (
      <AnalysisLimitDialog
        preflight={pendingLimit.preflight}
        onCancel={() => setPendingLimit(undefined)}
        onBatch={() => {
          const currentPending = pendingLimit;
          setPendingLimit(undefined);
          void submitChecked(currentPending.payload, {
            batchMode: "auto", rerunFrom: currentPending.rerunFrom, isTrial: currentPending.isTrial,
          });
        }}
        onForceSingle={() => {
          const currentPending = pendingLimit;
          setPendingLimit(undefined);
          void submitChecked(currentPending.payload, {
            batchMode: "single", forceSingleBatch: true,
            rerunFrom: currentPending.rerunFrom, isTrial: currentPending.isTrial,
          });
        }}
      />
    )}
  </>;
}
