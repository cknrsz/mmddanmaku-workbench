import { renderToStaticMarkup } from "react-dom/server";
import { expect, it, vi } from "vitest";
import type { Task } from "../src/api/workbench";
import { QuestionProvider } from "../src/components/QuestionDialog";
import { SendProgress } from "../src/features/SendProgress";
import { SendAttributes, SendPreviewRow, SendPreviewWarnings } from "../src/features/SendPreview";

vi.mock("../src/features/DeliveryPanel", () => ({
  DeliveryPanel: ({ dual }: { dual: boolean }) => <div data-dual={dual} />,
}));

const resumedTask: Task = {
  id: "synthetic-send", project_id: "synthetic-project", kind: "send", state: "queued",
  creation_order: 1, version: 4,
  progress: { done: 2, total: 5, failed: 0, skipped: 0, unknown: 0, withdrawn: 0 },
  checkpoint: { started: true }, next_attempt_at: "2099-01-01T00:00:00Z", error: null,
};
const limitError = { code: "send_rate_limited", message: "发送限流，等待重试", retryable: true };

it("offers resume after the first publication receipt is handled even with another unknown receipt", () => {
  const render = (publication_first_needs_review: boolean) => renderToStaticMarkup(<QuestionProvider>
    <SendProgress task={{
      ...resumedTask, state: "paused", progress: { ...resumedTask.progress, unknown: publication_first_needs_review ? 2 : 1 },
      checkpoint: { started: true, publication_first_pending: true, publication_first_needs_review,
        publication_first_delivery_id: "synthetic-first" },
    }} csrf="synthetic-csrf" onProgress={() => {}} onTask={() => true} onTaskMissing={() => {}}
      onControl={() => {}} onUnauthorized={() => {}} />
  </QuestionProvider>);

  expect(render(true)).not.toContain(">恢复</button>");
  expect(render(false)).toContain(">恢复</button>");
});

it.each([
  ["waiting", "正在等待稿件公开"],
  ["checking", "核对计划公开时间"],
  ["blocked", "等待进一步操作"],
  ["awaiting_decision", "稿件已公开，等待确认装填"],
  [undefined, "正在等待稿件公开"],
] as const)("shows publication status %s for a scheduled batch", (status, label) => {
  const task: Task = {
    ...resumedTask, checkpoint: { publication: "pending" }, next_attempt_at: null,
  };
  const markup = renderToStaticMarkup(<QuestionProvider>
    <SendProgress task={task} csrf="synthetic-csrf" publicationStatus={status}
      onProgress={() => {}} onTask={() => true} onTaskMissing={() => {}} onControl={() => {}} onUnauthorized={() => {}} />
  </QuestionProvider>);
  expect(markup).toContain(`<h3 class="font-semibold">${label}</h3>`);
  expect(markup.includes("确认装填弹幕</button>")).toBe(status === "awaiting_decision");
});

it("places the refresh action before the primary account switch while awaiting publication", () => {
  const account = { state: "ready", next_attempt_at: null, error: null } as const;
  const task: Task = {
    ...resumedTask, next_attempt_at: null,
    checkpoint: { publication: "pending", accounts: { primary: account, secondary: account } },
  };
  const render = (current: Task, publicationStatus: "waiting" | "checking" = "waiting") =>
    renderToStaticMarkup(<QuestionProvider>
      <SendProgress task={current} csrf="synthetic-csrf" publicationStatus={publicationStatus}
        publishAt={Date.now() / 1000 + 60} onProgress={() => {}} onTask={() => true} onTaskMissing={() => {}}
        onControl={() => {}} onUnauthorized={() => {}} />
    </QuestionProvider>);
  expect(render(task)).toMatch(/刷新预计公开时间.*改为主账号发送.*取消该投递.*暂停/);
  expect(render(task, "checking")).not.toContain("刷新预计公开时间");
  const paused = render({ ...task, state: "paused", checkpoint: { publication: null } });
  expect(paused).toContain("已暂停");
  expect(paused).toContain(">恢复</button>");
  expect(paused).not.toContain("刷新预计公开时间");
});

it("shows the countdown until publication time and waits for dispatch", () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2099-01-01T00:00:00Z"));
  try {
    const task: Task = { ...resumedTask, checkpoint: { publication: "pending" }, next_attempt_at: null };
    const render = (status: "waiting" | "checking", publishAt: number) => renderToStaticMarkup(<QuestionProvider>
      <SendProgress task={task} csrf="synthetic-csrf" publicationStatus={status} publishAt={publishAt}
        onProgress={() => {}} onTask={() => true} onTaskMissing={() => {}} onControl={() => {}} onUnauthorized={() => {}} />
    </QuestionProvider>);
    const future = Date.now() / 1000 + 90061;
    expect(render("waiting", future)).toContain("预计公开时间：");
    expect(render("waiting", future)).toContain("还剩 1天 1时 1分 1秒");
    const due = render("waiting", Date.now() / 1000 - 1);
    expect(due).toContain('<h3 class="font-semibold">等待计划投递</h3>');
    expect(due).not.toContain("还剩");
    expect(render("checking", future)).not.toContain("预计公开时间：");
  } finally {
    vi.useRealTimers();
  }
});

it.each([
  ["actively sending", { ...resumedTask, state: "running", next_attempt_at: null }, "弹幕发送中"],
  ["resumed during a send interval", resumedTask, "弹幕发送中"],
  ["between sends", { ...resumedTask, state: "backoff" }, "弹幕发送中"],
  ["waiting on a rate limit", { ...resumedTask, state: "backoff", error: limitError }, "弹幕发送中"],
  ["paused during a send interval", { ...resumedTask, state: "paused" }, "已暂停"],
  ["waiting behind another batch", {
    ...resumedTask, checkpoint: { started: true, waiting_after_priority: true },
  }, "投递排队中"],
  ["waiting for the first send", {
    ...resumedTask, checkpoint: {}, next_attempt_at: null,
  }, "投递排队中"],
] as const)("shows the status for a batch %s", (_scenario, task, label) => {
  const markup = renderToStaticMarkup(<QuestionProvider>
    <SendProgress task={task} csrf="synthetic-csrf" onProgress={() => {}} onTask={() => true} onTaskMissing={() => {}} onControl={() => {}} onUnauthorized={() => {}} />
  </QuestionProvider>);
  expect(markup).toContain(`<h3 class="font-semibold">${label}</h3>`);
  if (task.next_attempt_at) expect(markup).toContain("下次尝试");
  if (task.error) expect(markup).toContain(task.error.message);
});

it("shows the saved send runtime before the ETA and freezes it when paused or finished", () => {
  vi.useFakeTimers();
  const activeSince = "2099-01-01T00:00:00Z";
  const render = (state: Task["state"], runtime?: Task["checkpoint"]["runtime"]) => renderToStaticMarkup(<QuestionProvider>
    <SendProgress task={{ ...resumedTask, state, checkpoint: { started: !!runtime, runtime } }} csrf="synthetic-csrf"
      onProgress={() => {}} onTask={() => true} onTaskMissing={() => {}} onControl={() => {}} onUnauthorized={() => {}} />
  </QuestionProvider>);
  try {
    vi.setSystemTime(new Date("2099-01-01T00:00:02.500Z"));
    expect(render("queued")).not.toContain("已运行时间");
    expect(render("running", { elapsed_ms: 60_000, active_since: activeSince }))
      .toMatch(/已运行时间：1分2秒.*预计剩余时间/);
    const frozen = { elapsed_ms: 62_500, active_since: null };
    vi.setSystemTime(new Date("2099-01-01T00:01:00Z"));
    for (const state of ["pausing", "paused", "succeeded"] as const) {
      const markup = render(state, frozen);
      expect(markup).toContain("已运行时间：1分2秒");
      expect(markup).not.toContain("预计剩余时间");
    }
    expect(render("backoff", { ...frozen, active_since: "2099-01-01T00:00:56Z" })).toContain("已运行时间：1分6秒");
  } finally {
    vi.useRealTimers();
  }
});

it("stacks account countdowns next to the send status and uses two delivery columns", () => {
  const task: Task = {
    ...resumedTask, state: "backoff",
    checkpoint: { started: true, accounts: {
      primary: { state: "waiting", next_attempt_at: "2099-01-01T00:00:05Z", error: limitError },
      secondary: { state: "waiting", next_attempt_at: "2099-01-01T00:00:10Z", error: null },
    } },
  };
  const markup = renderToStaticMarkup(<QuestionProvider>
    <SendProgress task={task} csrf="synthetic-csrf" onProgress={() => {}} onTask={() => true} onTaskMissing={() => {}} onControl={() => {}} onUnauthorized={() => {}} />
  </QuestionProvider>);
  expect(markup.match(/下次尝试/g)).toHaveLength(2);
  expect(markup).toMatch(/弹幕发送中<\/h3><div class="flex flex-col">.*主账号.*下次尝试.*发送限流，等待重试.*次账号.*下次尝试/);
  expect(markup).toMatch(/改为主账号发送.*取消该投递.*暂停/);
  expect(markup).toContain('data-dual="true"');
});

it("returns to one delivery column and offers to switch back to dual sending", () => {
  const task: Task = {
    ...resumedTask, state: "running",
    checkpoint: { primary_only: true, accounts: {
      primary: { state: "ready", next_attempt_at: null, error: null },
      secondary: { state: "sending", next_attempt_at: null, error: null },
    } },
  };
  const markup = renderToStaticMarkup(<QuestionProvider>
    <SendProgress task={task} csrf="synthetic-csrf" onProgress={() => {}} onTask={() => true} onTaskMissing={() => {}} onControl={() => {}} onUnauthorized={() => {}} />
  </QuestionProvider>);
  expect(markup).toContain('data-dual="false"');
  expect(markup).toContain("改为双账号发送");
  expect(markup).not.toContain("改为主账号发送");
});

it.each([
  [undefined, "次账号发送"],
  ["primary", "主账号发送"],
] as const)("appends the planned or actual sender to the attributes (%s)", (accountRole, label) => {
  const markup = renderToStaticMarkup(<SendAttributes accountRole={accountRole} item={{
    item_id: "id:101", time_ms: 2000, text: "合成弹幕", font_size: 25, color_rgb: 0xFFFFFF, mode: 5,
    checkbox_type: 0, effect_differences: [], account_role: "secondary",
  }} />);
  expect(markup).toContain(`00:02.000 · 字号 25 · #ffffff · 顶部弹幕 · ${label}`);
  expect(markup).not.toContain("毫秒");
});

it("formats negative send offsets as signed media time without a unit suffix", () => {
  const markup = renderToStaticMarkup(<SendAttributes item={{
    item_id: "id:102", time_ms: -150, text: "合成弹幕", font_size: 25, color_rgb: 0xFFFFFF, mode: 5,
    checkbox_type: 0, effect_differences: [], account_role: null,
  }} />);
  expect(markup).toContain("-00:00.150");
  expect(markup).not.toContain("毫秒");
});

it("marks only the preview rows skipped due to account level", () => {
  const item = {
    item_id: "id:103", time_ms: 1000, text: "合成弹幕", font_size: 25, color_rgb: 0xFFFFFF, mode: 5,
    checkbox_type: 0,
  } as const;
  const render = (level_skip: boolean) => renderToStaticMarkup(
    <SendPreviewRow item={{ ...item, effect_differences: [], level_skip }} />,
  );
  expect(render(true)).toContain('<p class="text-warning">账号等级不足，将跳过该弹幕</p>');
  expect(render(false)).not.toContain("账号等级不足");
});

it("renders account level, ownership and publication warnings as separate rows", () => {
  const markup = renderToStaticMarkup(<SendPreviewWarnings preview={{
    level_skip_count: 1, uploader_skip_count: 1, preload_uses_saved_time: true,
  }} />);
  expect(markup.match(/<p role="status" class="font-semibold text-warning">/g)).toHaveLength(3);
  expect(markup).toContain("账号等级不足，部分弹幕无法发送</p>");
  expect(markup).toContain("UP主弹幕不会被发送。</p>");
  expect(markup).toContain("软件无法自动感知稿件改期。</p>");
});
