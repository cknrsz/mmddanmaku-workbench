// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, expect, it, vi } from "vitest";
import {
  getModelSettings, listPresets, preflightAnalysis,
  type AnalysisPreflightResponse, type ModelSettings, type PresetView, type ProjectInputs, type SourceSnapshot,
} from "../src/api/workbench";
import { QuestionProvider } from "../src/components/QuestionDialog";
import { AnalysisPanel } from "../src/features/AnalysisPanel";

vi.mock("../src/api/workbench", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../src/api/workbench")>();
  return {
    ...actual,
    getModelSettings: vi.fn(),
    listPresets: vi.fn(),
    preflightAnalysis: vi.fn(),
  };
});

const modelSettings: ModelSettings = {
  provider: "openai_compatible",
  base_url: null,
  model: "test-model",
  version: 4,
  thinking_enabled: false,
  reasoning_effort: "low",
  extra_requirements: "",
  configured: true,
  can_set_reasoning_effort: true,
};

const preset: PresetView = {
  id: "preset-1",
  name: "测试筛选预设",
  description: "这是一段较长的预设说明，用于确认在顶部信息条中保持单行显示。",
  builtin: true,
  active: true,
  current_version: 2,
  engine: "generic",
  operations: ["filter"],
  subtitle_policy: "none",
  instructions: "保留有意义的弹幕。",
};

const snapshot: SourceSnapshot = {
  id: "snap-1",
  name: "测试弹幕快照",
  mode: "local",
  part: {
    kind: "file", title: "snapshot.csv", format: "csv", source_id: "snap-1", duration_ms: null,
    parser_version: 1, fingerprint: "fingerprint-1", unordered_hash: "hash-1",
  },
  range_kind: "imported",
  state: "complete",
  segment_count: 0,
  completed_segments: 0,
  covered_until_ms: 60_000,
  item_count: 120,
};

const inputs: ProjectInputs = {
  parts: null,
  snapshots: [snapshot],
  subtitles: [],
  merge_snapshot_ids: [],
  send_in_queue: false,
  workflow: {
    snapshot_id: snapshot.id,
    foreign_subtitle_id: null,
    chinese_subtitle_id: null,
    analysis_id: null,
    review: null,
  },
};

const preflight: AnalysisPreflightResponse = {
  item_count: 120,
  model: "test-model",
  provider: "openai_compatible",
  operation: "classify",
  input_tokens: 500,
  input_source: "local_estimate",
  estimated_json_output_tokens: 3_000,
  estimated_thinking_tokens: 1_500,
  estimated_output_tokens: 4_500,
  estimated_total_tokens: 5_000,
  context_limit: 1_000_000,
  output_limit: 64_000,
  limit_source: "known_model",
  exceeds_output_limit: false,
  exceeds_context_limit: false,
  would_exceed: false,
  recommended_batch_count: 1,
  recommended_batch_item_limit: 120,
  warnings: [],
};

beforeAll(() => {
  Object.defineProperty(HTMLDialogElement.prototype, "showModal", {
    configurable: true,
    value(this: HTMLDialogElement) { this.setAttribute("open", ""); },
  });
  Object.defineProperty(HTMLDialogElement.prototype, "close", {
    configurable: true,
    value(this: HTMLDialogElement) { this.removeAttribute("open"); },
  });
});

beforeEach(() => {
  vi.mocked(getModelSettings).mockResolvedValue(modelSettings);
  vi.mocked(listPresets).mockResolvedValue([preset]);
  vi.mocked(preflightAnalysis).mockResolvedValue(preflight);
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function renderPanel() {
  const onSubmit = vi.fn().mockResolvedValue(undefined);
  render(<QuestionProvider>
    <AnalysisPanel
      projectId="project-1"
      csrf="csrf-token"
      inputs={inputs}
      snapshots={[snapshot]}
      modelSettingsRevision={0}
      pausedTasks={[]}
      history={[]}
      moreAttention={null}
      moreHistory={null}
      onSubmit={onSubmit}
      onResume={vi.fn().mockResolvedValue(undefined)}
      onStop={vi.fn().mockResolvedValue(undefined)}
      onTask={vi.fn()}
      onTaskMissing={vi.fn()}
      onInputsChanged={vi.fn().mockResolvedValue(undefined)}
      onWorkflow={vi.fn()}
      onUnauthorized={vi.fn()}
    />
  </QuestionProvider>);
  return { onSubmit };
}

it("keeps fixed configuration outside a flexible three-tab panel without subtitle encoding controls", async () => {
  renderPanel();
  const start = await screen.findByRole("button", { name: "开始分析" });
  await waitFor(() => expect((start as HTMLButtonElement).disabled).toBe(false));

  const section = screen.getByRole("region", { name: "弹幕智能分析" });
  expect(section.className).toContain("flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden");
  const configuration = section.firstElementChild as HTMLElement;
  const tabShell = section.lastElementChild as HTMLElement;
  expect(configuration.className).toContain("shrink-0");
  expect(tabShell.className).toContain("flex min-h-0 flex-1 flex-col overflow-hidden");
  expect(screen.queryByText(/字幕编码/)).toBeNull();
  expect(screen.queryByLabelText(/编码/)).toBeNull();

  const terminalTab = screen.getByRole("tab", { name: "分析终端" });
  const trialTab = screen.getByRole("tab", { name: "试运行" });
  const historyTab = screen.getByRole("tab", { name: "分析记录" });
  const terminalPanel = document.getElementById("analysis-panel-terminal")!;
  const trialPanel = document.getElementById("analysis-panel-trial")!;
  const historyPanel = document.getElementById("analysis-panel-history")!;
  expect(terminalTab.getAttribute("aria-selected")).toBe("true");
  expect(terminalPanel.hidden).toBe(false);
  expect(trialPanel.hidden).toBe(true);
  expect(historyPanel.hidden).toBe(true);

  fireEvent.click(trialTab);
  expect(trialTab.getAttribute("aria-selected")).toBe("true");
  expect(terminalTab.getAttribute("aria-selected")).toBe("false");
  expect(terminalPanel.hidden).toBe(true);
  expect(trialPanel.hidden).toBe(false);
  expect((trialPanel.firstElementChild as HTMLElement).className).toContain("overflow-y-auto overscroll-contain");
  expect(screen.getByRole("heading", { name: "小样本试运行" })).toBeTruthy();

  fireEvent.click(historyTab);
  expect(historyTab.getAttribute("aria-selected")).toBe("true");
  expect(trialPanel.hidden).toBe(true);
  expect(historyPanel.hidden).toBe(false);
  expect((historyPanel.firstElementChild as HTMLElement).className).toContain("overflow-y-auto overscroll-contain");
  expect(screen.getByText("还没有历史分析记录。")).toBeTruthy();
});

it("edits run requirements in a modal and submits the saved value unchanged", async () => {
  const { onSubmit } = renderPanel();
  const start = await screen.findByRole("button", { name: "开始分析" });
  await waitFor(() => expect((start as HTMLButtonElement).disabled).toBe(false));

  fireEvent.click(screen.getByRole("button", { name: "临时补充要求" }));
  let dialog = screen.getByRole("dialog", { name: "临时补充要求" });
  let editor = within(dialog).getByLabelText("临时补充要求内容") as HTMLTextAreaElement;
  fireEvent.change(editor, { target: { value: "不要排除剧透预警" } });
  fireEvent.click(within(dialog).getByRole("button", { name: "取消" }));
  expect(screen.queryByRole("dialog")).toBeNull();

  fireEvent.click(screen.getByRole("button", { name: "临时补充要求" }));
  dialog = screen.getByRole("dialog", { name: "临时补充要求" });
  editor = within(dialog).getByLabelText("临时补充要求内容") as HTMLTextAreaElement;
  expect(editor.value).toBe("");
  fireEvent.change(editor, { target: { value: "不要排除剧透预警" } });
  fireEvent.click(within(dialog).getByRole("button", { name: "保存" }));
  expect(screen.queryByRole("dialog")).toBeNull();

  const filled = screen.getByRole("button", { name: "临时补充要求（已填写）" });
  expect(filled.className).toContain("bg-accent-tint");
  fireEvent.click(filled);
  dialog = screen.getByRole("dialog", { name: "临时补充要求" });
  editor = within(dialog).getByLabelText("临时补充要求内容") as HTMLTextAreaElement;
  expect(editor.value).toBe("不要排除剧透预警");
  fireEvent.change(editor, { target: { value: "这次改动不保存" } });
  fireEvent.click(within(dialog).getByRole("button", { name: "取消" }));

  fireEvent.click(screen.getByRole("button", { name: /开始分析/ }));
  await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
  expect(preflightAnalysis).toHaveBeenCalledWith("project-1", expect.objectContaining({
    snapshot_id: "snap-1",
    preset_id: "preset-1",
    preset_version: 2,
    run_requirements: "不要排除剧透预警",
  }), "csrf-token");
  expect(onSubmit).toHaveBeenCalledWith(expect.objectContaining({
    snapshot_id: "snap-1",
    preset_id: "preset-1",
    preset_version: 2,
    run_requirements: "不要排除剧透预警",
    batch_mode: "single",
  }), undefined);
});
