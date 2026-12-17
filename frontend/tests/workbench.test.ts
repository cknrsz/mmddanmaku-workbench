import { commitText, confirmPresetImport, createPreset, deactivatePreset, deletePreset, deriveSnapshot, duplicatePreset, exportFile, exportPreset, getPreset, getTrialRunItems, listPresets, listPresetVersions, previewPresetImport, updatePreset } from "../src/api/workbench";
import { afterEach, expect, it, vi } from "vitest";
import { watchTask } from "../src/api/taskEvents";
import {
  confirmImport, previewImport, cancelBilibiliLogin, cancelSendTask, changeDelivery, clearSubtitleLanguage, continueDeliveryQueue, controlTask, createAnalysis, createManualSnapshot, createProject, exportSnapshots,
  createPreloadProject, createSend, createTask, decideOverduePublication, decidePublicationRefresh, refreshPublication,
  deleteProject, getActiveSendTaskId, getAnalysisRun, getBilibiliLogin, getModelSettings, getPendingSendDecision, getSendPreview, getSendTiming, getSettings,
  getInterruptedSendCount, getOverduePublication, getOverduePublicationDetails, getBilibiliLogoutImpact,
  getSendConnection, reconfirmSend, resumeInterruptedSends,
  listDeliveries, listPreloadParts, listProjects, listReview, listReviewableRuns, listSnapshotItems, listTasks, loadReviewResults,
  logoutBilibili, markReviewReady, mergeSnapshots, openLocalSession, pollBilibiliLogin, prioritizeSendTask, resolveDelivery,
  retryFailedDeliveries, saveSettings, selectSnapshot, startBilibiliLogin,
  analysisReviewable, analysisStopped, saveModelSettings, saveSendTiming, setProjectCompletion, stopAnalysis, Task, taskActive,
  deleteSubtitle, updateReview, updateReviewOffset, updateReviewSelection, updateReviewText, uploadSubtitle,
} from "../src/api/workbench";

it("allows review only for successful tasks, including skipped and reused analyses", () => {
  expect(analysisReviewable("succeeded")).toBe(true);
  const ineligible: Task["state"][] = [
    "queued", "running", "backoff", "pausing", "paused", "cancelling", "cancelled", "failed", "needs_review",
  ];
  expect(ineligible.filter(analysisReviewable)).toEqual([]);
});

const initial: Task = {
  id: "synthetic-task", project_id: "synthetic-project", kind: "download", state: "running",
  creation_order: 1, version: 2, progress: { done: 0, total: 50, failed: 0, skipped: 0, unknown: 0, withdrawn: 0 },
  checkpoint: { completed_batches: 0 }, next_attempt_at: null, error: null,
};

class FakeSource extends EventTarget {
  static current: FakeSource;
  onopen: (() => void) | undefined;
  onerror: (() => void) | undefined;
  close = vi.fn();

  constructor(readonly url: string) {
    super();
    FakeSource.current = this;
  }

  send(name: string, data: unknown) {
    this.dispatchEvent(new MessageEvent(name, { data: JSON.stringify(data) }));
  }
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

it("refreshes and decides publication with CSRF and the matching task versions", async () => {
  const latest: Task = { ...initial, kind: "send", version: 3 };
  const result = { task: latest, publish_at: 1_795_000_000, outcome: "published" };
  const paused = { ...latest, version: 4, state: "paused" };
  const fetch = vi.fn().mockResolvedValueOnce(Response.json(result)).mockResolvedValueOnce(Response.json(paused));
  vi.stubGlobal("fetch", fetch);
  await expect(refreshPublication(initial, "csrf")).resolves.toEqual(result);
  await expect(decidePublicationRefresh(latest, false, "csrf")).resolves.toEqual(paused);
  const [refresh, decide] = fetch.mock.calls;
  expect(refresh[0]).toBe("/api/v1/tasks/synthetic-task/publication-refresh");
  expect(JSON.parse(refresh[1].body)).toEqual({ expected_version: 2 });
  expect(decide[0]).toBe("/api/v1/tasks/synthetic-task/publication-decision");
  expect(JSON.parse(decide[1].body)).toEqual({ expected_version: 3, send: false });
  for (const [, init] of fetch.mock.calls) {
    expect(init.method).toBe("POST");
    expect(init.headers.get("X-CSRF-Token")).toBe("csrf");
  }
});

it("submits the edited review text with its item", async () => {
  const commit = { changed_count: 1, selected_count: 3 };
  const fetch = vi.fn().mockResolvedValue(Response.json(commit));
  vi.stubGlobal("fetch", fetch);
  await expect(updateReviewText("project", "run", "item", "合成改写", "csrf")).resolves.toEqual(commit);
  const [[url, init]] = fetch.mock.calls;
  expect(url).toBe("/api/v1/projects/project/review/text");
  expect(init.method).toBe("PATCH");
  expect(init.headers.get("X-CSRF-Token")).toBe("csrf");
  expect(JSON.parse(init.body)).toEqual({ run_id: "run", item_id: "item", text: "合成改写" });
});

it("reads the latest sending connection status without caching", async () => {
  const fetch = vi.fn().mockResolvedValue(Response.json(false));
  vi.stubGlobal("fetch", fetch);
  const { signal } = new AbortController();
  await expect(getSendConnection(signal)).resolves.toBe(false);
  expect(fetch).toHaveBeenCalledWith("/api/v1/send-queue/connection", expect.objectContaining({ signal, cache: "no-store" }));
});

it("reads preloading options and submits only the selected part or overdue decision", async () => {
  const fetch = vi.fn().mockImplementation(() => Promise.resolve(Response.json(null)));
  vi.stubGlobal("fetch", fetch);
  const part = { bvid: "BV0000000002", page: 2, cid: "123", duration_ms: 15000, title: "合成分 P" };
  const { signal } = new AbortController();
  await listPreloadParts();
  await createPreloadProject(part, "csrf");
  await getOverduePublication(signal);
  await decideOverduePublication("earliest-task", false, "csrf");
  await prioritizeSendTask(initial, "csrf", "active-preload");
  const [list, create, overdue, decide, prioritize] = fetch.mock.calls;
  expect(list).toEqual(["/api/v1/preload/parts", expect.objectContaining({ cache: "no-store" })]);
  expect(create[0]).toBe("/api/v1/preload/projects");
  expect(JSON.parse(create[1].body)).toEqual({ bvid: part.bvid, page: part.page });
  expect(overdue).toEqual(["/api/v1/preload/overdue", expect.objectContaining({ signal, cache: "no-store" })]);
  expect(decide[0]).toBe("/api/v1/preload/overdue");
  expect(JSON.parse(decide[1].body)).toEqual({ task_id: "earliest-task", send: false });
  expect(JSON.parse(prioritize[1].body)).toEqual({ expected_version: initial.version, confirmed_preload_task_id: "active-preload" });
  for (const [, init] of [create, decide, prioritize]) expect(init.headers.get("X-CSRF-Token")).toBe("csrf");
});

it.each([
  ["BV", { source_bvid: "BV0000000001", source_page: 2 }],
  ["CID", { source_cid: "9007199254740993" }],
] as const)("creates a target-only project and supplies the %s source on the download task", async (_type, source) => {
  const fetch = vi.fn().mockImplementation(() => Promise.resolve(Response.json({})));
  vi.stubGlobal("fetch", fetch);
  const target = { target_bvid: "BV0000000002", target_page: 1 };
  await createProject(target, "csrf", "bilibili");
  await createTask("project", "download-key", "csrf", "bilibili", source);
  const [creation, download] = fetch.mock.calls;
  expect(creation[0]).toBe("/api/v1/projects?source=bilibili");
  expect(JSON.parse(creation[1].body)).toEqual(target);
  expect(download[0]).toBe("/api/v1/projects/project/tasks");
  expect(JSON.parse(download[1].body)).toEqual({ kind: "download", mode: "bilibili", ...source });
  expect(download[1].headers.get("Idempotency-Key")).toBe("download-key");
});

it("sends the same import bytes without format or encoding settings, and opts in to selected merge", async () => {
  const fetch = vi.fn().mockImplementation(() => Promise.resolve(Response.json({})));
  vi.stubGlobal("fetch", fetch);
  const input = {
    projectId: "project", csrf: "token", body: new Blob(["00:00 hello"]), options: { filename: "dance.json" },
  };
  await previewImport(input);
  await confirmImport(input, "key", "hash", true, false);
  await mergeSnapshots("project", ["a", "b"], "token", false, true);
  const [preview, confirm, merge] = fetch.mock.calls;
  expect(preview[0]).toBe("/api/v1/projects/project/imports/preview?filename=dance.json");
  expect(confirm[0]).toBe("/api/v1/projects/project/imports?filename=dance.json");
  expect(confirm[1].body).toBe(preview[1].body);
  expect(new Headers(confirm[1].headers).get("Preview-Token")).toBe("hash");
  expect(new Headers(confirm[1].headers).get("Independent")).toBe("true");
  expect(new Headers(confirm[1].headers).get("Idempotency-Key")).toBe("key");
  expect(JSON.parse(merge[1].body).selection).toBe("selected");
});

it("creates manual snapshots and exports the selected snapshots", async () => {
  const fetch = vi.fn()
    .mockResolvedValueOnce(Response.json({ id: "manual" }))
    .mockResolvedValueOnce(new Response("csv-data"));
  vi.stubGlobal("fetch", fetch);
  const items = [{ time_ms: 1000, text: "正文", color: "#FFFFFF", font_size: 25, mode: 1 }];
  await createManualSnapshot("project", items, "token", "manual-key");
  const blob = await exportSnapshots("project", ["a", "b"], "csv", "token");
  expect(await blob.text()).toBe("csv-data");
  const [manual, exported] = fetch.mock.calls;
  expect(manual[0]).toBe("/api/v1/projects/project/snapshots/manual");
  expect(manual[1].headers.get("Idempotency-Key")).toBe("manual-key");
  expect(JSON.parse(manual[1].body)).toEqual({ items });
  expect(exported[0]).toBe("/api/v1/projects/project/snapshots/export");
  expect(exported[1].headers.get("X-CSRF-Token")).toBe("token");
  expect(JSON.parse(exported[1].body)).toEqual({ snapshot_ids: ["a", "b"], format: "csv" });
});

it("uses scoped snapshot reads and writes, including review confirmation and merge confirmation", async () => {
  const fetch = vi.fn().mockImplementation(() => Promise.resolve(Response.json({})));
  vi.stubGlobal("fetch", fetch);
  await listSnapshotItems("project", "first", "opaque=cursor");
  const { signal } = new AbortController();
  await listSnapshotItems("project", "first", 3, signal);
  await mergeSnapshots("project", ["first", "second"], "csrf", true);
  await selectSnapshot("project", "merged", "csrf");
  await markReviewReady("project", { run_id: "analysis" }, "csrf");
  await clearSubtitleLanguage("project", "chinese", "csrf");
  const [read, numbered, merge, select, review, clear] = fetch.mock.calls;
  expect(read[0]).toBe("/api/v1/projects/project/snapshots/first/items?cursor=opaque%3Dcursor");
  expect(numbered).toEqual(["/api/v1/projects/project/snapshots/first/items?page=3", expect.objectContaining({ signal })]);
  expect(merge[0]).toBe("/api/v1/projects/project/snapshots/merge");
  expect(select[0]).toBe("/api/v1/projects/project/workflow/snapshot");
  expect(review[0]).toBe("/api/v1/projects/project/workflow/review");
  expect(clear[0]).toBe("/api/v1/projects/project/workflow/subtitles/chinese");
  expect(clear[1].method).toBe("DELETE");
  expect(JSON.parse(merge[1].body)).toEqual({ snapshot_ids: ["first", "second"], confirm_duration_mismatch: true });
  expect(JSON.parse(select[1].body)).toEqual({ snapshot_id: "merged" });
  expect(JSON.parse(review[1].body)).toEqual({ run_id: "analysis" });
  expect([merge, select, review, clear].map(([, init]) => init.headers.get("X-CSRF-Token")))
    .toEqual(["csrf", "csrf", "csrf", "csrf"]);
});

it("opens a local session without a pairing code", async () => {
  const fetch = vi.fn().mockResolvedValue(Response.json({ csrf_token: "synthetic-csrf" }));
  vi.stubGlobal("fetch", fetch);
  vi.stubGlobal("navigator", {});
  await expect(openLocalSession()).resolves.toEqual({ csrf_token: "synthetic-csrf" });
  const [path, init] = fetch.mock.calls[0];
  expect(path).toBe("/api/v1/session");
  expect(init.method).toBe("POST");
  expect(init.headers.get("X-Danmaku-Local")).toBe("1");
  expect(init.body).toBeUndefined();
});

it("deletes a project with CSRF and accepts an empty response", async () => {
  const fetch = vi.fn().mockResolvedValue(new Response(null, { status: 204 }));
  vi.stubGlobal("fetch", fetch);
  await expect(deleteProject("synthetic-project", "synthetic-csrf")).resolves.toBeUndefined();
  const [path, init] = fetch.mock.calls[0];
  expect(path).toBe("/api/v1/projects/synthetic-project");
  expect(init.method).toBe("DELETE");
  expect(init.headers.get("X-CSRF-Token")).toBe("synthetic-csrf");
  expect(init.body).toBeUndefined();
});

it("sets project completion to the confirmed value with CSRF", async () => {
  const activity = { stage: "send", running: false };
  const fetch = vi.fn()
    .mockResolvedValueOnce(Response.json({ id: initial.project_id, completed: true, activity }))
    .mockResolvedValueOnce(Response.json({ id: initial.project_id, completed: false, activity }));
  vi.stubGlobal("fetch", fetch);
  for (const completed of [true, false]) {
    await expect(setProjectCompletion(initial.project_id, completed, "synthetic-csrf"))
      .resolves.toMatchObject({ completed, activity });
    const [path, init] = fetch.mock.lastCall!;
    expect(path).toBe(`/api/v1/projects/${initial.project_id}/completion`);
    expect(init.method).toBe("PATCH");
    expect(init.headers.get("X-CSRF-Token")).toBe("synthetic-csrf");
    expect(JSON.parse(init.body)).toEqual({ completed });
  }
});

it("reads distinct activity for each project from the project list", async () => {
  const items = [
    { id: "synthetic-download", creation_order: 2, completed: false, activity: { stage: "download", running: true } },
    { id: "synthetic-review", creation_order: 1, completed: false, activity: { stage: "review", running: false } },
  ];
  const fetch = vi.fn().mockResolvedValue(Response.json({ items, next_cursor: null }));
  vi.stubGlobal("fetch", fetch);
  await expect(listProjects()).resolves.toMatchObject({ items });
});

it("deletes a project subtitle with CSRF and reports analysis conflicts", async () => {
  const fetch = vi.fn()
    .mockResolvedValueOnce(new Response(null, { status: 204 }))
    .mockResolvedValueOnce(Response.json({ error: { code: "subtitle_in_use", message: "字幕已被引用" } }, { status: 409 }));
  vi.stubGlobal("fetch", fetch);
  await expect(deleteSubtitle("synthetic-project", "synthetic-subtitle", "synthetic-csrf")).resolves.toBeUndefined();
  const [path, init] = fetch.mock.calls[0];
  expect(path).toBe("/api/v1/projects/synthetic-project/subtitles/synthetic-subtitle");
  expect(init.method).toBe("DELETE");
  expect(init.headers.get("X-CSRF-Token")).toBe("synthetic-csrf");
  expect(init.body).toBeUndefined();
  await expect(deleteSubtitle("synthetic-project", "synthetic-subtitle", "synthetic-csrf"))
    .rejects.toMatchObject({ status: 409, code: "subtitle_in_use", message: "字幕已被引用" });
});

it("checks the saved Bilibili login without sending credentials", async () => {
  const status = { status: "renewal_required", profile: null, auto_refresh: false };
  const fetch = vi.fn().mockResolvedValue(Response.json(status));
  vi.stubGlobal("fetch", fetch);
  const signal = new AbortController().signal;
  await expect(getBilibiliLogin("synthetic-csrf", signal)).resolves.toEqual(status);
  const [path, init] = fetch.mock.calls[0];
  expect(path).toBe("/api/v1/bilibili/login/status");
  expect(init.method).toBe("POST");
  expect(init.headers.get("X-CSRF-Token")).toBe("synthetic-csrf");
  expect(init.body).toBeUndefined();
  expect(init.signal).toBe(signal);
});

it.each(["primary", "secondary"] as const)("scopes the Bilibili QR flow and logout for the %s account", async (role) => {
  const status = { status: "unconfigured", profile: null, auto_refresh: false };
  const fetch = vi.fn()
    .mockResolvedValueOnce(Response.json(status))
    .mockResolvedValueOnce(Response.json({ id: "synthetic-attempt", image: "data:image/png;base64,AAAA" }, { status: 201 }))
    .mockResolvedValueOnce(Response.json({ status: "scanned", login: null }))
    .mockImplementation(() => Promise.resolve(new Response(null, { status: 204 })));
  vi.stubGlobal("fetch", fetch);
  const csrf = "synthetic-csrf";
  const suffix = role === "secondary" ? "?role=secondary" : "";
  await expect(getBilibiliLogin(csrf, undefined, role)).resolves.toEqual(status);
  const qr = await startBilibiliLogin(csrf, undefined, role);
  await expect(pollBilibiliLogin(qr.id, csrf, undefined, role)).resolves.toEqual({ status: "scanned", login: null });
  await cancelBilibiliLogin(qr.id, csrf, role);
  await logoutBilibili(csrf, role);
  expect(fetch.mock.calls.map(([path, init]) => [path, init.method])).toEqual([
    [`/api/v1/bilibili/login/status${suffix}`, "POST"],
    [`/api/v1/bilibili/login/qr${suffix}`, "POST"],
    [`/api/v1/bilibili/login/qr/synthetic-attempt/poll${suffix}`, "POST"],
    [`/api/v1/bilibili/login/qr/synthetic-attempt${suffix}`, "DELETE"],
    [`/api/v1/bilibili/login/${suffix}`, "DELETE"],
  ]);
  for (const [, init] of fetch.mock.calls) {
    expect(init.headers.get("X-CSRF-Token")).toBe(csrf);
    expect(init.body).toBeUndefined();
  }
});

it("can bypass the cached secondary login status", async () => {
  const status = { status: "renewal_required", profile: null, auto_refresh: false };
  const fetch = vi.fn().mockResolvedValue(Response.json(status));
  vi.stubGlobal("fetch", fetch);
  await expect(getBilibiliLogin("synthetic-csrf", undefined, "secondary", true)).resolves.toEqual(status);
  expect(fetch.mock.calls[0][0]).toBe("/api/v1/bilibili/login/status?role=secondary&force=true");
});

it("sends live account and target confirmation and saves model and timing settings", async () => {
  const fetch = vi.fn().mockImplementation(() => Promise.resolve(Response.json({ configured: true })));
  vi.stubGlobal("fetch", fetch);
  await getSettings();
  await saveSettings({
    llm: { provider: "openai_compatible", base_url: "https://api.deepseek.com", model: "deepseek-flash", remove_api_key: true },
    sending: { item_min_seconds: 5, item_max_seconds: 7, rate_limit_seconds: 180 },
  }, "synthetic-csrf");
  await getSendPreview(initial.project_id, "synthetic-run");
  await createSend(initial.project_id, "synthetic-run", "review-token", "synthetic-key", "synthetic-csrf",
    { target_cid: "72002", account_id: "17001" });
  const [[read, get], [settings, put], [preview], [, send]] = fetch.mock.calls;
  expect(read).toBe("/api/v1/settings");
  expect(get.body).toBeUndefined();
  expect(settings).toBe(read);
  expect(put.method).toBe("PUT");
  expect(put.headers.get("X-CSRF-Token")).toBe("synthetic-csrf");
  expect(JSON.parse(put.body)).toMatchObject({
    llm: { remove_api_key: true }, sending: { rate_limit_seconds: 180 },
  });
  expect(preview).toContain("limit=500");
  expect(send.headers.get("Idempotency-Key")).toBe("synthetic-key");
  expect(JSON.parse(send.body)).toEqual({
    kind: "send", run_id: "synthetic-run", review_confirmation: "review-token",
    confirmation: { target_cid: "72002", account_id: "17001" },
  });
});

it("forwards the idempotency key, CSRF token and expected version", async () => {
  const fetch = vi.fn().mockImplementation(() => Promise.resolve(Response.json(initial)));
  vi.stubGlobal("fetch", fetch);
  await createTask(initial.project_id, "synthetic-key", "synthetic-csrf");
  await controlTask(initial, "pause", "synthetic-csrf");

  const [submit, pause] = fetch.mock.calls;
  expect(submit[0]).toBe("/api/v1/projects/synthetic-project/tasks");
  expect(submit[1].headers.get("Idempotency-Key")).toBe("synthetic-key");
  expect(submit[1].headers.get("X-CSRF-Token")).toBe("synthetic-csrf");
  expect(JSON.parse(submit[1].body)).toEqual({ kind: "download" });
  expect(pause[0]).toBe("/api/v1/tasks/synthetic-task/pause");
  expect(pause[1].headers.get("X-CSRF-Token")).toBe("synthetic-csrf");
  expect(JSON.parse(pause[1].body)).toEqual({ expected_version: 2 });
});

it("forwards the confirmed logout and versioned preload replacement", async () => {
  const task = { task_id: "overdue-batch", expected_version: 5 };
  const review = { run_id: "original-run", token: "review-token" };
  const fetch = vi.fn()
    .mockResolvedValueOnce(Response.json({ preload_confirmation: "logout-token" }))
    .mockResolvedValueOnce(new Response(null, { status: 204 }))
    .mockResolvedValueOnce(Response.json({ task, project_id: "project", account_id: "17001" }))
    .mockResolvedValueOnce(Response.json({ task, project_id: "project", workflow: { review } }))
    .mockResolvedValueOnce(Response.json(initial));
  vi.stubGlobal("fetch", fetch);
  const csrf = "synthetic-csrf";
  await logoutBilibili(csrf, "primary", {
    preload_confirmation: (await getBilibiliLogoutImpact("primary")).preload_confirmation!,
  });
  const overdue = (await getOverduePublicationDetails())!;
  const renewed = await reconfirmSend(overdue.task, csrf);
  const confirmation = {
    target_cid: "101", account_id: "17002", allow_saved_publication_time: true, skip_uploader_comments: true,
  };
  await createSend(renewed.project_id, review.run_id, review.token, "replacement-key",
    csrf, confirmation, renewed.task);
  const [[tokenPath, tokenOptions], [logoutPath, logout], [overduePath], [confirmPath, confirm], [sendPath, send]] =
    fetch.mock.calls;
  expect([tokenPath, logoutPath, overduePath, confirmPath, sendPath]).toEqual([
    "/api/v1/bilibili/login/logout-impact", "/api/v1/bilibili/login/", "/api/v1/preload/overdue-details",
    "/api/v1/tasks/overdue-batch/send-reconfirmation", "/api/v1/projects/project/tasks",
  ]);
  expect(tokenOptions.cache).toBe("no-store");
  expect(JSON.parse(logout.body)).toEqual({ preload_confirmation: "logout-token" });
  expect(JSON.parse(confirm.body)).toEqual({ expected_version: 5 });
  expect(JSON.parse(send.body)).toMatchObject({ review_confirmation: review.token, confirmation, replaces: task });
});

it("requests the frozen Bilibili batch and uses scoped delivery filters and versioned resolution", async () => {
  const fetch = vi.fn().mockImplementation(() => Promise.resolve(Response.json(initial)));
  vi.stubGlobal("fetch", fetch);
  await getSendPreview("synthetic-project", "synthetic-run", "page=2");
  const confirmation = { target_cid: "72002", account_id: "17001" };
  await createSend("synthetic-project", "synthetic-run", "review-token", "send-key", "synthetic-csrf", confirmation);
  await listDeliveries("synthetic-task", "unknown", 2, 10);
  await resolveDelivery("synthetic-task", "synthetic-delivery", 13, "retry", "synthetic-csrf");

  const [preview, create, ledger, resolve] = fetch.mock.calls;
  expect(preview[0]).toBe("/api/v1/projects/synthetic-project/send-preview?run_id=synthetic-run&limit=500&cursor=page%3D2");
  expect(create[0]).toBe("/api/v1/projects/synthetic-project/tasks");
  expect(create[1].headers.get("Idempotency-Key")).toBe("send-key");
  expect(create[1].headers.get("X-CSRF-Token")).toBe("synthetic-csrf");
  expect(JSON.parse(create[1].body)).toEqual({
    kind: "send", run_id: "synthetic-run", review_confirmation: "review-token", confirmation,
  });
  expect(ledger[0]).toBe("/api/v1/tasks/synthetic-task/deliveries?page=2&limit=10&status=unknown");
  expect(resolve[0]).toBe("/api/v1/tasks/synthetic-task/deliveries/synthetic-delivery/resolve");
  expect(resolve[1].headers.get("X-CSRF-Token")).toBe("synthetic-csrf");
  expect(JSON.parse(resolve[1].body)).toEqual({ expected_version: 13, outcome: "retry" });
});

it("posts a versioned retry for failed deliveries in the original batch", async () => {
  const fetch = vi.fn().mockResolvedValue(Response.json(initial));
  vi.stubGlobal("fetch", fetch);
  await retryFailedDeliveries({ ...initial, kind: "send", state: "failed" }, "synthetic-csrf");
  const [url, options] = fetch.mock.calls[0];
  expect(url).toBe("/api/v1/tasks/synthetic-task/deliveries/retry-failed");
  expect(options.method).toBe("POST");
  expect(options.headers.get("X-CSRF-Token")).toBe("synthetic-csrf");
  expect(JSON.parse(options.body)).toEqual({ expected_version: initial.version });
});

it("withdraws and requeues a delivery with the current version and tracks it in the withdrawn filter", async () => {
  const fetch = vi.fn().mockImplementation(() => Promise.resolve(Response.json(initial)));
  vi.stubGlobal("fetch", fetch);
  const id = "000000000001";
  await changeDelivery(initial.id, id, 2, "withdraw", "synthetic-csrf");
  await changeDelivery(initial.id, id, 3, "resend", "synthetic-csrf");
  await listDeliveries(initial.id, "withdrawn", 1, 10, undefined, [id], "secondary");

  const [withdraw, resend, list] = fetch.mock.calls;
  expect(list[0]).toBe(`/api/v1/tasks/${initial.id}/deliveries?page=1&limit=10&status=withdrawn&account_role=secondary&track=${id}`);
  for (const [call, action, version] of [[withdraw, "withdraw", 2], [resend, "resend", 3]] as const) {
    expect(call[0]).toBe(`/api/v1/tasks/${initial.id}/deliveries/${id}/${action}`);
    expect(call[1].method).toBe("POST");
    expect(call[1].headers.get("X-CSRF-Token")).toBe("synthetic-csrf");
    expect(JSON.parse(call[1].body)).toEqual({ expected_version: version });
  }
});

it("reads the active send task and requests priority with the queued task version", async () => {
  const queued = { ...initial, kind: "send", state: "queued" } satisfies Task;
  const fetch = vi.fn()
    .mockResolvedValueOnce(Response.json("synthetic-active-task"))
    .mockResolvedValueOnce(Response.json({ ...queued, version: queued.version + 1 }));
  vi.stubGlobal("fetch", fetch);
  expect(await getActiveSendTaskId()).toBe("synthetic-active-task");
  expect((await prioritizeSendTask(queued, "synthetic-csrf")).version).toBe(queued.version + 1);
  expect(fetch.mock.calls[0][0]).toBe("/api/v1/send-queue/active");
  const [url, init] = fetch.mock.calls[1];
  expect(url).toBe("/api/v1/tasks/synthetic-task/send-priority");
  expect(init.method).toBe("POST");
  expect(init.headers.get("X-CSRF-Token")).toBe("synthetic-csrf");
  expect(JSON.parse(init.body)).toEqual({ expected_version: queued.version });
});

it("requests send cancellation with the current version and treats it as terminal", async () => {
  const task = { ...initial, kind: "send", state: "queued" } satisfies Task;
  const cancelled = { ...task, state: "cancelled", version: task.version + 1 } satisfies Task;
  const fetch = vi.fn().mockResolvedValue(Response.json(cancelled));
  vi.stubGlobal("fetch", fetch);

  expect(await cancelSendTask(task, "synthetic-csrf")).toEqual(cancelled);
  const [url, init] = fetch.mock.calls[0];
  expect(url).toBe("/api/v1/tasks/synthetic-task/send-cancel");
  expect(init.method).toBe("POST");
  expect(init.headers.get("X-CSRF-Token")).toBe("synthetic-csrf");
  expect(JSON.parse(init.body)).toEqual({ expected_version: task.version });
  expect(taskActive(cancelled)).toBe(false);
});

it("reads the queue decision and posts the selected batch version to continue", async () => {
  const paused = { ...initial, kind: "send", state: "paused" } satisfies Task;
  const fetch = vi.fn()
    .mockResolvedValueOnce(Response.json(paused))
    .mockResolvedValueOnce(Response.json({ ...paused, state: "failed" }));
  vi.stubGlobal("fetch", fetch);
  expect(await getPendingSendDecision()).toEqual(paused);
  await continueDeliveryQueue(paused, "synthetic-csrf");

  const [read, [url, options]] = fetch.mock.calls;
  expect(read[0]).toBe("/api/v1/send-queue/pending-decision");
  expect(url).toBe("/api/v1/tasks/synthetic-task/deliveries/continue-queue");
  expect(options.method).toBe("POST");
  expect(options.headers.get("X-CSRF-Token")).toBe("synthetic-csrf");
  expect(JSON.parse(options.body)).toEqual({ expected_version: paused.version });
});

it("reads the interrupted send count and resumes the queue with CSRF", async () => {
  const fetch = vi.fn().mockResolvedValueOnce(Response.json(2)).mockResolvedValueOnce(Response.json(2));
  vi.stubGlobal("fetch", fetch);
  const { signal } = new AbortController();

  expect(await getInterruptedSendCount(signal)).toBe(2);
  expect(await resumeInterruptedSends("synthetic-csrf")).toBe(2);
  const [[read, readOptions], [write, writeOptions]] = fetch.mock.calls;
  expect(read).toBe("/api/v1/send-queue/interrupted");
  expect(readOptions.signal).toBe(signal);
  expect(write).toBe("/api/v1/send-queue/resume-interrupted");
  expect(writeOptions.method).toBe("POST");
  expect(writeOptions.headers.get("X-CSRF-Token")).toBe("synthetic-csrf");
  expect(writeOptions.body).toBeUndefined();
});

it("reapplies an explicit mock pause against a refreshed running version", async () => {
  const sending = { ...initial, kind: "send", checkpoint: { batch_id: initial.id } } satisfies Task;
  const paused = { ...sending, version: 9, state: "pausing" };
  const fetch = vi.fn()
    .mockResolvedValueOnce(Response.json({ error: { code: "version_conflict" } }, { status: 409 }))
    .mockResolvedValueOnce(Response.json({ ...sending, version: 8 }))
    .mockResolvedValueOnce(Response.json(paused));
  vi.stubGlobal("fetch", fetch);
  expect(await controlTask(sending, "pause", "synthetic-csrf")).toEqual(paused);
  expect(fetch.mock.calls[1][0]).toBe(`/api/v1/tasks/${sending.id}`);
  expect(JSON.parse(fetch.mock.calls[2][1].body)).toEqual({ expected_version: 8 });
});

it("replays from the provided version, ignores stale events and closes at the terminal event", () => {
  vi.stubGlobal("EventSource", FakeSource);
  const onTask = vi.fn();
  const onConnection = vi.fn();
  watchTask(initial, onTask, onConnection, vi.fn());
  const source = FakeSource.current;
  expect(source.url).toBe("/api/v1/tasks/synthetic-task/events?after=2");
  source.onopen?.();

  source.send("task.updated", initial);
  const paused = { ...initial, state: "paused", version: 3 } satisfies Task;
  source.send("task.updated", paused);
  source.send("task.updated", initial);
  const final = { ...initial, state: "succeeded", version: 14 } satisfies Task;
  source.send("reset", final);
  expect(onTask.mock.calls).toEqual([[paused], [final, true]]);
  expect(onConnection.mock.calls).toEqual([["connecting"], ["live"], ["finished"]]);
  expect(source.close).toHaveBeenCalledOnce();
});

it("receives analysis text and reconnect snapshots through the task event stream", () => {
  vi.stubGlobal("EventSource", FakeSource);
  const onUpdate = vi.fn();
  const onConnection = vi.fn();
  const onTask = vi.fn();
  const close = watchTask(initial, onTask, onConnection, vi.fn(), { onConsole: onUpdate });
  const source = FakeSource.current;
  expect(source.url).toBe("/api/v1/tasks/synthetic-task/events?after=2&analysis_console=true");
  const first = { replace: true, reasoning: "合成", output: "" };
  const delta = { replace: false, reasoning: "思考", output: '{"items":[]}' };
  const parts = [{ item_id: "synthetic-item", summary_index: 0, title: "合成标题", body: "合成正文", done: true }];
  const summary = { replace: false, reasoning: "", output: "", summaries: {
    parts, active: ["synthetic-item", 0],
  } };
  source.onopen?.();
  source.send("analysis.console", first);
  source.send("analysis.console", summary);
  source.send("analysis.console", delta);
  const final = { ...initial, state: "succeeded", version: 3 } satisfies Task;
  source.send("task.updated", final);
  expect(onTask).toHaveBeenCalledWith(final);
  expect(source.close).not.toHaveBeenCalled();
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json(final)));
  source.onerror?.();
  source.onopen?.();
  const replay = { replace: true, reasoning: "合成思考", output: delta.output, summaries: { parts, active: null } };
  source.send("analysis.console", replay);
  source.send("analysis.console.end", {});
  expect(onUpdate.mock.calls).toEqual([[first], [summary], [delta], [replay]]);
  expect(onConnection.mock.calls).toEqual([["connecting"], ["live"], ["polling"], ["live"], ["finished"]]);
  expect(source.close).toHaveBeenCalledOnce();
  close();
  source.send("analysis.console", delta);
  expect(onUpdate).toHaveBeenCalledTimes(4);
});

it("restores the full console of the selected finished task and ignores the previous task", () => {
  vi.stubGlobal("EventSource", FakeSource);
  const onUpdate = vi.fn();
  const finished = { ...initial, kind: "classify", state: "failed" } satisfies Task;
  const close = watchTask(finished, vi.fn(), vi.fn(), vi.fn(), { onConsole: onUpdate });
  const previous = FakeSource.current;
  close();
  const selected = { ...finished, id: "other-analysis" };
  watchTask(selected, vi.fn(), vi.fn(), vi.fn(), { onConsole: onUpdate });
  expect(FakeSource.current.url).toBe("/api/v1/tasks/other-analysis/events?after=2&analysis_console=true");
  previous.send("analysis.console", { replace: true, reasoning: "previous", output: "" });
  const history = { replace: true, reasoning: "", output: "字".repeat(2 * 1024 * 1024 + 1) };
  FakeSource.current.send("analysis.console", history);
  FakeSource.current.send("analysis.console.end", {});
  expect(onUpdate.mock.calls).toEqual([[history]]);
});

it("requests stop for the current analysis and recognizes its stopped state", async () => {
  const stopped = { ...initial, kind: "classify", state: "failed", version: 3,
    error: { code: "analysis_stopped", message: "分析已停止", retryable: false } } satisfies Task;
  const fetch = vi.fn().mockResolvedValue(Response.json(stopped, { status: 202 }));
  vi.stubGlobal("fetch", fetch);
  const result = await stopAnalysis(stopped.id, "synthetic-csrf");
  const [url, options] = fetch.mock.calls[0];
  expect(url).toBe("/api/v1/tasks/synthetic-task/stop");
  expect(options.method).toBe("POST");
  expect(options.headers.get("X-CSRF-Token")).toBe("synthetic-csrf");
  expect(options.body).toBeUndefined();
  expect(result).toEqual(stopped);
  expect(analysisStopped(result)).toBe(true);
  expect(taskActive(result)).toBe(false);
});

it("polls on a disconnected stream and stops polling after EventSource reconnects", async () => {
  vi.useFakeTimers();
  vi.stubGlobal("EventSource", FakeSource);
  const update = { ...initial, version: 3 };
  const fetch = vi.fn().mockImplementation(() => Promise.resolve(Response.json(update)));
  vi.stubGlobal("fetch", fetch);
  const onTask = vi.fn();
  const onConnection = vi.fn();
  const close = watchTask(initial, onTask, onConnection, vi.fn());
  const source = FakeSource.current;
  source.onerror?.();
  await vi.advanceTimersByTimeAsync(0);
  expect(fetch).toHaveBeenCalledOnce();
  expect(onTask).toHaveBeenCalledWith(update);
  expect(onConnection).toHaveBeenLastCalledWith("polling");
  source.onopen?.();
  await vi.advanceTimersByTimeAsync(4000);
  expect(fetch).toHaveBeenCalledOnce();
  expect(onConnection).toHaveBeenLastCalledWith("live");
  expect(source.close).not.toHaveBeenCalled();
  close();
  expect(source.close).toHaveBeenCalledOnce();
});

it.each([200, 404])("discards a delayed %s poll from before a backward reset", async (status) => {
  vi.useFakeTimers();
  vi.stubGlobal("EventSource", FakeSource);
  const previous = { ...initial, version: 10 };
  const reset = { ...initial, version: 1, state: "queued" } satisfies Task;
  const update = { ...initial, version: 2 };
  let respond!: (response: Response) => void;
  const fetch = vi.fn().mockImplementationOnce(() => new Promise<Response>((resolve) => { respond = resolve; }))
    .mockResolvedValueOnce(Response.json({ ...update, version: 3 }));
  vi.stubGlobal("fetch", fetch);
  const onTask = vi.fn();
  const onMissing = vi.fn();
  const close = watchTask(previous, onTask, vi.fn(), vi.fn(), { onMissing });
  const source = FakeSource.current;

  source.onerror?.();
  source.onopen?.();
  source.send("reset", { ...reset, id: "other-task" });
  source.send("reset", reset);
  source.send("task.updated", update);
  source.send("task.updated", reset);
  respond(Response.json(previous, { status }));
  await vi.advanceTimersByTimeAsync(0);
  expect(onMissing).not.toHaveBeenCalled();
  expect(source.close).not.toHaveBeenCalled();
  expect(onTask.mock.calls).toEqual([[reset, true], [update]]);

  source.onerror?.();
  await vi.advanceTimersByTimeAsync(0);
  expect(onTask).toHaveBeenLastCalledWith({ ...update, version: 3 });
  close();
});

it.each([initial, { ...initial, kind: "classify", state: "succeeded" } satisfies Task])(
  "closes a missing $kind subscription and stops polling", async (task) => {
    vi.useFakeTimers();
    vi.stubGlobal("EventSource", FakeSource);
    const fetch = vi.fn().mockResolvedValue(Response.json({}, { status: 404 }));
    vi.stubGlobal("fetch", fetch);
    const onConnection = vi.fn();
    const onUnauthorized = vi.fn();
    const onMissing = vi.fn();
    const onTask = vi.fn();
    watchTask(task, onTask, onConnection, onUnauthorized, {
      onConsole: task.kind === "classify" ? vi.fn() : undefined, onMissing,
    });
    const source = FakeSource.current;
    source.onerror?.();
    await vi.advanceTimersByTimeAsync(4000);
    source.onerror?.();
    source.onopen?.();
    source.send("reset", { ...task, version: 1 });
    await vi.advanceTimersByTimeAsync(4000);

    expect(fetch).toHaveBeenCalledOnce();
    expect(source.close).toHaveBeenCalledOnce();
    expect(onConnection.mock.calls).toEqual([["connecting"], ["polling"], ["finished"]]);
    expect(onMissing.mock.calls).toEqual([[task.id]]);
    expect(onTask).not.toHaveBeenCalled();
    expect(onUnauthorized).not.toHaveBeenCalled();
  },
);

it("stops polling and requests reconnection on an expired session", async () => {
  vi.useFakeTimers();
  vi.stubGlobal("EventSource", FakeSource);
  const fetch = vi.fn().mockResolvedValue(Response.json({}, { status: 401 }));
  vi.stubGlobal("fetch", fetch);
  const onUnauthorized = vi.fn();
  watchTask(initial, vi.fn(), vi.fn(), onUnauthorized);
  FakeSource.current.onerror?.();
  await vi.advanceTimersByTimeAsync(4000);
  expect(fetch).toHaveBeenCalledOnce();
  expect(FakeSource.current.close).toHaveBeenCalledOnce();
  expect(onUnauthorized).toHaveBeenCalledOnce();
});


it.each(["srt", "txt"] as const)("phase 2 client submits live mode and uploads original %s bytes", async (format) => {
  const response = () => Promise.resolve(new Response("{}", { status: 201 }));
  const mockedFetch = vi.fn<typeof fetch>().mockImplementation(response);
  vi.stubGlobal("fetch", mockedFetch);

  await createTask(initial.project_id, "synthetic-key", "synthetic-csrf", "bilibili");
  expect(JSON.parse(String(mockedFetch.mock.calls[0][1]?.body))).toEqual({
    kind: "download", mode: "bilibili",
  });
  const file = new File(["1\n00:00:01,000 --> 00:00:02,000\n合成"], `synthetic.${format}`);
  await uploadSubtitle(initial.project_id, file, format, "synthetic-csrf", "foreign");
  const [url, options] = mockedFetch.mock.calls[1];
  expect(url).toBe(
    `/api/v1/projects/synthetic-project/subtitles?format=${format}&filename=synthetic.${format}&language=foreign`,
  );
  expect(new Headers(options?.headers).get("X-CSRF-Token")).toBe("synthetic-csrf");
  expect(new Headers(options?.headers).get("Content-Type")).toBe("application/octet-stream");
  expect(options?.body).toBe(file);
});

it("sends model credentials only on settings writes and pins analysis inputs", async () => {
  const mockedFetch = vi.fn<typeof fetch>().mockImplementation(async () => Response.json({}));
  vi.stubGlobal("fetch", mockedFetch);
  await getModelSettings();
  await saveModelSettings({
    provider: "openai_compatible", base_url: "https://model.example.invalid/v1",
    model: "synthetic-model", api_key: "synthetic-credential",
    thinking_enabled: false, reasoning_effort: "low", extra_requirements: "合成要求",
  }, "synthetic-csrf");
  await createAnalysis("p1", "analysis-key", "synthetic-csrf", {
    snapshot_id: "s1", subtitle_version_id: "u1", foreign_subtitle_version_id: "u2", llm_config_version: 4,
  });
  await getAnalysisRun("p1", "r1");
  await listTasks("p1", "next=page", "classify");
  const [read, save, submit, run, tasks] = mockedFetch.mock.calls;
  expect(read[0]).toBe("/api/v1/settings/llm");
  expect(read[1]?.body).toBeUndefined();
  expect(save[0]).toBe("/api/v1/settings/llm");
  expect(save[1]?.method).toBe("PUT");
  expect(new Headers(save[1]?.headers).get("X-CSRF-Token")).toBe("synthetic-csrf");
  expect(JSON.parse(String(save[1]?.body))).toMatchObject({
    api_key: "synthetic-credential", thinking_enabled: false, reasoning_effort: "low", extra_requirements: "合成要求",
  });
  expect(submit[0]).toBe("/api/v1/projects/p1/tasks");
  expect(new Headers(submit[1]?.headers).get("Idempotency-Key")).toBe("analysis-key");
  expect(new Headers(submit[1]?.headers).get("X-CSRF-Token")).toBe("synthetic-csrf");
  expect(JSON.parse(String(submit[1]?.body))).toEqual({
    kind: "classify", snapshot_id: "s1", subtitle_version_id: "u1",
    foreign_subtitle_version_id: "u2", llm_config_version: 4,
  });
  expect(run[0]).toBe("/api/v1/projects/p1/runs/r1");
  expect(tasks[0]).toBe("/api/v1/projects/p1/tasks?cursor=next%3Dpage&kind=classify");
});

it("requests independent attention, history and reviewable run pages", async () => {
  const mockedFetch = vi.fn<typeof fetch>().mockImplementation(async () => Response.json({ items: [], next_cursor: null }));
  vi.stubGlobal("fetch", mockedFetch);
  await listTasks("p1", undefined, "download", undefined, "attention");
  await listTasks("p1", "older=sends", "send", undefined, "history");
  await listReviewableRuns("p1", "older=runs", undefined, 1);

  expect(mockedFetch.mock.calls.map(([path]) => path)).toEqual([
    "/api/v1/projects/p1/tasks?kind=download&view=attention",
    "/api/v1/projects/p1/tasks?cursor=older%3Dsends&kind=send&view=history",
    "/api/v1/projects/p1/runs?reviewable=true&cursor=older%3Druns&limit=1",
  ]);
});

it("updates send timing and explicitly removes a saved model key", async () => {
  const mockedFetch = vi.fn<typeof fetch>().mockImplementation(async () => Response.json({}));
  vi.stubGlobal("fetch", mockedFetch);
  const timing = { item_min_seconds: 3, item_max_seconds: 5, rate_limit_seconds: 45 };
  await getSendTiming();
  await saveSendTiming(timing, "synthetic-csrf");
  await saveModelSettings({
    provider: "openai_compatible", base_url: "https://api.deepseek.com", model: "deepseek-flash", remove_api_key: true,
  }, "synthetic-csrf");
  const [read, save, remove] = mockedFetch.mock.calls;
  expect(read[0]).toBe("/api/v1/settings/sending");
  expect(read[1]?.body).toBeUndefined();
  expect(save[0]).toBe(read[0]);
  expect(save[1]?.method).toBe("PUT");
  expect(new Headers(save[1]?.headers).get("X-CSRF-Token")).toBe("synthetic-csrf");
  expect(JSON.parse(String(save[1]?.body))).toEqual(timing);
  expect(remove[0]).toBe("/api/v1/settings/llm");
  const deletion = JSON.parse(String(remove[1]?.body));
  expect(deletion.remove_api_key).toBe(true);
  expect(deletion).not.toHaveProperty("api_key");
});

it.each([
  { subtitle_version_id: "zh1", foreign_subtitle_version_id: null },
  { subtitle_version_id: null, foreign_subtitle_version_id: "ja1" },
])("submits analysis with one subtitle language (%j)", async (subtitles) => {
  const mockedFetch = vi.fn<typeof fetch>().mockImplementation(async () => Response.json({}));
  vi.stubGlobal("fetch", mockedFetch);
  const input = { snapshot_id: "s1", llm_config_version: 0, ...subtitles };
  await createAnalysis("p1", "analysis-key", "synthetic-csrf", input);
  expect(JSON.parse(String(mockedFetch.mock.calls[0][1]?.body))).toEqual({ kind: "classify", ...input });
});

it("skips analysis without a model or subtitles", async () => {
  const mockedFetch = vi.fn<typeof fetch>().mockImplementation(async () => Response.json({}));
  vi.stubGlobal("fetch", mockedFetch);
  await createAnalysis("p1", "skip-key", "synthetic-csrf", { snapshot_id: "s1", skip_analysis: true });
  const [path, init] = mockedFetch.mock.calls[0];
  expect(path).toBe("/api/v1/projects/p1/tasks");
  expect(new Headers(init?.headers).get("Idempotency-Key")).toBe("skip-key");
  expect(JSON.parse(String(init?.body))).toEqual({ kind: "classify", snapshot_id: "s1", skip_analysis: true });
});

it("submits analysis using the saved model configuration version", async () => {
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async () => Response.json({}));
  vi.stubGlobal("fetch", fetch);
  const input = { snapshot_id: "s1", subtitle_version_id: "zh1", llm_config_version: 1 };
  await createAnalysis("p1", "analysis-key", "synthetic-csrf", input);
  expect(JSON.parse(String(fetch.mock.calls[0][1]?.body))).toEqual({ kind: "classify", ...input });
});

it("sends review filters, an explicit page and an atomic revisioned update", async () => {
  const fetch = vi.fn().mockImplementation(() => Promise.resolve(Response.json({})));
  vi.stubGlobal("fetch", fetch);
  const signal = new AbortController().signal;
  await listReview("project", "run", { category: "other", selected: false, q: "合成 & %" },
    "cursor==", 50, signal);
  const [url, options] = fetch.mock.calls[0];
  const params = new URL(url, "http://127.0.0.1").searchParams;
  const query: Record<string, string> = {};
  params.forEach((value, key) => { query[key] = value; });
  expect(query).toEqual({
    run_id: "run", category: "other", selected: "false",
    q: "合成 & %", cursor: "cursor==", limit: "50",
  });
  expect(options.signal).toBe(signal);

  await updateReview("project", "run", ["first", "second"], false, "synthetic-csrf");
  const [path, init] = fetch.mock.calls[1];
  expect(path).toBe("/api/v1/projects/project/review");
  expect(init.method).toBe("PATCH");
  expect(init.headers.get("X-CSRF-Token")).toBe("synthetic-csrf");
  expect(JSON.parse(init.body)).toEqual({
    run_id: "run", item_ids: ["first", "second"], selected: false,
  });
});

it("sends all active filters in a single bulk review request", async () => {
  const commit = { changed_count: 599, selected_count: 0 };
  const fetch = vi.fn().mockResolvedValue(Response.json(commit));
  vi.stubGlobal("fetch", fetch);

  await expect(updateReviewSelection("project", "run", { category: "needs_review", selected: true, q: "合成" },
    false, "synthetic-csrf")).resolves.toEqual(commit);
  expect(fetch).toHaveBeenCalledTimes(1);
  const [path, init] = fetch.mock.calls[0];
  expect(path).toBe("/api/v1/projects/project/review/selection");
  expect(init.method).toBe("PATCH");
  expect(init.headers.get("X-CSRF-Token")).toBe("synthetic-csrf");
  expect(JSON.parse(init.body)).toEqual({
    run_id: "run", filters: { category: "needs_review", selected: true, q: "合成" }, selected: false,
  });
});

it("sends a signed millisecond offset and range choice", async () => {
  const commit = { changed_count: 3, selected_count: 2 };
  const fetch = vi.fn().mockResolvedValue(Response.json(commit));
  vi.stubGlobal("fetch", fetch);
  expect(await updateReviewOffset("project", "run", "synthetic-item", -125, true, "synthetic-csrf")).toEqual(commit);
  const [path, init] = fetch.mock.calls[0];
  expect(path).toBe("/api/v1/projects/project/review/offset");
  expect(init.method).toBe("PATCH");
  expect(init.headers.get("X-CSRF-Token")).toBe("synthetic-csrf");
  expect(JSON.parse(init.body)).toEqual({
    run_id: "run", item_id: "synthetic-item", offset_ms: -125, apply_to_following: true,
  });
});

it("loads all matching review rows in cursor order for one scrollable list", async () => {
  const items = Array.from({ length: 10_001 }, (_, i) => ({ item_id: `synthetic-${i}` }));
  const fetch = vi.fn(async (url: string) => {
    const params = new URL(url, "http://127.0.0.1").searchParams;
    expect(params.get("q")).toBe("合成");
    expect(params.get("limit")).toBe("500");
    const offset = Number(params.get("cursor") ?? 0);
    const end = offset + 500;
    return Response.json({
      items: items.slice(offset, end), next_cursor: end < items.length ? String(end) : null,
      selected_count: 2, has_needs_review: true,
    });
  });
  vi.stubGlobal("fetch", fetch);
  const signal = new AbortController().signal;

  await expect(loadReviewResults("project", "run", { q: "合成" }, signal))
    .resolves.toEqual({ items, selected_count: 2, has_needs_review: true });
  expect(fetch).toHaveBeenCalledTimes(21);
  expect(fetch).toHaveBeenLastCalledWith(expect.stringContaining("cursor=10000"), expect.objectContaining({ signal }));
});

it("assembles a scrollable list without review version fields", async () => {
  vi.stubGlobal("fetch", vi.fn()
    .mockResolvedValueOnce(Response.json({ items: [{ item_id: "first" }], next_cursor: "next", selected_count: 0 }))
    .mockResolvedValueOnce(Response.json({ items: [{ item_id: "second" }], next_cursor: null, selected_count: 0 })));

  await expect(loadReviewResults("project", "run", {}, new AbortController().signal))
    .resolves.toMatchObject({ items: [{ item_id: "first" }, { item_id: "second" }] });
});


it("binds review exports, edits and derived snapshots to the preview", async () => {
  const mock = vi.fn().mockResolvedValueOnce(new Response("sample"))
    .mockResolvedValueOnce(Response.json({})).mockResolvedValueOnce(Response.json({}));
  vi.stubGlobal("fetch", mock);
  const version = { run_id: "run" };
  const file = await exportFile("p", { ...version, format: "csv", original_text: false, original_time: false,
    selected_only: true, compatible_only: false }, "csrf", "export");
  expect(await file.text()).toBe("sample");
  await commitText("p", { ...version, filters: { sources: ["A", "B"] }, action: "spaces",
    find: "", replacement: "", include_edited: false }, "csrf", "preview", "bulk");
  await deriveSnapshot("p", version, "csrf", "derived");
  const [download, change, snapshot] = mock.mock.calls;
  expect(download[1].headers.get("Preview-Token")).toBe("export");
  expect(change[1].headers.get("Idempotency-Key")).toBe("bulk");
  expect(change[1].headers.get("Preview-Token")).toBe("preview");
  expect(JSON.parse(change[1].body).filters.sources).toEqual(["A", "B"]);
  expect(snapshot[0]).toBe("/api/v1/projects/p/snapshots/from-review");
  expect(JSON.parse(snapshot[1].body)).toEqual(version);
});

it("manages presets, trial analysis requests, and generic review decision filters", async () => {
  const mock = vi.fn().mockImplementation(async () => Response.json({ items: [], next_cursor: null }));
  vi.stubGlobal("fetch", mock);

  await listPresets(true);
  await getPreset("preset-1");
  await listPresetVersions("preset-1");
  await createPreset({
    name: "广告筛选", description: "清理推广", operations: ["filter"], subtitle_policy: "none", instructions: "排除广告",
  }, "csrf-token");
  await updatePreset("preset-1", {
    name: "广告筛选 v2", description: "", operations: ["filter"], subtitle_policy: "optional",
    instructions: "排除广告与引流", expected_version: 1,
  }, "csrf-token");
  await duplicatePreset("preset-1", "csrf-token", { version: 1 });
  await deactivatePreset("preset-1", 2, "csrf-token");
  await exportPreset("preset-1");
  await previewPresetImport('{"format_version":1}', "csrf-token");
  await confirmPresetImport('{"format_version":1}', "preview-tok", "csrf-token");
  await createAnalysis("p1", "trial-key", "csrf-token", {
    snapshot_id: "s1", llm_config_version: 2, preset_id: "preset-1", preset_version: 2,
    run_requirements: "临时要求", trial: true, sample: { mode: "random", count: 15, seed: 42 },
  });
  await getTrialRunItems("p1", "r-trial");
  await listReview("p1", "r-formal", { decision: "exclude" }, undefined, 100);
  await deletePreset("preset-1", "csrf-token");

  const calls = mock.mock.calls;
  expect(calls[0][0]).toBe("/api/v1/presets?include_inactive=true");
  expect(calls[1][0]).toBe("/api/v1/presets/preset-1");
  expect(calls[2][0]).toBe("/api/v1/presets/preset-1/versions");
  expect(calls[3][0]).toBe("/api/v1/presets");
  expect(calls[4][0]).toBe("/api/v1/presets/preset-1");
  expect(calls[4][1].method).toBe("PUT");
  expect(JSON.parse(String(calls[4][1].body))).toMatchObject({ expected_version: 1, subtitle_policy: "optional" });
  expect(calls[5][0]).toBe("/api/v1/presets/preset-1/duplicate");
  expect(calls[6][0]).toBe("/api/v1/presets/preset-1/deactivate");
  expect(calls[7][0]).toBe("/api/v1/presets/preset-1/export");
  expect(calls[8][0]).toBe("/api/v1/presets/import/preview");
  expect(calls[9][0]).toBe("/api/v1/presets/import");
  expect(new Headers(calls[9][1].headers).get("Preview-Token")).toBe("preview-tok");
  expect(JSON.parse(String(calls[10][1].body))).toEqual({
    kind: "classify", snapshot_id: "s1", llm_config_version: 2, preset_id: "preset-1", preset_version: 2,
    run_requirements: "临时要求", trial: true, sample: { mode: "random", count: 15, seed: 42 },
  });
  expect(calls[11][0]).toBe("/api/v1/projects/p1/runs/r-trial/trial-items");
  expect(calls[12][0]).toContain("decision=exclude");
  expect(calls[13][0]).toBe("/api/v1/presets/preset-1");
  expect(calls[13][1].method).toBe("DELETE");
});
