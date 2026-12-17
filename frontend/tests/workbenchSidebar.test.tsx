// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, expect, it, vi } from "vitest";
import {
  createProject, getPendingSendDecision, getVideoParts, listProjects,
  type Project, type VideoPart,
} from "../src/api/workbench";
import { QuestionProvider } from "../src/components/QuestionDialog";
import { Workbench } from "../src/features/Workbench";

vi.mock("../src/api/workbench", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../src/api/workbench")>();
  return {
    ...actual,
    listProjects: vi.fn(),
    getPendingSendDecision: vi.fn(),
    getVideoParts: vi.fn(),
    createProject: vi.fn(),
  };
});

vi.mock("../src/features/ProjectWorkflow", () => ({
  ProjectWorkflow: () => <div data-testid="project-workflow" />,
}));

const part: VideoPart = {
  bvid: "BV1xx411c7mD", page: 1, cid: "101", duration_ms: 60_000, title: "正片", video_title: "新建的视频",
};

function renderWorkbench() {
  const onUnauthorized = vi.fn();
  render(<QuestionProvider>
    <Workbench session={{ csrf_token: "csrf-token" }} onUnauthorized={onUnauthorized}
      modelSettingsRevision={0} bilibiliVersion={1} sendRate={null} onSendControl={vi.fn()} />
  </QuestionProvider>);
  return { onUnauthorized };
}

beforeAll(() => {
  (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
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
  document.documentElement.style.fontSize = "16px";
  vi.stubGlobal("ResizeObserver", class {
    observe() {}
    unobserve() {}
    disconnect() {}
  });
  vi.mocked(listProjects).mockReset().mockResolvedValue({ items: [], next_cursor: null });
  vi.mocked(getPendingSendDecision).mockReset().mockResolvedValue(null);
  vi.mocked(getVideoParts).mockReset();
  vi.mocked(createProject).mockReset();
  localStorage.clear();
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("keeps one new-project entry in the sidebar and opens a centered dialog instead of an inline form", async () => {
  renderWorkbench();
  const sidebar = screen.getByRole("complementary");
  const open = within(sidebar).getByRole("button", { name: "新建项目" }) as HTMLButtonElement;
  await waitFor(() => expect(open.disabled).toBe(false));

  expect(within(sidebar).getAllByRole("button", { name: /新建项目|预装弹幕/ })).toHaveLength(1);
  expect(within(sidebar).queryByRole("button", { name: "预装弹幕" })).toBeNull();
  expect(screen.queryByLabelText("目标视频 BV 号")).toBeNull();

  fireEvent.click(open);
  const dialog = await screen.findByRole("dialog", { name: "新建项目" });
  expect(dialog.className).toContain("max-w-xl");
  expect(dialog.className).toContain("w-[calc(100%_-_2rem)]");
  expect(within(sidebar).queryByLabelText("目标视频 BV 号")).toBeNull();

  fireEvent.click(within(dialog).getByRole("button", { name: "关闭新建项目弹窗" }));
  await waitFor(() => expect(screen.queryByRole("dialog", { name: "新建项目" })).toBeNull());
});

it("creates a project from the dialog and selects the refreshed project in the sidebar", async () => {
  const created: Project = {
    id: "project-created", creation_order: 5, name: "新建的视频", target_bvid: part.bvid, target_page: 1,
    completed: false, send_needs_review: false, send_partial_failure: false, send_queue: null,
    activity: { stage: "download", running: false, active: false },
  };
  vi.mocked(getVideoParts).mockResolvedValue([part]);
  vi.mocked(createProject).mockResolvedValue(created);
  renderWorkbench();
  const sidebar = screen.getByRole("complementary");
  const open = within(sidebar).getByRole("button", { name: "新建项目" }) as HTMLButtonElement;
  await waitFor(() => expect(open.disabled).toBe(false));

  fireEvent.click(open);
  const dialog = await screen.findByRole("dialog", { name: "新建项目" });
  fireEvent.change(within(dialog).getByLabelText("目标视频 BV 号"), { target: { value: part.bvid } });
  fireEvent.click(within(dialog).getByRole("button", { name: "读取分 P" }));
  const create = await within(dialog).findByRole("button", { name: "创建项目" });
  await waitFor(() => expect((create as HTMLButtonElement).disabled).toBe(false));
  fireEvent.click(create);

  await waitFor(() => expect(createProject).toHaveBeenCalledWith(
    { target_bvid: part.bvid, target_page: 1 }, "csrf-token", "bilibili",
  ));
  await waitFor(() => expect(within(sidebar).getByTitle("新建的视频").closest("button")?.getAttribute("aria-pressed"))
    .toBe("true"));
  expect(screen.queryByRole("dialog", { name: "新建项目" })).toBeNull();
});
