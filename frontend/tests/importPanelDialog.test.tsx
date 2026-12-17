// @vitest-environment jsdom
import { act } from "react";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeAll, expect, it, vi } from "vitest";
import { confirmImport, previewImport, type ImportPreview, type ImportResult } from "../src/api/workbench";
import { IMPORT_EXAMPLES, ImportPanel } from "../src/features/ImportPanel";

vi.mock("../src/api/workbench", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../src/api/workbench")>();
  return { ...actual, previewImport: vi.fn(), confirmImport: vi.fn() };
});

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

afterEach(() => {
  cleanup();
  vi.mocked(previewImport).mockReset();
  vi.mocked(confirmImport).mockReset();
  vi.unstubAllGlobals();
  sessionStorage.clear();
  vi.useRealTimers();
});

function renderPanel() {
  const onResult = vi.fn();
  const onClose = vi.fn();
  const report = vi.fn();
  render(<ImportPanel projectId="project-1" csrf="csrf-token"
    onResult={onResult} onClose={onClose} report={report} />);
  return { onResult, onClose, report };
}

it("updates file state from selection and drag, then clears old validation on replace or remove", async () => {
  const first = new File([new Uint8Array(1536)], "first.tsv", { type: "text/tab-separated-values" });
  const second = new File([new Uint8Array(2 * 1024 * 1024)], "second.json", { type: "application/json" });
  vi.mocked(previewImport).mockResolvedValueOnce({
    token: "token-1", fingerprint: "fingerprint-1", total: 1, valid: 1, blank_count: 0, outside_count: 0,
    errors: [], sample: [], format: "tsv", encoding: "utf-8", duplicate: null, possible: [],
  }).mockRejectedValueOnce(new Error("格式有误"));
  renderPanel();

  const input = screen.getByLabelText("选择弹幕文件") as HTMLInputElement;
  const zone = screen.getByRole("button", { name: "点击选择或拖拽弹幕文件到此处" });
  fireEvent.dragOver(zone, { dataTransfer: { files: [first], dropEffect: "" } });
  expect(zone.className).toContain("border-accent-focus");
  fireEvent.dragLeave(zone, { relatedTarget: null });
  expect(zone.className).not.toContain("border-accent-focus");

  fireEvent.change(input, { target: { files: [first] } });
  const fileCard = screen.getByRole("group", { name: "已选择的文件" });
  expect(screen.getByLabelText("文件类型 TSV").textContent).toBe("TSV");
  expect(screen.getByText("first.tsv")).toBeTruthy();
  expect(screen.getByText("1.5 KiB")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "点击选择或拖拽弹幕文件到此处" })).toBeNull();

  const clickSpy = vi.spyOn(input, "click").mockImplementation(() => undefined);
  fireEvent.click(screen.getByRole("button", { name: "重新选择" }));
  expect(clickSpy).toHaveBeenCalledTimes(1);

  fireEvent.click(screen.getByRole("button", { name: "校验文件" }));
  expect(await screen.findByRole("status", { name: "校验结果" })).toBeTruthy();

  const secondTransfer = { files: [second], dropEffect: "" };
  fireEvent.dragOver(fileCard, { dataTransfer: secondTransfer });
  expect(fileCard.className).toContain("border-accent-focus");
  fireEvent.drop(fileCard, { dataTransfer: secondTransfer });
  expect(screen.queryByText("first.tsv")).toBeNull();
  expect(screen.getByText("second.json")).toBeTruthy();
  expect(screen.getByText("2 MiB")).toBeTruthy();
  expect(screen.getByLabelText("文件类型 JSON")).toBeTruthy();
  expect(screen.queryByRole("status", { name: "校验结果" })).toBeNull();
  expect(screen.getByRole("button", { name: "校验文件" })).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "校验文件" }));
  expect((await screen.findByRole("alert")).textContent).toContain("格式有误");
  fireEvent.click(screen.getByRole("button", { name: "移除" }));
  expect(screen.getByRole("button", { name: "点击选择或拖拽弹幕文件到此处" })).toBeTruthy();
  expect(screen.queryByText("格式有误")).toBeNull();
  expect(input.value).toBe("");
  expect((screen.getByRole("button", { name: "校验文件" }) as HTMLButtonElement).disabled).toBe(true);
});

it("expands field requirements, switches examples, aligns TSV by column, and copies raw TSV", async () => {
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
  renderPanel();

  const trigger = screen.getByRole("button", { name: "查看字段要求" });
  expect(trigger.getAttribute("aria-expanded")).toBe("false");
  expect(screen.queryByRole("button", { name: "TSV" })).toBeNull();
  fireEvent.click(trigger);
  expect(trigger.getAttribute("aria-expanded")).toBe("true");
  expect(screen.getByText("必填字段")).toBeTruthy();
  for (const field of ["time_ms", "text", "color", "font_size", "mode"]) {
    expect(screen.getAllByText(field).length).toBeGreaterThan(0);
  }
  expect(screen.getByText(/UTF-16（带 BOM）/)).toBeTruthy();

  const exampleRegion = screen.getByRole("region", { name: "格式示例内容" });
  const formatGroup = screen.getByRole("group", { name: "示例格式" });
  const jsonButton = within(formatGroup).getByRole("button", { name: "JSON" });
  const csvButton = within(formatGroup).getByRole("button", { name: "CSV" });
  const tsvButton = within(formatGroup).getByRole("button", { name: "TSV" });
  expect(jsonButton.getAttribute("aria-pressed")).toBe("true");
  expect(exampleRegion.querySelector("pre")?.textContent).toBe(IMPORT_EXAMPLES.json);

  fireEvent.click(csvButton);
  expect(csvButton.getAttribute("aria-pressed")).toBe("true");
  expect(jsonButton.getAttribute("aria-pressed")).toBe("false");
  expect(exampleRegion.querySelector("pre")?.textContent).toBe(IMPORT_EXAMPLES.csv);

  fireEvent.click(tsvButton);
  expect(tsvButton.getAttribute("aria-pressed")).toBe("true");
  expect(exampleRegion.querySelector("pre")).toBeNull();
  const table = within(exampleRegion).getByRole("table", { name: "TSV 示例" });
  expect(table.tagName).toBe("TABLE");
  expect(table.className).toContain("font-mono");
  expect(table.className).toContain("text-left");
  expect(within(table).getAllByRole("columnheader").map((cell) => cell.textContent))
    .toEqual(["time_ms", "text", "color", "font_size", "mode"]);
  expect(within(table).getAllByRole("cell").map((cell) => cell.textContent))
    .toEqual(["3500", "开幕雷击", "#FFFFFF", "25", "1"]);
  expect(IMPORT_EXAMPLES.tsv).toBe("time_ms\ttext\tcolor\tfont_size\tmode\n3500\t开幕雷击\t#FFFFFF\t25\t1");

  vi.useFakeTimers();
  fireEvent.click(screen.getByRole("button", { name: "复制示例" }));
  await act(async () => { await Promise.resolve(); });
  expect(writeText).toHaveBeenCalledWith(IMPORT_EXAMPLES.tsv);
  expect(screen.getByRole("button", { name: "已复制" })).toBeTruthy();
  act(() => { vi.advanceTimersByTime(1600); });
  expect(screen.getByRole("button", { name: "复制示例" })).toBeTruthy();
});

it("shows a successful preview with warnings and confirms independent possible duplicates", async () => {
  const preview: ImportPreview = {
    token: "token-1", fingerprint: "fingerprint-1", total: 3, valid: 3, blank_count: 1, outside_count: 2,
    errors: [], sample: [{ time_ms: 3500, text: "开幕雷击", color: 0xffffff, font_size: 25, mode: 1 }],
    format: "csv", encoding: "utf-8", duplicate: "旧来源.csv", possible: ["相似来源.csv"],
  };
  const result: ImportResult = {
    task: null,
    snapshot: {
      id: "snapshot-1", name: "first.csv", mode: "local",
      part: {
        kind: "file", title: "first.csv", format: "csv", source_id: "snapshot-1", duration_ms: null,
        parser_version: 1, fingerprint: "fingerprint-1", unordered_hash: "sorted-1",
      },
      range_kind: "imported", state: "complete", segment_count: 0, completed_segments: 0,
      covered_until_ms: 3500, item_count: 3, outside_count: 2,
    },
  };
  vi.mocked(previewImport).mockResolvedValue(preview);
  vi.mocked(confirmImport).mockResolvedValue(result);
  vi.stubGlobal("crypto", { randomUUID: vi.fn(() => "import-key-1") });
  const { onResult, onClose, report } = renderPanel();

  const file = new File(["time_ms,text,color,font_size,mode\n3500,开幕雷击,#FFFFFF,25,1"], "first.csv",
    { type: "text/csv" });
  fireEvent.change(screen.getByLabelText("选择弹幕文件"), { target: { files: [file] } });
  fireEvent.click(screen.getByRole("button", { name: "校验文件" }));
  const status = await screen.findByRole("status", { name: "校验结果" });
  expect(within(status).getByText("CSV")).toBeTruthy();
  expect(within(status).getByText("UTF-8")).toBeTruthy();
  expect(within(status).getByText("总条数").parentElement?.textContent).toBe("总条数3");
  expect(within(status).getByText("有效条数").parentElement?.textContent).toBe("有效条数3");
  expect(within(status).getByText("空行数").parentElement?.textContent).toBe("空行数1");
  expect(previewImport).toHaveBeenCalledWith({
    projectId: "project-1", csrf: "csrf-token", body: file, options: { filename: "first.csv" },
  });

  expect(screen.getByText("2 条超出目标片长，发送前请调整偏移或取消勾选。")).toBeTruthy();
  expect(screen.getByText("00:03.500")).toBeTruthy();
  expect(screen.getByText("25 号 · 普通滚动弹幕")).toBeTruthy();
  expect(screen.getByText("开幕雷击")).toBeTruthy();
  expect(screen.getByText(/已有相同来源「旧来源.csv」/)).toBeTruthy();
  const reuseButton = screen.getByRole("button", { name: "复用已有来源" }) as HTMLButtonElement;
  expect(reuseButton.disabled).toBe(false);

  const independent = screen.getByRole("checkbox", { name: "作为独立来源导入，可能重复发送" });
  fireEvent.click(independent);
  const confirmButton = screen.getByRole("button", { name: "确认导入" }) as HTMLButtonElement;
  expect(confirmButton.disabled).toBe(true);
  expect(screen.getByText(/与「相似来源.csv」可能重复/)).toBeTruthy();
  const accept = screen.getByRole("checkbox", { name: "确认另存并保留旧记录" });
  fireEvent.click(accept);
  expect(confirmButton.disabled).toBe(false);

  vi.mocked(confirmImport).mockImplementation(async (input, key, token, isIndependent, acceptPossible) => {
    expect(sessionStorage.getItem("danmaku:import:token-1:true:true")).toBe("import-key-1");
    expect([input, key, token, isIndependent, acceptPossible]).toEqual([
      { projectId: "project-1", csrf: "csrf-token", body: file, options: { filename: "first.csv" } },
      "import-key-1", "token-1", true, true,
    ]);
    return result;
  });
  fireEvent.click(confirmButton);
  await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
  expect(confirmImport).toHaveBeenCalledTimes(1);
  expect(sessionStorage.getItem("danmaku:import:token-1:true:true")).toBeNull();
  expect(onResult).toHaveBeenCalledWith(result);
  expect(report).toHaveBeenCalled();
});

it("shows a danger summary, scrollable paged errors, and disables confirmation", async () => {
  const errors: ImportPreview["errors"] = [
    { line: null, field: "encoding", message: "所有候选编码均不可用" },
    ...Array.from({ length: 101 }, (_, index) => ({
      line: index + 2, field: "color", message: "颜色应为 #RRGGBB 或 special",
    })),
  ];
  vi.mocked(previewImport).mockResolvedValue({
    token: "token-2", fingerprint: "fingerprint-2", total: 102, valid: 0, blank_count: 3, outside_count: 0,
    errors, sample: [], format: "csv", encoding: null, duplicate: null, possible: [],
  });
  renderPanel();

  fireEvent.change(screen.getByLabelText("选择弹幕文件"), {
    target: { files: [new File(["bad"], "broken.csv", { type: "text/csv" })] },
  });
  fireEvent.click(screen.getByRole("button", { name: "校验文件" }));
  const list = await screen.findByRole("list", { name: "错误列表" });
  expect(screen.getByText("校验未通过")).toBeTruthy();
  expect(screen.getByText(/共 102 条 · 有效 0 条 · 错误 102 条 · 空行 3 条/)).toBeTruthy();
  expect(screen.getByText("无法识别文件编码，请确认文件没有损坏。")).toBeTruthy();
  expect(within(list).getAllByRole("listitem")).toHaveLength(100);
  expect(within(list).getByText("encoding")).toBeTruthy();
  expect(within(list).getByText("第 2 行")).toBeTruthy();
  expect((screen.getByRole("button", { name: "确认导入" }) as HTMLButtonElement).disabled).toBe(true);

  const previous = screen.getByRole("button", { name: "上一页" }) as HTMLButtonElement;
  const next = screen.getByRole("button", { name: "下一页" }) as HTMLButtonElement;
  expect(previous.disabled).toBe(true);
  expect(next.disabled).toBe(false);
  fireEvent.click(next);
  expect(within(list).getAllByRole("listitem")).toHaveLength(2);
  expect(screen.getByText("错误 101–102")).toBeTruthy();
  expect(within(list).getByText("第 102 行")).toBeTruthy();
});
