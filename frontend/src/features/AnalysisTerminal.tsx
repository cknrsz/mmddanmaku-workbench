import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { Connection, ConsoleSummaries, watchTask } from "../api/taskEvents";
import { analysisStopped, Task, taskActive, TokenUsage } from "../api/workbench";

const empty: {
  reasoning: string;
  output: string;
  summaries?: ConsoleSummaries;
  usage?: TokenUsage | null;
} = { reasoning: "", output: "" };

function fmt(value: number) {
  return value.toLocaleString("zh-CN");
}

export function AnalysisTerminal({
  task, visible = true, preflightUsage, onTask, onTaskMissing, onUnauthorized,
}: {
  task?: Task;
  visible?: boolean;
  preflightUsage?: TokenUsage;
  onTask: (task: Task, reset?: true) => void;
  onTaskMissing: (taskId: string) => void;
  onUnauthorized: () => void;
}) {
  const [text, setText] = useState(empty);
  const [connection, setConnection] = useState<Connection>("connecting");
  const [follow, setFollow] = useState(true);
  const scroll = useRef<HTMLDivElement>(null);
  const running = !task || taskActive(task);
  const parts = text.summaries?.parts.filter((part) => part.title || part.body);
  const hasText = !!(text.reasoning || text.output || parts?.length);
  const active = connection === "live" && task?.state === "running" && !text.output && !analysisStopped(task)
    ? text.summaries?.active : null;
  const taskId = task?.id;
  const handlers = useRef({ onTask, onTaskMissing, onUnauthorized });

  useLayoutEffect(() => {
    handlers.current = { onTask, onTaskMissing, onUnauthorized };
  }, [onTask, onTaskMissing, onUnauthorized]);
  useEffect(() => {
    if (!task) return;
    function clearActiveSummary() {
      setText((previous) => previous.summaries?.active
        ? { ...previous, summaries: { ...previous.summaries, active: null } } : previous);
    }
    return watchTask(task, (next, reset) => {
      if (next.state !== "running") clearActiveSummary();
      handlers.current.onTask(next, reset);
    }, (next) => {
      setConnection(next);
      if (next === "polling" || next === "finished") clearActiveSummary();
    }, () => handlers.current.onUnauthorized(), {
      onMissing: (taskId) => handlers.current.onTaskMissing(taskId),
      onConsole: (update) => {
        setText((previous) => ({
          reasoning: (update.replace ? "" : previous.reasoning) + update.reasoning,
          output: (update.replace ? "" : previous.output) + update.output,
          summaries: update.summaries ?? (update.replace ? undefined : previous.summaries),
        }));
      },
      onUsage: (usage) => {
        setText((previous) => ({ ...previous, usage }));
      },
    });
  }, [taskId]);

  useLayoutEffect(() => {
    const viewport = scroll.current;
    if (visible && follow && viewport) viewport.scrollTop = viewport.scrollHeight;
  }, [text, follow, visible]);

  const usage = text.usage ?? task?.checkpoint.token_usage ?? preflightUsage;
  const batchCount = usage?.batch_count ?? task?.checkpoint.total_batches ?? 1;
  const batchIndex = usage?.batch_index ?? (
    batchCount > 1
      ? Math.min((task?.checkpoint.completed_batches ?? 0) + (task?.state === "succeeded" ? 0 : 1), batchCount)
      : null
  );
  const inputTokens = usage?.input_tokens;
  const outputTokens = usage?.output_tokens;
  const contextTokens = usage?.context_tokens ?? (
    inputTokens != null && outputTokens != null ? inputTokens + outputTokens : null
  );
  const inputPrefix = usage?.input_source === "local_estimate" ? "~" : "";
  const outPrefix = usage?.estimated ? "~" : "";

  const usageTitleParts: string[] = [];
  if (inputTokens != null) {
    usageTitleParts.push(
      `输入 ${fmt(inputTokens)}（${usage?.input_source === "provider_api" ? "模型计算" : "本地估算"}）`,
    );
  }
  if (outputTokens != null) {
    const reasonText = usage?.reasoning_tokens ? `，含思考 ${fmt(usage.reasoning_tokens)}` : "";
    usageTitleParts.push(`输出 ${outPrefix}${fmt(outputTokens)}${reasonText}`);
  }
  if (contextTokens != null) {
    usageTitleParts.push(`上下文 ${outPrefix}${fmt(contextTokens)}`);
  }
  if (batchCount > 1 && (usage?.cumulative_input_tokens || usage?.cumulative_output_tokens)) {
    usageTitleParts.push(
      `累计输入 ${fmt(usage?.cumulative_input_tokens ?? 0)} / 累计输出 ${fmt(usage?.cumulative_output_tokens ?? 0)}`,
    );
  }
  const hasUsage = batchCount > 1 || inputTokens != null || outputTokens != null || contextTokens != null;

  return <section aria-label="分析终端" className="analysis-terminal">
    {hasUsage && <header className="analysis-terminal-bar" aria-label="Token 用量">
      <div className="flex min-w-0 flex-wrap items-center gap-x-2.5 gap-y-0.5 text-xs text-ink-muted tabular-nums"
        title={usageTitleParts.join(" · ") || undefined}>
        {batchCount > 1 && batchIndex != null && <span>批次 {batchIndex}/{batchCount}</span>}
        {inputTokens != null && <span>输入 {inputPrefix}{fmt(inputTokens)}</span>}
        {outputTokens != null && <span>输出 {outPrefix}{fmt(outputTokens)}</span>}
        {contextTokens != null && <span>上下文 {outPrefix}{fmt(contextTokens)}</span>}
      </div>
    </header>}
    <div className="relative min-h-0 flex-1">
      <div ref={scroll} tabIndex={0} aria-label="模型返回文本" className="analysis-terminal-content"
        onScroll={(event) => {
          const view = event.currentTarget;
          setFollow(view.scrollHeight - view.clientHeight - view.scrollTop < 24);
        }}>
        {text.reasoning && <div>
          <h4 className="analysis-terminal-label">思考文本</h4>
          <div className="analysis-terminal-text text-ink-secondary">{text.reasoning}</div>
        </div>}
        {!!parts?.length && <div>
          <h4 className="analysis-terminal-label">推理摘要</h4>
          <div className="space-y-3">
            {parts.map((part) => <div key={JSON.stringify([part.item_id, part.summary_index])}>
              {part.title && <h5 className="analysis-terminal-text font-semibold text-ink">
                <span className={active?.[0] === part.item_id && active[1] === part.summary_index
                  ? "analysis-summary-shimmer" : undefined}>{part.title}</span>
              </h5>}
              {part.body && <div className="analysis-terminal-text text-ink-secondary">{part.body}</div>}
            </div>)}
          </div>
        </div>}
        {text.output && <div>
          <h4 className="analysis-terminal-label">输出文本</h4>
          <pre className="analysis-terminal-text rounded-md border border-line bg-canvas p-3 font-mono text-ink-body">
            {text.output}
          </pre>
        </div>}
        {!hasText && <p className="text-sm text-ink-muted">
          {running ? "等待模型返回文本…" : "没有可显示的模型文本。"}
        </p>}
      </div>
      {!follow && <button type="button"
        className="absolute bottom-3 right-4 rounded-md border border-accent-line bg-panel px-2.5 py-1.5 text-xs font-medium text-accent shadow-sm hover:bg-accent-tint"
        onClick={() => setFollow(true)}>回到底部 ↓</button>}
    </div>
  </section>;
}
