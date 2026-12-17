// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, expect, it, vi } from "vitest";
import {
  listReviewableRuns, loadReviewResults, type AnalysisRun, type ReviewResults, type ReviewRow,
} from "../src/api/workbench";
import { QuestionProvider } from "../src/components/QuestionDialog";
import { ReviewPanel } from "../src/features/ReviewPanel";

vi.mock("../src/api/workbench", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../src/api/workbench")>();
  return {
    ...actual,
    listReviewableRuns: vi.fn(),
    loadReviewResults: vi.fn(),
  };
});

const row: ReviewRow = {
  item_id: "item-1", source_name: "合成来源文件.csv", offset_ms: 0, text_edited: false, time_ms: 1100,
  text: "合成弹幕", color_rgb: null, font_size: 25, mode: 1, checkbox_type: 0, selected: true,
  selection_source: "suggestion", classification: null, nearby_cues: [], evidence_cues: [],
};

const results: ReviewResults = {
  items: [row], sources: ["合成来源文件.csv"], selected_count: 1, has_needs_review: false,
};

function makeRun(strategy: AnalysisRun["strategy"]): AnalysisRun {
  return {
    id: "run-1", project_id: "project-1", snapshot_id: "snapshot-1", name: "合成分析运行",
    subtitle_version_id: null, foreign_subtitle_version_id: null, config: null, prompt_version: null,
    strategy, state: "succeeded",
  };
}

function renderPanel(strategy: AnalysisRun["strategy"] = "skipped", sendInQueue = false) {
  vi.mocked(listReviewableRuns).mockResolvedValue({ items: [makeRun(strategy)], next_cursor: null });
  vi.mocked(loadReviewResults).mockResolvedValue(results);
  return render(<QuestionProvider>
    <ReviewPanel projectId="project-1" csrf="csrf" sendInQueue={sendInQueue}
      onUnauthorized={() => {}} onPreview={async () => {}} />
  </QuestionProvider>);
}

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
  vi.mocked(listReviewableRuns).mockReset();
  vi.mocked(loadReviewResults).mockReset();
});

afterEach(() => cleanup());

it("starts with review details collapsed for a skipped analysis and remembers manual toggles", async () => {
  renderPanel("skipped");
  await screen.findByRole("table", { name: "弹幕审核" });
  const toggle = screen.getByRole("button", { name: "审核依据" });
  expect(toggle.getAttribute("aria-expanded")).toBe("false");
  expect(screen.queryByRole("complementary", { name: "审核依据" })).toBeNull();

  fireEvent.click(toggle);
  expect(toggle.getAttribute("aria-expanded")).toBe("true");
  expect(screen.getByRole("complementary", { name: "审核依据" }).textContent).toContain("合成弹幕");

  fireEvent.click(toggle);
  expect(toggle.getAttribute("aria-expanded")).toBe("false");
  expect(screen.queryByRole("complementary", { name: "审核依据" })).toBeNull();
});

it("keeps review details expanded by default when analysis results exist", async () => {
  renderPanel("full");
  await screen.findByRole("table", { name: "弹幕审核" });
  expect(screen.getByRole("button", { name: "审核依据" }).getAttribute("aria-expanded")).toBe("true");
  expect(screen.getByRole("complementary", { name: "审核依据" })).not.toBeNull();
});

it("shows send locking beside preview and opens batch tools from a closing menu", async () => {
  renderPanel("full", true);
  await screen.findByRole("table", { name: "弹幕审核" });
  expect(screen.getByText("投递任务正在进行，请先取消该投递")).not.toBeNull();
  expect((screen.getByRole("button", { name: "前往预览&发送" }) as HTMLButtonElement).disabled).toBe(true);

  const trigger = screen.getByRole("button", { name: /批量工具/ });
  fireEvent.click(trigger);
  const menu = screen.getByRole("menu", { name: "批量工具" });
  expect(within(menu).getByRole("menuitem", { name: "导出弹幕" })).not.toBeNull();
  expect(within(menu).getByRole("menuitem", { name: "重置选择" })).not.toBeNull();
  fireEvent.click(within(menu).getByRole("menuitem", { name: "批量替换" }));
  expect(trigger.getAttribute("aria-expanded")).toBe("false");
  expect(await screen.findByRole("dialog", { name: "批量替换" })).not.toBeNull();
});

it("keeps the reset choice wired to the existing confirmation", async () => {
  renderPanel("full");
  await screen.findByRole("table", { name: "弹幕审核" });
  fireEvent.click(screen.getByRole("button", { name: /批量工具/ }));
  fireEvent.click(screen.getByRole("menuitem", { name: "重置选择" }));
  const dialog = await screen.findByRole("dialog", { name: "重置当前分析运行的全部人工选择？" });
  expect(within(dialog).getByRole("button", { name: "重置选择" })).not.toBeNull();
  fireEvent.click(within(dialog).getByRole("button", { name: "取消" }));
});

it("opens the advanced filter popover, applies conditions and closes by Escape or an outside click", async () => {
  renderPanel("full");
  await screen.findByRole("table", { name: "弹幕审核" });
  const trigger = screen.getByRole("button", { name: /高级筛选/ });

  fireEvent.click(trigger);
  let popover = screen.getByRole("dialog", { name: "高级筛选" });
  expect(popover).not.toBeNull();
  fireEvent.keyDown(popover, { key: "Escape" });
  expect(screen.queryByRole("dialog", { name: "高级筛选" })).toBeNull();

  fireEvent.click(trigger);
  popover = screen.getByRole("dialog", { name: "高级筛选" });
  fireEvent.change(within(popover).getByLabelText("生效起点秒"), { target: { value: "2" } });
  fireEvent.click(within(popover).getByRole("button", { name: "应用" }));
  await waitFor(() => {
    const call = vi.mocked(loadReviewResults).mock.calls.at(-1);
    expect(call?.[0]).toBe("project-1");
    expect(call?.[1]).toBe("run-1");
    expect(call?.[2]).toEqual(expect.objectContaining({ start_ms: 2000 }));
  });
  expect(trigger.getAttribute("title")).toBe("已启用 1 项高级筛选条件");

  fireEvent.click(trigger);
  expect(screen.getByRole("dialog", { name: "高级筛选" })).not.toBeNull();
  fireEvent.pointerDown(document.body);
  expect(screen.queryByRole("dialog", { name: "高级筛选" })).toBeNull();
});
