import { diagnosticFetch, diagnosticJson, report } from "./diagnostics";
import { fetchWithCsrfRecovery } from "./localCsrf";

export type Session = { csrf_token: string };

export type ProjectInput = {
  name?: string;
  source_bvid?: string | null;
  target_bvid: string;
  source_page?: number | null;
  target_page: number;
};

export type Project = ProjectInput & {
  id: string;
  creation_order: number;
  name: string;
  completed: boolean;
  send_needs_review: boolean;
  send_partial_failure: boolean;
  activity: { stage: TaskKind | "review"; running: boolean; active: boolean };
  send_queue: { position: number; total: number } | null;
  publication_status?: keyof typeof publicationLabels | null;
  preload_publish_at?: number | null;
};

export const publicationLabels = {
  waiting: "正在等待稿件公开",
  checking: "核对计划公开时间",
  blocked: "等待进一步操作",
  awaiting_decision: "稿件已公开，等待确认装填",
};

export type TaskState =
  | "queued" | "running" | "backoff" | "pausing" | "paused" | "cancelling" | "cancelled" | "succeeded" | "failed" | "needs_review";
export type TaskKind = "import" | "download" | "classify" | "send";
export type TaskView = "attention" | "history";

export type SendAccountProgress = {
  state: "ready" | "sending" | "waiting" | "finished";
  next_attempt_at: string | null;
  error: Task["error"];
};

export type TokenCountSource = "provider_api" | "local_estimate";
export type LimitSource = "provider_catalog" | "known_model" | "conservative_default";
export type BatchMode = "single" | "auto";
export type TokenUsage = {
  input_tokens?: number | null;
  output_tokens?: number | null;
  reasoning_tokens?: number | null;
  context_tokens?: number | null;
  estimated?: boolean;
  input_source?: TokenCountSource | null;
  batch_index?: number | null;
  batch_count?: number | null;
  cumulative_input_tokens?: number | null;
  cumulative_output_tokens?: number | null;
};

export type Task = {
  id: string;
  project_id: string;
  creation_order: number;
  kind: TaskKind;
  state: TaskState;
  version: number;
  progress: { done: number; total: number | null; failed: number; skipped: number; unknown: number; withdrawn: number };
  checkpoint: {
    automatic_retry_started?: boolean;
    source?: DownloadSource;
    completed_batches?: number; total_batches?: number; in_flight_batch?: number | null;
    token_usage?: TokenUsage | null;
    run_id?: string; batch_id?: string; started?: boolean;
    runtime?: { elapsed_ms: number; active_since: string | null };
    source_snapshot_id?: string | null; analysis_reused?: boolean; trial?: boolean;
    next_send_task_id?: string | null; waiting_after_priority?: boolean; primary_only?: boolean; secondary_upgrade_id?: string | null; analysis_skipped?: boolean;
    share_count?: number;
    publication?: "pending" | "dispatch" | "returned" | null;
    publication_first_pending?: boolean;
    publication_first_delivery_id?: string;
    publication_first_needs_review?: boolean;
    publication_retry_at?: string | null;
    accounts?: Partial<Record<BilibiliAccountRole, SendAccountProgress>>;
  };
  next_attempt_at: string | null;
  error: { code: string; message: string; retryable: boolean; retries_exhausted?: boolean } | null;
};

export type Page<T> = { items: T[]; next_cursor: string | null };

export class ApiError extends Error {
  constructor(readonly status: number, message: string, readonly code?: string) {
    super(message);
  }
}

async function requestResponse(path: string, init?: RequestInit): Promise<Response> {
  const response = await fetchWithCsrfRecovery(
    (options) => diagnosticFetch("api", `/api/v1${path}`, options), init,
  );
  if (!response.ok) {
    const body = await diagnosticJson("api", response).catch(() => undefined);
    const error = new ApiError(response.status, body?.error?.message ?? "请求失败", body?.error?.code);
    if (!response.headers?.get("X-Request-ID") || response.status >= 500) report("http", "api", error, response);
    throw error;
  }
  return response;
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await requestResponse(path, init);
  if (response.status === 204) return undefined as T;
  return diagnosticJson("api", response);
}

function write(method: string, body?: object, csrf?: string, key?: string): RequestInit {
  const headers = new Headers();
  if (body) headers.set("Content-Type", "application/json");
  if (csrf) headers.set("X-CSRF-Token", csrf);
  if (key) headers.set("Idempotency-Key", key);
  return { method, headers, body: body ? JSON.stringify(body) : undefined };
}

function withCursor(path: string, cursor?: string): string {
  return cursor ? `${path}?cursor=${encodeURIComponent(cursor)}` : path;
}

export function openLocalSession(signal?: AbortSignal) {
  const headers = new Headers();
  headers.set("X-Danmaku-Local", "1");
  return request<Session>("/session", {
    method: "POST", headers, signal,
  });
}

export const listProjects = (cursor?: string, signal?: AbortSignal) =>
  request<Page<Project>>(withCursor("/projects", cursor), { signal });
export type SendReplacement = { task_id: string; expected_version: number };
export type OverduePublicationDetails = { task: SendReplacement; project_id: string; account_id: string };
export type SendReconfirmation = { task: SendReplacement; project_id: string; workflow: Workflow };
export type PreloadPart = { part: VideoPart; publish_at: number; already_created: boolean };
export const listPreloadParts = () => request<PreloadPart[]>("/preload/parts", { cache: "no-store" });
export const createPreloadProject = (part: VideoPart, csrf: string) =>
  request<Project>("/preload/projects", write("POST", { bvid: part.bvid, page: part.page }, csrf));
export const getOverduePublication = (signal?: AbortSignal) =>
  request<string | null>("/preload/overdue", { signal, cache: "no-store" });
export const getOverduePublicationDetails = (signal?: AbortSignal) =>
  request<OverduePublicationDetails | null>("/preload/overdue-details", { signal, cache: "no-store" });
export const reconfirmSend = ({ task_id, expected_version }: SendReplacement, csrf: string) =>
  request<SendReconfirmation>(`/tasks/${task_id}/send-reconfirmation`, write("POST", { expected_version }, csrf));
export const decideOverduePublication = (taskId: string, send: boolean, csrf: string) =>
  request<void>("/preload/overdue", write("POST", { task_id: taskId, send }, csrf));
export type PublicationRefresh = { task: Task; publish_at: number; outcome: "unchanged" | "rescheduled" | "published" };
export const refreshPublication = (task: Task, csrf: string) =>
  request<PublicationRefresh>(`/tasks/${task.id}/publication-refresh`, write("POST", { expected_version: task.version }, csrf));
export const decidePublicationRefresh = (task: Task, send: boolean, csrf: string) =>
  request<Task>(`/tasks/${task.id}/publication-decision`, write("POST", { expected_version: task.version, send }, csrf));
export function createProject(
  project: ProjectInput, csrf: string, source?: DownloadMode, confirmDurationMismatch = false,
): Promise<Project> {
  const params = new URLSearchParams();
  if (source) params.set("source", source);
  if (confirmDurationMismatch) params.set("confirm_duration_mismatch", "true");
  const query = params.toString();
  return request<Project>(`/projects${query ? `?${query}` : ""}`, write("POST", project, csrf));
}
export const renameProject = (projectId: string, name: string, csrf: string) =>
  request<Project>(`/projects/${projectId}`, write("PATCH", { name }, csrf));

export const deleteProject = (projectId: string, csrf: string) =>
  request<void>(`/projects/${projectId}`, write("DELETE", undefined, csrf));

export const setProjectCompletion = (projectId: string, completed: boolean, csrf: string) =>
  request<Project>(`/projects/${projectId}/completion`, write("PATCH", { completed }, csrf));

export function listTasks(
  projectId: string, cursor?: string, kind?: TaskKind, signal?: AbortSignal, view?: TaskView,
): Promise<Page<Task>> {
  const params = new URLSearchParams();
  if (cursor) params.set("cursor", cursor);
  if (kind) params.set("kind", kind);
  if (view) params.set("view", view);
  const query = params.toString();
  return request<Page<Task>>(`/projects/${projectId}/tasks${query ? `?${query}` : ""}`, { signal });
}
export type DownloadSource = { source_bvid: string; source_page: number } | { source_cid: string };
export const createTask = (
  projectId: string, key: string, csrf: string, mode: DownloadMode = "mock",
  source?: DownloadSource,
) =>
  request<Task>(`/projects/${projectId}/tasks`, write("POST",
    mode === "mock" ? { kind: "download", ...source } : { kind: "download", mode, ...source }, csrf, key));

export type ModelProvider = "mock" | "openai_compatible" | "chatgpt_subscription" | "google_ai_studio";
export const DEEPSEEK_MODEL = "deepseek-flash";
export const DEEPSEEK_MODEL_LABEL = "DeepSeek V4.1 Flash";
export const DEEPSEEK_ENDPOINT = "https://api.deepseek.com";
export type ReasoningEffort = "low" | "high" | "max";
export type ChatGPTEffort = ReasoningEffort | "none" | "minimal" | "medium" | "xhigh";
export type GoogleThinking = "default" | "off" | "auto" | "minimal" | "low" | "medium" | "high" | "xhigh";
export type GoogleModel = {
  id: string; display_name: string; thinking_mode: "required" | "optional" | "none" | "default" | "gemma";
  efforts: GoogleThinking[]; default_effort: GoogleThinking;
};
export type ModelConfig = {
  provider: ModelProvider; base_url: string | null; model: string; version: number;
  thinking_enabled: boolean; reasoning_effort: ReasoningEffort; extra_requirements: string;
  chatgpt_account_id?: string | null; chatgpt_effort?: ChatGPTEffort | null;
  google_thinking?: GoogleThinking | null;
};
export type ModelSettings = ModelConfig & {
  configured: boolean; can_set_reasoning_effort: boolean; deepseek_key_endpoint?: string | null;
  google_key_configured?: boolean;
};
export type ModelInput = Pick<ModelConfig, "provider" | "base_url" | "model">
  & Partial<Pick<ModelConfig, "thinking_enabled" | "reasoning_effort" | "extra_requirements" |
    "chatgpt_account_id" | "chatgpt_effort" | "google_thinking">>
  & { api_key?: string; remove_api_key?: boolean };

export const getGoogleModels = (csrf: string, key: string, signal?: AbortSignal) =>
  request<{ models: GoogleModel[] }>("/settings/llm/google-ai-studio/models", {
    ...write("POST", key ? { api_key: key } : {}, csrf), signal, cache: "no-store",
  });

export type ChatGPTStatus = {
  accounts: { id: string; label: string; connected: boolean; sharing: boolean }[];
  active_account: string | null;
  login: "idle" | "pending" | "succeeded" | "failed";
  login_message: string;
  first_use: boolean;
};
export type ChatGPTModel = {
  slug: string; display_name: string; efforts: ChatGPTEffort[]; default_effort: ChatGPTEffort | null;
};
export type ChatGPTCatalog = {
  account_id: string | null; state: "idle" | "loading" | "ready" | "failed"; models: ChatGPTModel[]; message: string;
};
const chatGPTSettingsPath = "/settings/llm/chatgpt";
export const CHATGPT_USAGE_URL = "https://chatgpt.com/settings/usage";
export const getChatGPTStatus = (signal?: AbortSignal) =>
  request<ChatGPTStatus>(`${chatGPTSettingsPath}/status`, { signal, cache: "no-store" });
export const getChatGPTModels = (signal?: AbortSignal) =>
  request<ChatGPTCatalog>(`${chatGPTSettingsPath}/models`, { signal, cache: "no-store" });
export const refreshChatGPTModels = (csrf: string, signal?: AbortSignal) =>
  request<ChatGPTCatalog>(`${chatGPTSettingsPath}/models`, { ...write("POST", undefined, csrf), signal });
export const startChatGPTLogin = (csrf: string, account_id: string | null, consent: boolean, new_registration = false) =>
  request<ChatGPTStatus>(`${chatGPTSettingsPath}/login`, write("POST", { account_id, consent, new_registration }, csrf));
export const cancelChatGPTLogin = (csrf: string) =>
  request<ChatGPTStatus>(`${chatGPTSettingsPath}/login`, write("DELETE", undefined, csrf));
export const acknowledgeChatGPT = (csrf: string) =>
  request<ChatGPTStatus>(`${chatGPTSettingsPath}/welcome`, write("POST", undefined, csrf));
export const selectChatGPTAccount = (csrf: string, account_id: string) =>
  request<ChatGPTStatus>(`${chatGPTSettingsPath}/account`, write("PUT", { account_id }, csrf));
export const logoutChatGPT = (csrf: string, account_id: string) =>
  request<{ status: ChatGPTStatus; revocation_confirmed: boolean }>(
    `${chatGPTSettingsPath}/logout`, write("POST", { account_id }, csrf),
  );

export const BUILTIN_TRANSLATION_PRESET_ID = "builtin:migration_translation_filter";
export type PresetOperation = "filter";
export type SubtitlePolicy = "required" | "optional" | "none";
export type PresetEngine = "legacy_translation" | "generic";
export type PresetSpec = {
  format_version: 1;
  name: string;
  description: string;
  operations: PresetOperation[];
  subtitle_policy: SubtitlePolicy;
  instructions: string;
};
export type PresetSnapshot = {
  preset_id: string;
  version: number;
  name: string;
  description: string;
  builtin: boolean;
  engine: PresetEngine;
  operations: PresetOperation[];
  subtitle_policy: SubtitlePolicy;
  instructions: string;
};
export type PresetVersionView = { preset_id: string; version: number; spec: PresetSpec; created_at: string };
export type PresetView = {
  id: string; name: string; description: string; builtin: boolean; active: boolean;
  current_version: number; engine: PresetEngine; operations: PresetOperation[];
  subtitle_policy: SubtitlePolicy; instructions: string;
  created_at?: string | null; updated_at?: string | null;
};
export type PresetImportIssue = { field: string; message: string };
export type PresetImportPreview = {
  valid: boolean; token: string | null; preset: PresetSpec | null;
  errors: PresetImportIssue[]; warnings: string[];
};

export type SampleSelection =
  | { mode: "first"; count: number }
  | { mode: "random"; count: number; seed?: number | null }
  | { mode: "time_range"; start_ms: number; end_ms: number; max_count: number };
export type SampleRecord = {
  mode: "first" | "random" | "time_range";
  count: number | null; seed: number | null;
  start_ms: number | null; end_ms: number | null; max_count: number | null;
  total_items: number; sampled_count: number; item_ids: string[];
};
export type FilterDecision = "keep" | "exclude" | "review";

type AnalysisSubtitles = { subtitle_version_id?: string | null; foreign_subtitle_version_id?: string | null };
export type AnalysisInput = { snapshot_id: string } & (
  | (AnalysisSubtitles & {
    skip_analysis?: false; llm_config_version: number;
    preset_id?: string | null; preset_version?: number | null;
    run_requirements?: string | null; trial?: boolean; sample?: SampleSelection | null;
    batch_mode?: BatchMode; force_single_batch?: boolean;
  })
  | (AnalysisSubtitles & { skip_analysis: true })
);
export type AnalysisPreflightInput = AnalysisSubtitles & {
  snapshot_id: string;
  llm_config_version: number;
  preset_id?: string | null;
  preset_version?: number | null;
  run_requirements?: string | null;
  trial?: boolean;
  sample?: SampleSelection | null;
};
export type AnalysisPreflightResponse = {
  item_count: number;
  model: string;
  provider: ModelProvider;
  operation: "classify" | "process";
  input_tokens: number;
  input_source: TokenCountSource;
  estimated_json_output_tokens: number;
  estimated_thinking_tokens: number;
  estimated_output_tokens: number;
  estimated_total_tokens: number;
  context_limit: number;
  output_limit: number;
  limit_source: LimitSource;
  exceeds_output_limit: boolean;
  exceeds_context_limit: boolean;
  would_exceed: boolean;
  recommended_batch_count: number;
  recommended_batch_item_limit: number | null;
  warnings: string[];
};
export type AnalysisRun = {
  name: string;
  id: string; project_id: string; snapshot_id: string; subtitle_version_id: string | null;
  foreign_subtitle_version_id: string | null;
  config: ModelConfig | null; prompt_version: string | null;
  strategy: "full" | "segmented" | "bilingual" | "single_subtitle" | "skipped" | "generic_filter" | null;
  state: TaskState;
  preset?: PresetSnapshot | null;
  run_requirements?: string;
  output_protocol_version?: number | null;
  trial?: boolean;
  sample?: SampleRecord | null;
};
export type Classification = {
  id: string; category: "translation" | "other" | null; reason: string | null;
  cue_ids: string[]; diagnostic: string | null;
  result_kind?: "legacy_translation" | "generic_filter" | null;
  protocol_version?: number | null;
  decision?: FilterDecision | null;
};
export type TrialItem = {
  item_id: string; time_ms: number; text: string; color_rgb: number | null; font_size: number; mode: number;
  source_name?: string | null; classification: Classification | null; evidence_cues: ReviewCue[];
};
export type TrialCounts = {
  total: number; keep: number; exclude: number; review: number;
  translation: number; other: number; needs_review: number;
};
export type TrialRunResult = { run: AnalysisRun; counts: TrialCounts; items: TrialItem[] };

export const getModelSettings = (signal?: AbortSignal) =>
  request<ModelSettings>("/settings/llm", { signal });
export const saveModelSettings = (input: ModelInput, csrf: string) =>
  request<ModelSettings>("/settings/llm", write("PUT", input, csrf));
export type SendTiming = {
  item_min_seconds: number; item_max_seconds: number; rate_limit_seconds: number;
};
export const getSendTiming = (signal?: AbortSignal) =>
  request<SendTiming>("/settings/sending", { signal });
export const saveSendTiming = (input: SendTiming, csrf: string) =>
  request<SendTiming>("/settings/sending", write("PUT", input, csrf));
export const preflightAnalysis = (
  projectId: string, input: AnalysisPreflightInput, csrf: string, signal?: AbortSignal,
) => request<AnalysisPreflightResponse>(
  `/projects/${projectId}/analysis/preflight`,
  { ...write("POST", input, csrf), signal },
);
export const createAnalysis = (projectId: string, key: string, csrf: string, input: AnalysisInput) =>
  request<Task>(`/projects/${projectId}/tasks`, write("POST", { kind: "classify", ...input }, csrf, key));
export function listReviewableRuns(projectId: string, cursor?: string, signal?: AbortSignal, limit?: number) {
  const params = new URLSearchParams({ reviewable: "true" });
  if (cursor) params.set("cursor", cursor);
  if (limit !== undefined) params.set("limit", String(limit));
  return request<Page<AnalysisRun>>(`/projects/${projectId}/runs?${params}`, { signal });
}

export const analysisReviewable = (state: TaskState) => state === "succeeded";
export const getAnalysisRun = (projectId: string, runId: string, signal?: AbortSignal) =>
  request<AnalysisRun>(`/projects/${projectId}/runs/${runId}`, { signal });
export const getTrialRunItems = (projectId: string, runId: string, signal?: AbortSignal) =>
  request<TrialRunResult>(`/projects/${projectId}/runs/${runId}/trial-items`, { signal });

export const listPresets = (includeInactive = false, signal?: AbortSignal) =>
  request<PresetView[]>(`/presets${includeInactive ? "?include_inactive=true" : ""}`, { signal, cache: "no-store" });
export const getPreset = (presetId: string, signal?: AbortSignal) =>
  request<PresetView>(`/presets/${encodeURIComponent(presetId)}`, { signal, cache: "no-store" });
export const listPresetVersions = (presetId: string, signal?: AbortSignal) =>
  request<PresetVersionView[]>(`/presets/${encodeURIComponent(presetId)}/versions`, { signal, cache: "no-store" });
export const createPreset = (spec: Omit<PresetSpec, "format_version"> & { format_version?: 1 }, csrf: string) =>
  request<PresetView>("/presets", write("POST", { format_version: 1, ...spec }, csrf));
export const updatePreset = (
  presetId: string, spec: Omit<PresetSpec, "format_version"> & { format_version?: 1; expected_version: number }, csrf: string,
) => request<PresetView>(`/presets/${encodeURIComponent(presetId)}`, write("PUT", { format_version: 1, ...spec }, csrf));
export const duplicatePreset = (presetId: string, csrf: string, options?: { version?: number; name?: string }) =>
  request<PresetView>(`/presets/${encodeURIComponent(presetId)}/duplicate`, write("POST", options ?? {}, csrf));
export const deactivatePreset = (presetId: string, expectedVersion: number, csrf: string) =>
  request<PresetView>(`/presets/${encodeURIComponent(presetId)}/deactivate`, write("POST", { expected_version: expectedVersion }, csrf));
export const deletePreset = (presetId: string, csrf: string) =>
  request<void>(`/presets/${encodeURIComponent(presetId)}`, write("DELETE", undefined, csrf));
export const exportPreset = (presetId: string, signal?: AbortSignal) =>
  request<PresetSpec>(`/presets/${encodeURIComponent(presetId)}/export`, { signal, cache: "no-store" });
export const previewPresetImport = (content: string, csrf: string) =>
  request<PresetImportPreview>("/presets/import/preview", write("POST", { content }, csrf));
export const confirmPresetImport = (content: string, previewToken: string, csrf: string) =>
  request<PresetView>("/presets/import", confirmed("POST", { content }, csrf, previewToken));
export const getTask = (id: string, signal?: AbortSignal) =>
  request<Task>(`/tasks/${id}`, { signal });
export const stopAnalysis = (taskId: string, csrf: string) =>
  request<Task>(`/tasks/${taskId}/stop`, write("POST", undefined, csrf));
export const analysisStopped = (task?: Task) => task?.error?.code === "analysis_stopped";
export async function controlTask(task: Task, action: "pause" | "resume", csrf: string) {
  let current = task;
  for (let retries = 0; ; retries += 1) {
    try {
      return await request<Task>(`/tasks/${task.id}/${action}`,
        write("POST", { expected_version: current.version }, csrf));
    } catch (error) {
      // Starting and settling individual deliveries can advance two versions between SSE updates.
      if (task.kind !== "send" || action !== "pause" || retries >= 2 ||
        !(error instanceof ApiError) || error.code !== "version_conflict") throw error;
      current = await getTask(task.id);
      if (!["queued", "running", "backoff"].includes(current.state)) return current;
    }
  }
}

export const terminal = (task: Task) =>
  task.state === "succeeded" || task.state === "failed" || task.state === "cancelled" || task.state === "needs_review";
export const taskActive = (task: Task) => !terminal(task) && task.state !== "paused";


export type DownloadMode = "mock" | "bilibili";
export type VideoPart = {
  bvid: string; page: number; cid: string; duration_ms: number; title: string;
  video_title?: string | null;
};
export type LocalPart = {
  kind: "file" | "paste"; title: string; format: string; source_id: string; duration_ms: null;
  parser_version: number; fingerprint: string; unordered_hash: string;
};
export type ManualPart = { kind: "manual"; title: string; source_id: string; duration_ms: null };
export type SourcePart = { kind: "review"; title: string; run_id: string; snapshot_id: string; duration_ms: null } | LocalPart | ManualPart | VideoPart | { cid: string; duration_ms: null };
export type SourceSnapshot = {
  id: string; name: string; mode: DownloadMode | "local"; part: SourcePart; range_kind: "current_segments" | "synthetic" | "merged" | "imported" | "derived";
  member_names?: Record<string, string>; outside_count?: number;
  state: "draft" | "complete"; segment_count: number; completed_segments: number;
  covered_until_ms: number; item_count: number;
  last_pull?: { task_id: string; completed_at: string | null; previous_completed_at: string | null; unchanged: boolean } | null;
};
export type SnapshotItem = {
  source_name?: string | null;
  id: string; time_ms: number; text: string; font_size: number; color_rgb: number | null; mode: number;
};
export type SnapshotPreviewItem = SnapshotItem & {
  snapshot_id: string;
  snapshot_name: string;
};
export type SubtitleLanguage = "foreign" | "chinese";
export type ReviewReady = { run_id: string };
export type Workflow = {
  snapshot_id: string | null;
  foreign_subtitle_id: string | null;
  chinese_subtitle_id: string | null;
  analysis_id: string | null;
  review: (ReviewReady & { token: string | null }) | null;
};
export type SubtitleVersion = {
  subtitle_version_id: string; filename: string | null; format: "ass" | "srt" | "txt"; encoding: string;
  sha256: string; parser_version: string; cue_count: number;
  warnings: { line: number; code: "non_text" | "empty_text" }[];
};
export type ProjectInputs = {
  parts: { mode: DownloadMode; source: VideoPart | null; target: VideoPart } | null;
  snapshots: SourceSnapshot[]; subtitles: SubtitleVersion[];
  merge_snapshot_ids: string[];
  send_in_queue: boolean;
  workflow: Workflow | null;
};

export const getVideoParts = (bvid: string, source: DownloadMode) =>
  request<VideoPart[]>(`/videos/${encodeURIComponent(bvid)}/parts?source=${source}`);
export const getProjectInputs = (id: string, signal?: AbortSignal) =>
  request<ProjectInputs>(`/projects/${id}/inputs`, { signal });
export function listSnapshotItems(projectId: string, snapshotId: string, position?: string | number, signal?: AbortSignal) {
  const path = `/projects/${projectId}/snapshots/${snapshotId}/items`;
  const url = typeof position === "number" ? `${path}?page=${position}` : withCursor(path, position);
  return request<Page<SnapshotItem> & { total_count: number }>(url, { signal });
}
export function listSnapshotPreview(projectId: string, snapshotIds: string[], page: number, signal?: AbortSignal) {
  const params = new URLSearchParams();
  snapshotIds.forEach((snapshotId) => params.append("snapshot_ids", snapshotId));
  params.set("page", String(page));
  return request<{ items: SnapshotPreviewItem[]; total_count: number }>(
    `/projects/${projectId}/snapshots/preview?${params}`, { signal },
  );
}
export const mergeSnapshots = (projectId: string, snapshotIds: string[], csrf: string, confirmed = false, selected = false) =>
  request<SourceSnapshot>(`/projects/${projectId}/snapshots/merge`,
    write("POST", { snapshot_ids: snapshotIds, confirm_duration_mismatch: confirmed, ...(selected && { selection: "selected" }) }, csrf));
export type ImportOptions = {
  filename?: string;
};
export type ImportPreview = {
  token: string; fingerprint: string; total: number; valid: number; blank_count: number; outside_count: number;
  errors: { line: number | null; field: string; message: string }[];
  sample: { time_ms: number; text: string; color: number | "special"; font_size: number; mode: number }[];
  format: "csv" | "tsv" | "json" | null; encoding: "utf-8" | "utf-16" | "gb18030" | "shift_jis" | null;
  duplicate: string | null; possible: string[];
};
export type ImportResult = { task: Task | null; snapshot: SourceSnapshot | null };
export type ImportInput = { projectId: string; options: ImportOptions; body: Blob; csrf: string };
function importRequest<T>({ projectId, options, body, csrf }: ImportInput, headers?: Record<string, string>) {
  const query = new URLSearchParams();
  if (options.filename) query.set("filename", options.filename);
  const suffix = query.size ? `?${query}` : "";
  return request<T>(`/projects/${projectId}/imports${headers ? "" : "/preview"}${suffix}`, {
    method: "POST", headers: { "Content-Type": "application/octet-stream", "X-CSRF-Token": csrf, ...headers }, body,
  });
}
export const previewImport = (input: ImportInput) => importRequest<ImportPreview>(input);
export const confirmImport = (input: ImportInput, key: string, token: string, independent: boolean, accept: boolean) =>
  importRequest<ImportResult>(input, {
    "Idempotency-Key": key, "Preview-Token": token, Independent: String(independent), "Accept-Possible": String(accept),
  });
export type ManualDanmakuInput = { time_ms: number; text: string; color: string; font_size: number; mode: number };
export const createManualSnapshot = (projectId: string, items: ManualDanmakuInput[], csrf: string, key: string) =>
  request<SourceSnapshot>(`/projects/${projectId}/snapshots/manual`, write("POST", { items }, csrf, key));
export type SnapshotExportFormat = "csv" | "tsv" | "json";
export async function exportSnapshots(projectId: string, snapshotIds: string[], format: SnapshotExportFormat, csrf: string) {
  const response = await requestResponse(`/projects/${projectId}/snapshots/export`,
    write("POST", { snapshot_ids: snapshotIds, format }, csrf));
  return response.blob();
}
export const deleteTask = (id: string, csrf: string) => request<void>(`/tasks/${id}`, write("DELETE", undefined, csrf));
export const selectSnapshot = (projectId: string, snapshotId: string, csrf: string) =>
  request<Workflow>(`/projects/${projectId}/workflow/snapshot`, write("PUT", { snapshot_id: snapshotId }, csrf));
export const markReviewReady = (projectId: string, ready: ReviewReady, csrf: string) =>
  request<Workflow>(`/projects/${projectId}/workflow/review`, write("PUT", ready, csrf));
export const clearSubtitleLanguage = (projectId: string, language: SubtitleLanguage, csrf: string) =>
  request<Workflow>(`/projects/${projectId}/workflow/subtitles/${language}`, write("DELETE", undefined, csrf));
export const getProject = (id: string) => request<Project>(`/projects/${id}`);
export const deleteSubtitle = (projectId: string, versionId: string, csrf: string) =>
  request<void>(`/projects/${projectId}/subtitles/${versionId}`, write("DELETE", undefined, csrf));
/** Upload original bytes. TXT containing SRT is returned with SRT format and the original filename. */
export const uploadSubtitle = (
  id: string, file: File, format: "ass" | "srt" | "txt", csrf: string,
  language?: SubtitleLanguage,
) => request<SubtitleVersion>(
  `/projects/${id}/subtitles?${new URLSearchParams({ format, filename: file.name, ...(language ? { language } : {}) })}`,
  { method: "POST", headers: { "Content-Type": "application/octet-stream", "X-CSRF-Token": csrf },
    body: file },
);

export type ReviewFilters = {
  sources?: string[];
  colors?: number[];
  modes?: number[];
  match_none?: boolean;
  start_ms?: number;
  end_ms?: number;
  mode?: number;
  color_rgb?: number;
  font_size?: number;
  category?: "translation" | "needs_review" | "other";
  decision?: FilterDecision;
  selected?: boolean;
  q?: string;
};
export type ReviewCue = {
  id: string; start_ms: number; end_ms: number; plaintext: string; style: string; order: number; line: number;
};
export type ReviewRow = {
  source_name?: string | null;
  offset_ms: number;
  text_edited: boolean;
  item_id: string; time_ms: number; text: string; color_rgb: number | null; font_size: number; mode: number;
  checkbox_type: 0 | 4;
  classification: Classification | null; nearby_cues: ReviewCue[]; evidence_cues: ReviewCue[];
  selected: boolean; selection_source: "suggestion" | "manual";
};
export type ReviewPage = Page<ReviewRow> & { sources?: string[]; selected_count: number; has_needs_review: boolean };
export type ReviewResults = Omit<ReviewPage, "next_cursor">;
export type ReviewCommit = { changed_count: number; selected_count: number };

export function listReview(
  projectId: string, runId: string, filters: ReviewFilters, cursor?: string,
  limit = 100, signal?: AbortSignal,
) {
  const params = new URLSearchParams({ run_id: runId, limit: String(limit) });
  if (cursor) params.set("cursor", cursor);
  if (filters.category) params.set("category", filters.category);
  if (filters.decision) params.set("decision", filters.decision);
  if (filters.selected !== undefined) params.set("selected", String(filters.selected));
  if (filters.q) params.set("q", filters.q);
  if (filters.match_none) params.set("match_none", "true");
  filters.colors?.forEach(color => params.append("colors", String(color)));
  filters.modes?.forEach(mode => params.append("modes", String(mode)));
  filters.sources?.forEach((name) => params.append("sources", name));
  for (const key of ["start_ms", "end_ms", "mode", "font_size", "color_rgb"] as const) {
    if (filters[key] !== undefined) params.set(key, String(filters[key]));
  }
  return request<ReviewPage>(`/projects/${projectId}/review?${params}`, { signal });
}

export async function loadReviewResults(
  projectId: string, runId: string, filters: ReviewFilters, signal: AbortSignal,
): Promise<ReviewResults> {
  const limit = 500;
  const first = await listReview(projectId, runId, filters, undefined, limit, signal);
  const { selected_count, has_needs_review } = first;
  const items = first.items.slice();
  let cursor = first.next_cursor;
  while (cursor) {
    const page = await listReview(projectId, runId, filters, cursor, limit, signal);
    items.push(...page.items);
    cursor = page.next_cursor;
  }
  return { items, selected_count, has_needs_review, sources: first.sources };
}

export const updateReview = (
  projectId: string, runId: string, itemIds: string[], selected: boolean, csrf: string,
) => request<ReviewCommit>(`/projects/${projectId}/review`, write("PATCH", {
  run_id: runId, item_ids: itemIds, selected,
}, csrf));

export const updateReviewSelection = (
  projectId: string, runId: string, filters: ReviewFilters,
  selected: boolean, csrf: string,
) => request<ReviewCommit>(`/projects/${projectId}/review/selection`, write("PATCH", {
  run_id: runId, filters, selected,
}, csrf));

export const updateReviewOffset = (
  projectId: string, runId: string, itemId: string,
  offsetMs: number, applyToFollowing: boolean, csrf: string,
) => request<ReviewCommit>(`/projects/${projectId}/review/offset`, write("PATCH", {
  run_id: runId, item_id: itemId,
  offset_ms: offsetMs, apply_to_following: applyToFollowing,
}, csrf));

export const updateReviewText = (
  projectId: string, runId: string, itemId: string, text: string | null, csrf: string,
) => request<ReviewCommit>(`/projects/${projectId}/review/text`, write("PATCH", {
  run_id: runId, item_id: itemId, text,
}, csrf));

export const resetReview = (projectId: string, runId: string, csrf: string) =>
  request<ReviewCommit>(`/projects/${projectId}/review/reset`, write("POST", {
    run_id: runId,
  }, csrf));

export type SendConfirmation = {
  target_cid: string; account_id: string; secondary_account_id?: string | null; secondary_level?: number | null;
  primary_level?: number | null;
  primary_only?: boolean;
  skip_uploader_comments?: boolean;
  allow_saved_publication_time?: boolean;
};
export type BilibiliSettings = {
  configured: boolean; version: number; account_id: string | null;
};
export type SendingSettings = SendTiming & {
  dual_account_enabled: boolean; repost_notice_enabled: boolean; repost_notice_text: string;
};
export type SettingsView = { bilibili: BilibiliSettings; llm: ModelSettings; sending: SendingSettings };
export type SettingsUpdate = { llm?: ModelInput; sending?: Partial<SendingSettings> };

export const getSettings = (signal?: AbortSignal) =>
  request<SettingsView>("/settings", { signal });
export const saveSettings = (input: SettingsUpdate, csrf: string) =>
  request<SettingsView>("/settings", write("PUT", input, csrf));

export const getBilibiliSettings = (signal?: AbortSignal) =>
  request<BilibiliSettings>("/settings/bilibili", { signal });
export type BilibiliAccountRole = "primary" | "secondary";
export type BilibiliProfile = { account_id: string; name: string | null; avatar_url: string | null; level?: number | null };
export type BilibiliLoginStatus = {
  status: "unconfigured" | "valid" | "renewal_required" | "unavailable";
  profile: BilibiliProfile | null;
  auto_refresh: boolean;
};
export type BilibiliQr = { id: string; image: string };
export type BilibiliQrPoll = {
  status: "waiting" | "scanned" | "expired" | "authenticated";
  login: BilibiliLoginStatus | null;
};

const bilibiliLoginPath = (path: string, role: BilibiliAccountRole) =>
  `/bilibili/login/${path}${role === "secondary" ? "?role=secondary" : ""}`;

export function getBilibiliLogin(
  csrf: string, signal?: AbortSignal, role: BilibiliAccountRole = "primary", force = false,
) {
  const path = bilibiliLoginPath("status", role);
  const query = force ? (role === "secondary" ? "&force=true" : "?force=true") : "";
  return request<BilibiliLoginStatus>(path + query, { ...write("POST", undefined, csrf), signal });
}
export const startBilibiliLogin = (csrf: string, signal?: AbortSignal, role: BilibiliAccountRole = "primary") =>
  request<BilibiliQr>(bilibiliLoginPath("qr", role), { ...write("POST", undefined, csrf), signal });
export const pollBilibiliLogin = (id: string, csrf: string, signal?: AbortSignal, role: BilibiliAccountRole = "primary") =>
  request<BilibiliQrPoll>(bilibiliLoginPath(`qr/${encodeURIComponent(id)}/poll`, role),
    { ...write("POST", undefined, csrf), signal });
export const cancelBilibiliLogin = (id: string, csrf: string, role: BilibiliAccountRole = "primary") =>
  request<void>(bilibiliLoginPath(`qr/${encodeURIComponent(id)}`, role), write("DELETE", undefined, csrf));
type SecondaryLogoutImpact = "takeover" | "wait_for_primary";
export type BilibiliLogoutImpact = {
  account_confirmation: string | null;
  preload_confirmation: string | null;
  pause_required: boolean;
  secondary_impact: SecondaryLogoutImpact | null;
};
type BilibiliLogout = {
  account_confirmation?: string;
  preload_confirmation?: string;
  pause_active?: boolean;
  secondary_confirmation?: SecondaryLogoutImpact;
};
export const getBilibiliLogoutImpact = (role: BilibiliAccountRole) =>
  request<BilibiliLogoutImpact>(bilibiliLoginPath("logout-impact", role), { cache: "no-store" });
export const logoutBilibili = (csrf: string, role: BilibiliAccountRole = "primary", command?: BilibiliLogout) =>
  request<void>(bilibiliLoginPath("", role), write("DELETE", command, csrf));
export type SendItem = {
  item_id: string; text: string; time_ms: number; font_size: number; color_rgb: number | null; mode: number;
  checkbox_type: 0 | 4;
  account_role?: BilibiliAccountRole | null;
  effect_differences: ("unsupported_mode" | "unsupported_color" | "unsupported_font_size")[];
};
export type SendPreviewItem = SendItem & { source_name?: string | null; level_skip: boolean };
export type SendPreview = Page<SendPreviewItem> & {
  has_notice?: boolean;
  review_confirmation: string | null;
  selected_count: number; outside_count: number; unsupported_count: number;
  source: SourcePart; source_parts?: SourcePart[]; target: VideoPart; cues: ReviewCue[];
  mode: "live"; live_target: boolean; duplicate_count: number; unstable_count: number;
  duration_mismatch_message: string | null;
  secondary_account_id: string | null; secondary_level: number | null;
  primary_level: number | null;
  level_skip_count: number; primary_only_extra_skip_count: number;
  uploader_skip_count: number; uploader_owner_unknown: boolean; preload_uses_saved_time: boolean;
};
export type DeliveryStatus = "pending" | "in_flight" | "confirmed" | "failed" | "skipped" | "unknown" | "withdrawn";
export type DeliveryFilter = DeliveryStatus | "active";
export type DeliveryResolution = "confirmed" | "skip" | "retry";
export type BilibiliSendDiagnostic = {
  http_status: number; code: number | null; message: string | null;
};
export type DeliveryAttempt = {
  number: number; started_at: string; finished_at: string | null; account_role?: BilibiliAccountRole | null;
  outcome: "in_flight" | "confirmed" | "rejected" | "limited" | "blocked" | "unknown";
  error_code: string | null; bilibili_error: BilibiliSendDiagnostic | null; receipt: string | null;
  resolution: DeliveryResolution | null; resolved_by: string | null; resolved_at: string | null;
};
export type Delivery = {
  id: string; item: SendItem; status: DeliveryStatus; resending: boolean; can_resend: boolean; error_code: string | null;
  bilibili_error: BilibiliSendDiagnostic | null;
  receipt: string | null; delivered_at: string | null; attempts: DeliveryAttempt[];
};
export type DeliveryPage = Page<Delivery> & {
  batch: {
    id: string; run_id: string; mode: "live"; target: VideoPart; account_id: string;
    secondary_account_id?: string | null;
  };
  task_version: number;
  total_count: number;
  tracked_items?: Delivery[];
};

export function getSendPreview(projectId: string, runId: string, cursor?: string, signal?: AbortSignal) {
  const query = new URLSearchParams({ run_id: runId, limit: "500" });
  if (cursor) query.set("cursor", cursor);
  return request<SendPreview>(`/projects/${projectId}/send-preview?${query}`, { signal });
}

export const createSend = (
  projectId: string, runId: string, reviewConfirmation: string, key: string,
  csrf: string, confirmation: SendConfirmation, replaces?: SendReplacement,
) =>
  request<Task>(`/projects/${projectId}/tasks`, write("POST", {
    kind: "send", run_id: runId, review_confirmation: reviewConfirmation, confirmation, replaces,
  }, csrf, key));

export function listDeliveries(
  taskId: string, status: DeliveryFilter | "", page: number, limit: number, signal?: AbortSignal,
  track: readonly string[] = [], accountRole?: BilibiliAccountRole,
) {
  const query = new URLSearchParams({ page: String(page), limit: String(limit) });
  if (status) query.set("status", status);
  if (accountRole) query.set("account_role", accountRole);
  for (const id of track) query.append("track", id);
  return request<DeliveryPage>(`/tasks/${taskId}/deliveries?${query}`, { signal });
}

export const retryFailedDeliveries = (task: Task, csrf: string) =>
  request<Task>(`/tasks/${task.id}/deliveries/retry-failed`, write("POST", { expected_version: task.version }, csrf));

export const continueDeliveryQueue = (task: Task, csrf: string) =>
  request<Task>(`/tasks/${task.id}/deliveries/continue-queue`, write("POST", { expected_version: task.version }, csrf));

export const changeDelivery = (
  taskId: string, deliveryId: string, version: number, action: "withdraw" | "resend", csrf: string,
) => request<Task>(`/tasks/${taskId}/deliveries/${deliveryId}/${action}`, write("POST", { expected_version: version }, csrf));

export const getPendingSendDecision = (signal?: AbortSignal) =>
  request<Task | null>("/send-queue/pending-decision", { signal });

export const getActiveSendTaskId = (signal?: AbortSignal) =>
  request<string | null>("/send-queue/active", { signal });

export const getInterruptedSendCount = (signal?: AbortSignal) =>
  request<number>("/send-queue/interrupted", { signal });

export interface SendRate {
  task_id: string;
  items_per_hour: number;
}

export const getSendRate = (signal?: AbortSignal) =>
  request<SendRate | null>("/send-queue/rate", { signal });

export const getSendConnection = (signal?: AbortSignal) =>
  request<boolean | null>("/send-queue/connection", { signal, cache: "no-store" });

type ConfirmedSendHead = { task_id: string; expected_version: number };

export const getPausedSendHead = () =>
  request<(ConfirmedSendHead & { project_name: string }) | null>("/send-queue/paused-head");

export const resumeInterruptedSends = (csrf: string, confirmedHead?: ConfirmedSendHead) =>
  request<number>("/send-queue/resume-interrupted", write("POST", confirmedHead, csrf));

export const getDualUpgradeCount = () => request<number>("/send-queue/dual-upgrade");

export const upgradeSendQueue = (secondaryAccountId: string, csrf: string) =>
  request<number>("/send-queue/dual-upgrade", write("POST", { secondary_account_id: secondaryAccountId }, csrf));

export const prioritizeSendTask = (task: Task, csrf: string, confirmedPreloadTaskId?: string) =>
  request<Task>(`/tasks/${task.id}/send-priority`, write("POST", {
    expected_version: task.version, confirmed_preload_task_id: confirmedPreloadTaskId,
  }, csrf));

export const usePrimarySendAccount = (task: Task, csrf: string) =>
  request<Task>(`/tasks/${task.id}/send-primary-only`, write("POST", undefined, csrf));

export const useDualSendAccounts = (task: Task, csrf: string) =>
  request<Task>(`/tasks/${task.id}/send-dual`, write("POST", undefined, csrf));

export const cancelSendTask = (task: Pick<Task, "id" | "version">, csrf: string) =>
  request<Task>(`/tasks/${task.id}/send-cancel`, write("POST", { expected_version: task.version }, csrf));

export const awaitingSendDecision = (task: Task) => task.kind === "send" && task.state === "paused" &&
  task.error?.code === "send_failed_review";

export const resolveDelivery = (
  taskId: string, deliveryId: string, version: number, outcome: DeliveryResolution, csrf: string,
) => request<Omit<Delivery, "can_resend">>(`/tasks/${taskId}/deliveries/${deliveryId}/resolve`, write("POST", {
  expected_version: version, outcome,
}, csrf));


export type ReviewTarget = { run_id: string };
export type ExportOptions = ReviewTarget & {
  format: "json" | "csv" | "tsv" | "txt" | "report";
  original_text: boolean; original_time: boolean; selected_only: boolean; compatible_only: boolean;
};
type Example = { text: string; time_ms: number; source: string; reason: string };
export type ExportPreview = {
  token: string; count: number; excluded: number; size: number; sample: Example[];
  issues: Example[]; warnings: string[]; blocked: boolean;
};
export type TextOptions = ReviewTarget & {
  filters: ReviewFilters; action: "replace" | "spaces"; find: string; replacement: string; include_edited: boolean;
};
export type TextPreview = {
  token: string; matched: number; changed: number; skipped: Record<string, number>;
  conflicts: number; sample: (Example & { after: string })[];
};
export type Duplicate = Example & { previous_ms: number; previous_source: string };

function confirmed(method: string, body: object, csrf: string, token: string, key?: string) {
  const init = write(method, body, csrf, key);
  (init.headers as Headers).set("Preview-Token", token);
  return init;
}

export const previewExport = (id: string, body: ExportOptions, csrf: string) =>
  request<ExportPreview>("/projects/" + id + "/exports/preview", write("POST", body, csrf));

export async function exportFile(id: string, body: ExportOptions, csrf: string, token?: string) {
  const response = await requestResponse("/projects/" + id + "/exports", token ? confirmed("POST", body, csrf, token) : write("POST", body, csrf));
  return response.blob();
}

export const previewText = (id: string, body: TextOptions, csrf: string) =>
  request<TextPreview>("/projects/" + id + "/review/bulk-text/preview", write("POST", body, csrf));

export const commitText = (id: string, body: TextOptions, csrf: string, token: string, key: string) =>
  request<ReviewCommit>("/projects/" + id + "/review/bulk-text", confirmed("PATCH", body, csrf, token, key));

export const duplicates = (id: string, body: ReviewTarget & { filters: ReviewFilters; window_ms: number }, csrf: string) =>
  request<Duplicate[]>("/projects/" + id + "/review/duplicates", write("POST", body, csrf));

export const deriveSnapshot = (id: string, body: ReviewTarget, csrf: string, key: string) =>
  request<Task>("/projects/" + id + "/snapshots/from-review", write("POST", body, csrf, key));

type DedupOptions = ReviewTarget & { filters: ReviewFilters; window_ms: number };
export const previewDedup = (id: string, body: DedupOptions, csrf: string) =>
  request<{ pairs: Duplicate[]; token: string }>("/projects/" + id + "/review/deduplicate/preview", write("POST", body, csrf));
export const commitDedup = (id: string, body: DedupOptions, csrf: string, token: string, key: string) =>
  request<ReviewCommit>("/projects/" + id + "/review/deduplicate", confirmed("PATCH", body, csrf, token, key));
