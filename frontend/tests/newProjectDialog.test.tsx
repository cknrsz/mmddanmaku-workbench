// @vitest-environment jsdom
import { act, useState } from "react";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, expect, it, vi } from "vitest";
import {
  ApiError, createPreloadProject, createProject, getVideoParts, listPreloadParts,
  type PreloadPart, type Project, type VideoPart,
} from "../src/api/workbench";
import { formatPreloadPublishAt } from "../src/features/PreloadPicker";
import { NewProjectDialog } from "../src/features/NewProjectDialog";

vi.mock("../src/api/workbench", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../src/api/workbench")>();
  return {
    ...actual,
    getVideoParts: vi.fn(),
    createProject: vi.fn(),
    listPreloadParts: vi.fn(),
    createPreloadProject: vi.fn(),
  };
});

const firstPart: VideoPart = {
  bvid: "BV1xx411c7mD", page: 1, cid: "101", duration_ms: 60_000, title: "第一集", video_title: "目标视频",
};
const secondPart: VideoPart = { ...firstPart, page: 2, cid: "102", title: "第二集" };

const preloadEntries: PreloadPart[] = [
  {
    part: { bvid: "BV1aa411c7mD", page: 1, cid: "201", duration_ms: 90_000, title: "正片", video_title: "定时稿件甲" },
    publish_at: 1_800_000_000, already_created: false,
  },
  {
    part: { bvid: "BV1bb411c7mD", page: 2, cid: "202", duration_ms: 90_000, title: "花絮", video_title: "定时稿件乙" },
    publish_at: 1_800_003_600, already_created: false,
  },
];

function makeProject(overrides: Partial<Project> = {}): Project {
  return {
    id: "project-new", creation_order: 10, name: "新建的视频", target_bvid: "BV1xx411c7mD", target_page: 1,
    completed: false, send_needs_review: false, send_partial_failure: false, send_queue: null,
    activity: { stage: "download", running: false, active: false }, ...overrides,
  };
}

function renderDialog(overrides: Partial<Parameters<typeof NewProjectDialog>[0]> = {}) {
  const props = {
    csrf: "csrf-token", onClose: vi.fn(), onCreated: vi.fn(), onUnauthorized: vi.fn(), ...overrides,
  };
  render(<NewProjectDialog {...props} />);
  return props;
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
  vi.mocked(getVideoParts).mockReset();
  vi.mocked(createProject).mockReset();
  vi.mocked(listPreloadParts).mockReset();
  vi.mocked(createPreloadProject).mockReset();
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

it("opens with the published mode selected, closes without submitting, and resets on reopen", async () => {
  vi.mocked(listPreloadParts).mockResolvedValue([]);
  function Harness() {
    const [open, setOpen] = useState(true);
    return <>
      <button type="button" onClick={() => setOpen(true)}>再次打开</button>
      {open && <NewProjectDialog csrf="csrf-token" onClose={() => setOpen(false)}
        onCreated={vi.fn()} onUnauthorized={vi.fn()} />}
    </>;
  }
  render(<Harness />);

  const dialog = screen.getByRole("dialog", { name: "新建项目" }) as HTMLDialogElement;
  expect(dialog.open).toBe(true);
  expect(dialog.className).toContain("max-w-xl");
  expect(dialog.className).toContain("backdrop:bg-scrim");
  expect(screen.getByText("选择目标视频来源，支持已公开稿件或定时发布预装")).toBeTruthy();
  expect(screen.getByRole("button", { name: /已公开视频（BV 号）/ }).getAttribute("aria-pressed")).toBe("true");
  expect((screen.getByRole("button", { name: "创建项目" }) as HTMLButtonElement).disabled).toBe(true);

  fireEvent.change(screen.getByLabelText("目标视频 BV 号"), { target: { value: "BV1xx411c7mD" } });
  fireEvent.click(screen.getByRole("button", { name: /预装弹幕（待公开）/ }));
  expect(await screen.findByText("暂无待公开定时稿件")).toBeTruthy();
  expect(listPreloadParts).toHaveBeenCalledTimes(1);

  fireEvent.click(screen.getByRole("button", { name: "取消" }));
  expect(dialog.open).toBe(false);
  expect(screen.queryByRole("dialog", { name: "新建项目" })).toBeNull();

  fireEvent.click(screen.getByRole("button", { name: "再次打开" }));
  const reopened = screen.getByRole("dialog", { name: "新建项目" });
  expect(within(reopened).getByRole("button", { name: /已公开视频（BV 号）/ }).getAttribute("aria-pressed")).toBe("true");
  expect((within(reopened).getByLabelText("目标视频 BV 号") as HTMLInputElement).value).toBe("");
  expect(within(reopened).queryByText("暂无待公开定时稿件")).toBeNull();

  fireEvent.click(within(reopened).getByRole("button", { name: "关闭新建项目弹窗" }));
  expect(screen.queryByRole("dialog", { name: "新建项目" })).toBeNull();
});

it("reads video parts, submits the chosen part as a published project, and closes", async () => {
  vi.mocked(getVideoParts).mockResolvedValue([firstPart, secondPart]);
  const created = makeProject({ target_page: 2 });
  vi.mocked(createProject).mockResolvedValue(created);
  const props = renderDialog();

  const create = screen.getByRole("button", { name: "创建项目" }) as HTMLButtonElement;
  expect(create.disabled).toBe(true);
  fireEvent.change(screen.getByLabelText("目标视频 BV 号"), { target: { value: "BV1xx411c7mD" } });
  fireEvent.click(screen.getByRole("button", { name: "读取分 P" }));
  const select = await screen.findByLabelText("目标视频分 P");
  await waitFor(() => expect((select as HTMLSelectElement).disabled).toBe(false));
  fireEvent.change(select, { target: { value: "2" } });
  expect(create.disabled).toBe(false);

  fireEvent.click(create);
  await waitFor(() => expect(props.onCreated).toHaveBeenCalledWith(created));
  expect(createProject).toHaveBeenCalledWith(
    { target_bvid: "BV1xx411c7mD", target_page: 2 }, "csrf-token", "bilibili",
  );
  expect(props.onClose).toHaveBeenCalledTimes(1);
  expect(props.onUnauthorized).not.toHaveBeenCalled();
});

it("fetches preload candidates once on mode entry, refreshes on demand, and creates the selected part", async () => {
  vi.mocked(listPreloadParts).mockResolvedValue(preloadEntries);
  const created = makeProject({ id: "preload-project", target_bvid: "BV1bb411c7mD", target_page: 2 });
  vi.mocked(createPreloadProject).mockResolvedValue(created);
  const props = renderDialog();

  fireEvent.click(screen.getByRole("button", { name: /预装弹幕（待公开）/ }));
  expect(await screen.findByText("定时稿件甲")).toBeTruthy();
  expect(screen.getByText("定时稿件乙")).toBeTruthy();
  expect(screen.getByText(`预计公开：${formatPreloadPublishAt(preloadEntries[0].publish_at)}`)).toBeTruthy();
  expect(screen.getByText(/BV1aa411c7mD/)).toBeTruthy();
  expect(listPreloadParts).toHaveBeenCalledTimes(1);
  expect((screen.getByRole("button", { name: "创建预装项目" }) as HTMLButtonElement).disabled).toBe(true);

  fireEvent.click(screen.getByRole("button", { name: /已公开视频（BV 号）/ }));
  fireEvent.click(screen.getByRole("button", { name: /预装弹幕（待公开）/ }));
  expect(listPreloadParts).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByRole("button", { name: "刷新列表" }));
  await waitFor(() => expect(listPreloadParts).toHaveBeenCalledTimes(2));

  fireEvent.click(await screen.findByRole("radio", { name: /定时稿件乙/ }));
  const create = screen.getByRole("button", { name: "创建预装项目" }) as HTMLButtonElement;
  expect(create.disabled).toBe(false);
  fireEvent.click(create);
  await waitFor(() => expect(props.onCreated).toHaveBeenCalledWith(created));
  expect(createPreloadProject).toHaveBeenCalledWith(preloadEntries[1].part, "csrf-token");
  expect(props.onClose).toHaveBeenCalledTimes(1);
});

it("shows loading, empty, and request error states in the preload list", async () => {
  let resolveList!: (entries: PreloadPart[]) => void;
  vi.mocked(listPreloadParts)
    .mockImplementationOnce(() => new Promise<PreloadPart[]>((resolve) => { resolveList = resolve; }))
    .mockRejectedValueOnce(new Error("读取定时稿件超时"));
  renderDialog();

  fireEvent.click(screen.getByRole("button", { name: /预装弹幕（待公开）/ }));
  expect(screen.getByRole("status").textContent).toContain("正在读取定时发布稿件");
  await act(async () => { resolveList([]); });
  expect(await screen.findByText("暂无待公开定时稿件")).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "刷新列表" }));
  expect((await screen.findByRole("alert")).textContent).toContain("读取定时稿件超时");
  expect((screen.getByRole("button", { name: "刷新列表" }) as HTMLButtonElement).disabled).toBe(false);
});

it("keeps preload-exists feedback, disables that candidate, and clears submission errors when switching modes", async () => {
  vi.mocked(listPreloadParts).mockResolvedValue(preloadEntries);
  vi.mocked(createPreloadProject).mockRejectedValue(new ApiError(409, "项目已创建", "preload_project_exists"));
  renderDialog();

  fireEvent.click(screen.getByRole("button", { name: /预装弹幕（待公开）/ }));
  fireEvent.click(await screen.findByRole("radio", { name: /定时稿件甲/ }));
  fireEvent.click(screen.getByRole("button", { name: "创建预装项目" }));
  expect((await screen.findByRole("alert")).textContent).toContain("项目已创建");
  expect((screen.getByRole("radio", { name: /定时稿件甲/ }) as HTMLInputElement).disabled).toBe(true);
  expect((screen.getByRole("button", { name: "创建预装项目" }) as HTMLButtonElement).disabled).toBe(true);

  fireEvent.click(screen.getByRole("button", { name: /已公开视频（BV 号）/ }));
  expect(screen.queryByRole("alert")).toBeNull();
});

it("calls the unauthorized handler when preload discovery expires the login", async () => {
  vi.mocked(listPreloadParts).mockRejectedValue(new ApiError(401, "登录已失效"));
  const props = renderDialog();

  fireEvent.click(screen.getByRole("button", { name: /预装弹幕（待公开）/ }));
  await waitFor(() => expect(props.onUnauthorized).toHaveBeenCalledTimes(1));
  expect(screen.queryByText("登录已失效")).toBeNull();
});

it("shows the backend login guidance when the Bilibili main account is not logged in", async () => {
  vi.mocked(listPreloadParts).mockRejectedValue(
    new ApiError(409, "请先登录 B 站主账号", "bilibili_credential_rejected"),
  );
  const props = renderDialog();

  fireEvent.click(screen.getByRole("button", { name: /预装弹幕（待公开）/ }));
  expect((await screen.findByRole("alert")).textContent).toContain("请先登录 B 站主账号");
  expect(props.onUnauthorized).not.toHaveBeenCalled();
  expect((screen.getByRole("button", { name: "刷新列表" }) as HTMLButtonElement).disabled).toBe(false);
  expect((screen.getByRole("button", { name: "创建预装项目" }) as HTMLButtonElement).disabled).toBe(true);
});

it("prevents duplicate submission and keeps the dialog open while busy", async () => {
  vi.mocked(getVideoParts).mockResolvedValue([firstPart]);
  let resolveCreate!: (project: Project) => void;
  vi.mocked(createProject).mockImplementation(() => new Promise<Project>((resolve) => { resolveCreate = resolve; }));
  const props = renderDialog();

  fireEvent.change(screen.getByLabelText("目标视频 BV 号"), { target: { value: "BV1xx411c7mD" } });
  fireEvent.click(screen.getByRole("button", { name: "读取分 P" }));
  const create = await screen.findByRole("button", { name: "创建项目" });
  await waitFor(() => expect((create as HTMLButtonElement).disabled).toBe(false));
  fireEvent.click(create);

  const dialog = screen.getByRole("dialog", { name: "新建项目" });
  const form = dialog.querySelector("form")!;
  fireEvent.click(create);
  fireEvent.submit(form);
  expect(createProject).toHaveBeenCalledTimes(1);
  expect((screen.getByRole("button", { name: "关闭新建项目弹窗" }) as HTMLButtonElement).disabled).toBe(true);
  expect((screen.getByRole("button", { name: "取消" }) as HTMLButtonElement).disabled).toBe(true);
  expect((screen.getByRole("button", { name: /已公开视频（BV 号）/ }) as HTMLButtonElement).disabled).toBe(true);
  fireEvent(dialog, new Event("cancel", { bubbles: true, cancelable: true }));
  expect((dialog as HTMLDialogElement).open).toBe(true);
  expect(props.onClose).not.toHaveBeenCalled();

  const created = makeProject();
  await act(async () => { resolveCreate(created); });
  await waitFor(() => expect(props.onCreated).toHaveBeenCalledWith(created));
  expect(props.onClose).toHaveBeenCalledTimes(1);
  expect((dialog as HTMLDialogElement).open).toBe(false);
});
