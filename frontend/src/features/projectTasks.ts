import type { Page, Task, TaskKind, TaskView } from "../api/workbench";

export type ProjectTasks = {
  tasks: Record<string, Task>;
  resets: Record<string, number>;
  missing: Set<string>;
  generation: number;
};

export const emptyProjectTasks: ProjectTasks = { tasks: {}, resets: {}, missing: new Set(), generation: 0 };

export type TaskPageStart = { cursor: string; before: number };
export type TaskPage = { kind: TaskKind; view: TaskView; page: Page<Task>; start?: TaskPageStart };

export type ProjectTaskChange =
  | { type: "update" | "reset" | "seed"; task: Task }
  | { type: "list"; pages: Page<Task>[]; startedFrom: ProjectTasks }
  | { type: "remove"; id: string; resetRevision?: number };

const taskLabels: Record<Task["state"], string> = {
  queued: "排队中", running: "进行中", backoff: "等待重试", pausing: "正在暂停", paused: "已暂停",
  cancelling: "正在取消", cancelled: "已取消", succeeded: "已完成", failed: "失败", needs_review: "需人工核对",
};

export const taskStateLabel = (task: Task) => taskLabels[task.state];

export function taskView(task: Task): TaskView {
  return task.state === "succeeded" || task.state === "failed" || task.state === "cancelled" ? "history" : "attention";
}

export function nextTaskPage(page: Page<Task>): TaskPageStart | null {
  const oldest = page.items.at(-1);
  return page.next_cursor && oldest ? { cursor: page.next_cursor, before: oldest.creation_order } : null;
}

export function taskIdsToVerify(startedFrom: ProjectTasks, current: ProjectTasks, pages: TaskPage[], selectedSend?: Task) {
  const seen = new Set(pages.flatMap(({ page }) => page.items.map((task) => task.id)));
  const verify = new Set<string>();
  if (selectedSend && !seen.has(selectedSend.id)) verify.add(selectedSend.id);
  for (const task of Object.values(startedFrom.tasks)) {
    if (seen.has(task.id) || current.tasks[task.id] !== task) continue;
    const covered = pages.some(({ kind, view, page, start }) => {
      if (task.kind !== kind || taskView(task) !== view || (start && task.creation_order >= start.before)) return false;
      const next = nextTaskPage(page);
      return !next || task.creation_order >= next.before;
    });
    if (covered) verify.add(task.id);
  }
  return verify;
}

export function acceptsTaskResult(current: ProjectTasks, revisions: ProjectTasks["resets"], task: Task): boolean {
  return !current.missing.has(task.id) && current.resets[task.id] === revisions[task.id];
}

export function updateProjectTasks(current: ProjectTasks, change: ProjectTaskChange): ProjectTasks {
  if (change.type === "remove") {
    const revision = current.resets[change.id] ?? 0;
    if (current.missing.has(change.id) || (change.resetRevision !== undefined && change.resetRevision !== revision)) return current;
    const tasks = { ...current.tasks };
    delete tasks[change.id];
    const resets = { ...current.resets, [change.id]: revision + 1 };
    return { ...current, tasks, resets, missing: new Set(current.missing).add(change.id), generation: current.generation + 1 };
  }

  if (change.type === "list") {
    if (change.startedFrom.generation !== current.generation) return current;
    const tasks = { ...current.tasks };
    const missing = new Set(current.missing);
    for (const page of change.pages) {
      for (const task of page.items) {
        missing.delete(task.id);
        const previous = tasks[task.id];
        if (!previous || task.version > previous.version) tasks[task.id] = task;
      }
    }
    return { ...current, tasks, missing };
  }

  const { task } = change;
  const previous = current.tasks[task.id];
  if (current.missing.has(task.id)) return current;
  if (change.type === "reset") {
    const resets = { ...current.resets, [task.id]: (current.resets[task.id] ?? 0) + 1 };
    return { ...current, tasks: { ...current.tasks, [task.id]: task }, resets, generation: current.generation + 1 };
  }
  if (previous && (change.type === "seed" || task.version <= previous.version)) return current;
  return { ...current, tasks: { ...current.tasks, [task.id]: task } };
}
