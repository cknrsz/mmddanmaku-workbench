import { ApiError, getTask, Task, terminal, TokenUsage } from "./workbench";
import { report } from "./diagnostics";

export type Connection = "connecting" | "live" | "polling" | "finished";

export type ReasoningSummary = {
  item_id: string;
  summary_index: number;
  title: string | null;
  body: string;
  done: boolean;
};
export type ConsoleSummaries = {
  parts: ReasoningSummary[];
  active: [itemId: string, summaryIndex: number] | null;
};
export type AnalysisConsoleUpdate = {
  replace: boolean;
  reasoning: string;
  output: string;
  summaries?: ConsoleSummaries;
};

type WatchOptions = {
  onConsole?: (update: AnalysisConsoleUpdate) => void;
  onUsage?: (usage: TokenUsage) => void;
  onMissing?: (taskId: string) => void;
};

export function watchTask(
  initial: Task,
  onTask: (task: Task, reset?: true) => void,
  onConnection: (connection: Connection) => void,
  onUnauthorized: () => void,
  { onConsole, onUsage, onMissing }: WatchOptions = {},
): () => void {
  let ended = terminal(initial);
  if (ended && !onConsole) {
    onConnection("finished");
    return () => {};
  }

  const abort = new AbortController();
  const params = new URLSearchParams({ after: String(initial.version) });
  if (onConsole) params.set("analysis_console", "true");
  const source = new EventSource(`/api/v1/tasks/${initial.id}/events?${params}`);
  let version = initial.version;
  let generation = 0;
  let fallback: ReturnType<typeof setInterval> | undefined;
  let polling = false;

  function stopPolling() {
    clearInterval(fallback);
    fallback = undefined;
  }

  function close() {
    if (abort.signal.aborted) return;
    source.close();
    abort.abort();
    stopPolling();
  }

  function accept(task: Task, reset = false) {
    if (abort.signal.aborted || task.id !== initial.id || (!reset && task.version <= version)) return;
    version = task.version;
    ended = terminal(task);
    if (reset) {
      generation += 1;
      onTask(task, true);
    } else {
      onTask(task);
    }
    if (ended) {
      stopPolling();
      if (!onConsole) finish();
    }
  }

  function finish() {
    close();
    onConnection("finished");
  }

  async function poll() {
    if (polling) return;
    polling = true;
    const requestGeneration = generation;
    try {
      const task = await getTask(initial.id, abort.signal);
      if (requestGeneration === generation) accept(task);
    } catch (error) {
      if (!abort.signal.aborted && error instanceof ApiError) {
        if (error.status === 401) {
          close();
          onUnauthorized();
        } else if (error.status === 404 && requestGeneration === generation) {
          finish();
          onMissing?.(initial.id);
        }
      }
    } finally {
      polling = false;
    }
  }

  function receive(event: Event) {
    try {
      accept(JSON.parse((event as MessageEvent<string>).data) as Task, event.type === "reset");
    } catch (error) {
      if (!(error instanceof SyntaxError)) throw error;
      report("decode", "task_events", error);
      startPolling();
    }
  }

  function startPolling() {
    if (abort.signal.aborted) return;
    onConnection("polling");
    if (ended) {
      void poll();
    } else if (fallback === undefined) {
      fallback = setInterval(poll, 2000);
      void poll();
    }
  }

  source.addEventListener("task.updated", receive);
  source.addEventListener("reset", receive);
  if (onConsole) {
    source.addEventListener("analysis.console", (event) => {
      if (abort.signal.aborted) return;
      try {
        onConsole(JSON.parse((event as MessageEvent<string>).data));
      } catch (error) {
        if (!(error instanceof SyntaxError)) throw error;
        report("decode", "task_events", error);
        startPolling();
      }
    });
    if (onUsage) {
      source.addEventListener("analysis.usage", (event) => {
        if (abort.signal.aborted) return;
        try {
          onUsage(JSON.parse((event as MessageEvent<string>).data));
        } catch (error) {
          if (!(error instanceof SyntaxError)) throw error;
          report("decode", "task_events", error);
        }
      });
    }
    source.addEventListener("analysis.console.end", () => {
      if (!abort.signal.aborted) finish();
    });
  }
  source.onopen = () => {
    if (abort.signal.aborted) return;
    stopPolling();
    onConnection("live");
  };
  source.onerror = () => {
    if (!abort.signal.aborted && fallback === undefined) report("sse", "task_events");
    startPolling();
  };
  onConnection("connecting");
  return close;
}

