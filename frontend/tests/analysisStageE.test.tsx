import { renderToStaticMarkup } from "react-dom/server";
import { expect, it, vi } from "vitest";
import { preflightAnalysis, Task } from "../src/api/workbench";
import { AnalysisLimitDialog } from "../src/features/AnalysisLimitDialog";
import { AnalysisTerminal } from "../src/features/AnalysisTerminal";

const noop = () => {};

const baseTask: Task = {
  id: "run-1",
  project_id: "proj-1",
  creation_order: 1,
  kind: "classify",
  state: "succeeded",
  version: 2,
  progress: { done: 100, total: 100, failed: 0, skipped: 0, unknown: 0, withdrawn: 0 },
  checkpoint: {
    run_id: "run-1",
    completed_batches: 1,
    total_batches: 1,
    token_usage: {
      input_tokens: 1234,
      output_tokens: 567,
      reasoning_tokens: 120,
      context_tokens: 1801,
      estimated: false,
      input_source: "provider_api",
    },
  },
  next_attempt_at: null,
  error: null,
};

it("renders token usage in AnalysisTerminal without duplicating the task status", () => {
  const html = renderToStaticMarkup(
    <AnalysisTerminal task={baseTask} onTask={noop} onTaskMissing={noop} onUnauthorized={noop} />,
  );
  expect(html).toContain("输入 1,234");
  expect(html).toContain("输出 567");
  expect(html).toContain("上下文 1,801");
  expect(html).not.toContain("分析完成");
  expect(html).not.toContain('role="status"');
  expect(html).toContain('aria-label="模型返回文本"');
  expect(html).not.toContain("aria-expanded");
});

it("omits the usage row when AnalysisTerminal has no usage data", () => {
  const noUsageTask: Task = {
    ...baseTask,
    checkpoint: { run_id: "run-no-usage", completed_batches: 1, total_batches: 1, token_usage: null },
  };
  const html = renderToStaticMarkup(
    <AnalysisTerminal task={noUsageTask} onTask={noop} onTaskMissing={noop} onUnauthorized={noop} />,
  );
  expect(html).not.toContain("analysis-terminal-bar");
  expect(html).not.toContain("分析完成");
  expect(html).toContain('aria-label="模型返回文本"');
});

it("always renders AnalysisTerminal content in its flexible scroll region", () => {
  const html = renderToStaticMarkup(
    <AnalysisTerminal
      task={baseTask}
      onTask={noop}
      onTaskMissing={noop}
      onUnauthorized={noop}
    />,
  );
  expect(html).toContain("分析终端");
  expect(html).toContain("输入 1,234");
  expect(html).toContain('aria-label="模型返回文本"');
  expect(html).toContain("analysis-terminal-content");
  expect(html).not.toContain(">展开<");
  expect(html).not.toContain(">收起<");
});

it("shows preflight input tokens and batch progress while queued", () => {
  const queuedTask: Task = {
    ...baseTask,
    state: "queued",
    checkpoint: {
      run_id: "run-2",
      completed_batches: 1,
      total_batches: 4,
      token_usage: {
        input_tokens: 2400,
        input_source: "local_estimate",
        batch_index: 2,
        batch_count: 4,
      },
    },
  };
  const html = renderToStaticMarkup(
    <AnalysisTerminal task={queuedTask} onTask={noop} onTaskMissing={noop} onUnauthorized={noop} />,
  );
  expect(html).toContain("批次 2/4");
  expect(html).toContain("输入 ~2,400");
  expect(html).not.toContain('role="status"');
});

it("renders AnalysisLimitDialog with red force-start button and batch recommendation", () => {
  const html = renderToStaticMarkup(
    <AnalysisLimitDialog
      preflight={{
        item_count: 5000,
        model: "gemini-4-hydrogen",
        provider: "google_ai_studio",
        operation: "classify",
        input_tokens: 18500,
        input_source: "provider_api",
        estimated_json_output_tokens: 165000,
        estimated_thinking_tokens: 62000,
        estimated_output_tokens: 227000,
        estimated_total_tokens: 245500,
        context_limit: 1048576,
        output_limit: 65536,
        limit_source: "provider_catalog",
        exceeds_output_limit: true,
        exceeds_context_limit: false,
        would_exceed: true,
        recommended_batch_count: 6,
        recommended_batch_item_limit: 900,
        warnings: ["预计单次输出（含推理预留）约 227,000 tokens，接近或超过当前模型单次输出上限（65,536 tokens），可能发生输出截断。"],
      }}
      onBatch={noop}
      onForceSingle={noop}
      onCancel={noop}
    />,
  );
  expect(html).toContain("预计输出或上下文可能超出模型上限");
  expect(html).toContain("官方 Token 计算器");
  expect(html).toContain("分为 6 批送入");
  expect(html).toContain("分批送入（推荐）");
  expect(html).toContain("取消 / 换模型");
  expect(html).toContain('class="danger"');
  expect(html).toContain(">强制开始<");
});

it("submits preflight analysis request with CSRF token", async () => {
  const responseBody = {
    item_count: 100,
    model: "deepseek-flash",
    provider: "openai_compatible",
    operation: "classify",
    input_tokens: 500,
    input_source: "local_estimate",
    estimated_json_output_tokens: 3000,
    estimated_thinking_tokens: 1500,
    estimated_output_tokens: 4500,
    estimated_total_tokens: 5000,
    context_limit: 1000000,
    output_limit: 64000,
    limit_source: "known_model",
    exceeds_output_limit: false,
    exceeds_context_limit: false,
    would_exceed: false,
    recommended_batch_count: 1,
    recommended_batch_item_limit: 100,
    warnings: [],
  };
  const fetchMock = vi.fn().mockResolvedValue(Response.json(responseBody));
  vi.stubGlobal("fetch", fetchMock);
  try {
    const res = await preflightAnalysis("proj-1", {
      snapshot_id: "snap-1",
      subtitle_version_id: "zh-1",
      llm_config_version: 2,
    }, "csrf-token");
    expect(res).toEqual(responseBody);
    const [[url, init]] = fetchMock.mock.calls;
    expect(url).toBe("/api/v1/projects/proj-1/analysis/preflight");
    expect(init.method).toBe("POST");
    expect(init.headers.get("X-CSRF-Token")).toBe("csrf-token");
  } finally {
    vi.unstubAllGlobals();
  }
});
