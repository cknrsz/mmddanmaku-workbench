import { expect, it } from "vitest";
import type { Task } from "../src/api/workbench";
import {
  acceptsTaskResult, emptyProjectTasks, nextTaskPage, type ProjectTasks, taskIdsToVerify, type TaskPage, updateProjectTasks,
} from "../src/features/projectTasks";

const previous: Task = {
  id: "synthetic-task", project_id: "synthetic-project", kind: "send", state: "running",
  creation_order: 1, version: 10, progress: { done: 5, total: 10, failed: 0, skipped: 0, unknown: 0, withdrawn: 0 },
  checkpoint: { started: true }, next_attempt_at: null, error: null,
};

function list(current: ProjectTasks, startedFrom: ProjectTasks, items: Task[]) {
  return updateProjectTasks(current, { type: "list", startedFrom, pages: [{ items, next_cursor: null }] });
}

it("replaces a cached task on reset, rejecting an older list request and resumed stale updates", () => {
  const other = { ...previous, id: "other-task" };
  const initial = list(emptyProjectTasks, emptyProjectTasks, [previous, other]);
  const reset = { ...previous, version: 2, state: "paused" } satisfies Task;
  const restored = updateProjectTasks(initial, { type: "reset", task: reset });

  expect(restored.tasks).toEqual({ [reset.id]: reset, [other.id]: other });
  expect(restored.resets[reset.id]).toBe(1);
  expect(list(restored, initial, [previous])).toBe(restored);
  expect(updateProjectTasks(restored, { type: "seed", task: previous })).toBe(restored);

  const update = { ...reset, version: 3, state: "running" } satisfies Task;
  const current = updateProjectTasks(restored, { type: "update", task: update });
  expect(current.tasks[update.id]).toEqual(update);
  expect(updateProjectTasks(current, { type: "update", task: reset })).toBe(current);
  expect(list(current, current, [reset]).tasks[update.id]).toEqual(update);
});

it("accepts a restored ID only when a list started after deletion returns it", () => {
  const initial = updateProjectTasks(emptyProjectTasks, { type: "seed", task: previous });
  const gone = updateProjectTasks(initial, { type: "remove", id: previous.id });
  expect(gone.tasks[previous.id]).toBeUndefined();
  expect(list(gone, initial, [previous])).toBe(gone);
  expect(updateProjectTasks(gone, { type: "seed", task: previous })).toBe(gone);
  expect(updateProjectTasks(gone, { type: "update", task: previous })).toBe(gone);

  const reset = { ...previous, version: 1 };
  const restored = list(gone, gone, [reset]);
  expect(restored.tasks[reset.id]).toEqual(reset);
  expect(restored.missing.has(reset.id)).toBe(false);
});

it("uses only a delivery detail 404 requested in the current reset revision", () => {
  const initial = list(emptyProjectTasks, emptyProjectTasks, [previous]);
  const reset = { ...previous, version: 2 };
  const current = updateProjectTasks(initial, { type: "reset", task: reset });

  expect(updateProjectTasks(current, { type: "remove", id: reset.id, resetRevision: 0 })).toBe(current);
  const removed = updateProjectTasks(current, { type: "remove", id: reset.id, resetRevision: 1 });
  expect(removed.tasks[reset.id]).toBeUndefined();
});

it("revalidates omissions inside loaded pages and the selected old send", () => {
  const latest = { ...previous, state: "succeeded", creation_order: 200 } satisfies Task;
  const boundary = { ...latest, id: "page-boundary", creation_order: 101 };
  const deleted = { ...latest, id: "deleted-old-send", creation_order: 100 };
  const selected = { ...latest, id: "selected-old-send", creation_order: 2 };
  const download = { ...latest, id: "download", kind: "download" } satisfies Task;
  const paused = { ...download, id: "paused-download", creation_order: 1, state: "paused" } satisfies Task;
  const initial = list(emptyProjectTasks, emptyProjectTasks, [latest, boundary, deleted, selected, download, paused]);
  const head = { items: [latest, boundary], next_cursor: "older-sends" };
  const older = { items: [], next_cursor: null };
  const pages: TaskPage[] = [
    { kind: "send", view: "history", page: head },
    { kind: "send", view: "history", start: nextTaskPage(head)!, page: older },
    { kind: "download", view: "attention", page: { items: [paused], next_cursor: null } },
  ];

  const cached = list(initial, initial, [latest, boundary, paused]);
  expect(cached.tasks[deleted.id]).toEqual(deleted);
  expect(taskIdsToVerify(initial, cached, pages)).toEqual(new Set([deleted.id, selected.id]));
  expect(taskIdsToVerify(initial, cached, [pages[0]], selected)).toEqual(new Set([selected.id]));
  expect(nextTaskPage(head)).toEqual({ cursor: "older-sends", before: 101 });
  expect(nextTaskPage(older)).toBeNull();
});

it("retains attention tasks while a filtered response and a state transition cross", () => {
  const paused = { ...previous, kind: "download", state: "paused" } satisfies Task;
  const initial = list(emptyProjectTasks, emptyProjectTasks, [paused]);
  const complete = { ...paused, state: "succeeded", version: 11 } satisfies Task;
  const arrived = { ...previous, id: "created-during-request" };
  const current = updateProjectTasks(list(initial, initial, [complete]), { type: "update", task: arrived });
  const emptyAttention: TaskPage = { kind: "download", view: "attention", page: { items: [], next_cursor: null } };

  expect(taskIdsToVerify(initial, initial, [emptyAttention])).toEqual(new Set([paused.id]));
  expect(taskIdsToVerify(initial, current, [emptyAttention])).toEqual(new Set());
  expect(list(current, initial, [paused]).tasks).toEqual({ [complete.id]: complete, [arrived.id]: arrived });
});

it("discards a deferred control or delivery refresh result across a task reset", async () => {
  let current = list(emptyProjectTasks, emptyProjectTasks, [previous]);
  const revisions = current.resets;
  let complete!: (task: Task) => void;
  const result = new Promise<Task>((resolve) => { complete = resolve; }).then((task) => {
    if (acceptsTaskResult(current, revisions, task)) current = updateProjectTasks(current, { type: "update", task });
  });
  const reset = { ...previous, version: 2 };
  current = updateProjectTasks(current, { type: "reset", task: reset });
  complete({ ...previous, version: 11 });
  await result;

  expect(current.tasks[reset.id]).toEqual(reset);
  const fresh = { ...reset, version: 3 };
  expect(acceptsTaskResult(current, current.resets, fresh)).toBe(true);
  const gone = updateProjectTasks(current, { type: "remove", id: reset.id });
  expect(acceptsTaskResult(list(gone, gone, [reset]), current.resets, fresh)).toBe(false);
});
