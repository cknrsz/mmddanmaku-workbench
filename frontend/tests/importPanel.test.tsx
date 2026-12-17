import { renderToStaticMarkup } from "react-dom/server";
import { expect, it } from "vitest";
import { ImportPanel } from "../src/features/ImportPanel";
import { ManualDanmakuDialog } from "../src/features/ManualDanmakuDialog";
import { codePointLength, parseManualTimeCode, removeDraft, upsertDraft, validText } from "../src/features/manualDanmaku";
import { InputPanel, sourceDescription } from "../src/features/InputPanel";
import { QuestionProvider } from "../src/components/QuestionDialog";
import { SendPreviewRow } from "../src/features/SendPreview";

it("opens file import as a modal with only automatic format and encoding choices", () => {
  const html = renderToStaticMarkup(<ImportPanel projectId="p" csrf="csrf"
    onResult={() => {}} onClose={() => {}} report={() => {}} />);
  expect(html).toContain("<dialog");
  expect(html).toContain("fixed inset-0 m-auto");
  expect(html).toContain("max-w-2xl");
  expect(html).toContain('accept=".csv,.tsv,.json"');
  expect(html).toContain("点击选择或拖拽弹幕文件到此处");
  expect(html).toContain("支持 CSV、TSV、JSON · 最多 10 MiB / 50,000 条");
  expect(html).toContain("查看字段要求");
  expect(html).toContain('aria-label="关闭导入弹窗"');
  expect(html).toContain("取消");
  expect(html).toContain("校验文件");
  expect(html).toContain("time_ms");
  expect(html).not.toContain("<details");
  expect(html).not.toContain("<summary");
  expect(html).not.toContain(">关闭</button>");
  expect(html).not.toContain("带时间文本");
  expect(html).not.toContain("<select");
  expect(html).not.toContain("默认颜色");
  expect(html).not.toContain("JSON v1");
});

it("provides a manual danmaku workbench with bounded text and sendable appearance choices", () => {
  const html = renderToStaticMarkup(<ManualDanmakuDialog projectId="p" csrf="csrf"
    onResult={() => {}} onClose={() => {}} report={() => {}} />);
  expect(html).toContain("<dialog");
  expect(html).toContain("fixed inset-0 m-auto");
  expect(html).toContain("max-w-4xl");
  expect(html).toContain("max-h-[90vh]");
  expect(html).toContain("md:grid-cols-2");
  expect(html).not.toContain("45fr");
  expect(html).toContain('rows="2"');
  expect(html).not.toContain("md:overflow-y-auto");
  expect(html).toContain("手动添加弹幕");
  expect(html).toContain("0 / 100");
  expect(html).toContain("添加到预览队列");
  expect(html).toContain('placeholder="000203165"');
  expect(html).toContain("00:00:00.000");
  expect(html).toContain("小 · 18");
  expect(html).toContain("标准 · 25");
  expect(html).toContain(">滚动</button>");
  expect(html).toContain(">顶部</button>");
  expect(html).toContain(">底部</button>");
  expect(html).toContain("待添加预览");
  expect(html).toContain("共 0 条");
  expect(html).not.toContain("00:02:03.165");
  expect(html).toContain("输入后按");
  expect(html).toContain("快速添加");
  expect(html).toContain("whitespace-nowrap");
  expect(html).toContain("Ctrl / ⌘ + Enter");
  expect(html).toContain("创建快照");
  expect(html).not.toContain(">关闭</button>");
  expect(html).not.toContain("<select");
});

it("validates manual text, converts time, and edits the draft list", () => {
  expect(codePointLength("中A1，")).toBe(4);
  expect(validText("字".repeat(100))).toBe(true);
  expect(validText("字".repeat(101))).toBe(false);
  expect(validText("第一行\n第二行")).toBe(false);
  expect(parseManualTimeCode("000203165")).toMatchObject({ ok: true, timeMs: 123_165, formatted: "00:02:03.165" });
  expect(parseManualTimeCode("006000000")).toMatchObject({ ok: false, error: "分钟须小于 60" });
  const first = { id: "a", time_ms: 1000, text: "一", color: "#FFFFFF", font_size: 25, mode: 1 };
  const second = { id: "b", time_ms: 2000, text: "二", color: "#FFFFFF", font_size: 25, mode: 1 };
  const added = upsertDraft(upsertDraft([], first), second);
  expect(added.map((item) => item.id)).toEqual(["a", "b"]);
  expect(upsertDraft(added, { ...first, text: "改" }, "a").map((item) => item.text)).toEqual(["改", "二"]);
  expect(removeDraft(added, "a").map((item) => item.id)).toEqual(["b"]);
});

it("shows retained member names and the source of a preview item", () => {
  expect(sourceDescription({ id: "m", name: "合并", mode: "bilibili", part: { cid: "1", duration_ms: null },
    segment_count: 0, completed_segments: 0, state: "complete", covered_until_ms: 0, item_count: 2,
    range_kind: "merged", member_names: { a: "01 文件", b: "02 粘贴" } }))
    .toContain("01 文件、02 粘贴");
  expect(sourceDescription({ id: "manual", name: "01 手动添加弹幕", mode: "local",
    part: { kind: "manual", title: "手动添加弹幕", source_id: "manual", duration_ms: null },
    segment_count: 0, completed_segments: 0, state: "complete", covered_until_ms: 0, item_count: 1,
    range_kind: "imported" })).toContain("手动添加");
  expect(renderToStaticMarkup(<SendPreviewRow item={{ item_id: "a", source_name: "01 文件", time_ms: 10,
    text: "弹幕", font_size: 25, color_rgb: 0xffffff, mode: 1, checkbox_type: 0, effect_differences: [],
    level_skip: false }} />)).toContain("01 文件");
});

it("keeps video fetching visible and hides completed download history", () => {
  const snapshot = { id: "s", name: "01 手动添加弹幕", mode: "local" as const,
    part: { kind: "manual" as const, title: "手动添加弹幕", source_id: "s", duration_ms: null },
    range_kind: "imported" as const, state: "complete" as const, segment_count: 0, completed_segments: 0,
    covered_until_ms: 1000, item_count: 1 };
  const html = renderToStaticMarkup(<QuestionProvider><InputPanel
    project={{ id: "p", creation_order: 1, name: "项目", target_bvid: "BV1AL1mzqEgi", target_page: 1,
      completed: false, send_needs_review: false, send_partial_failure: false,
      activity: { stage: "download", running: false, active: false }, send_queue: null }}
    csrf="csrf" snapshots={[snapshot]} selectedId="s" downloads={[]} importSources={[snapshot]} imports={[]} moreImports={null}
    moreAttention={null} onDownload={async () => undefined} onMerged={() => {}} onResume={async () => {}}
    onUnauthorized={() => {}} onTask={() => {}} onDeleted={() => {}} reload={async () => {}} />
  </QuestionProvider>);
  expect(html).toContain("导入文件");
  expect(html).toContain("手动添加弹幕");
  expect(html).toContain("拉取弹幕");
  expect(html).toContain("快照另存为");
  expect(html).not.toContain("下载记录");
  expect(html).not.toContain(">视频获取</button>");
  expect(html).toContain("workflow-panel flex h-full min-h-full flex-col");
  expect(html).not.toContain("max-h-[23rem]");
  expect(html).toContain("snapshot-table-area min-h-0 flex-1");
  expect(html).toContain("max-h-full overflow-auto overscroll-contain rounded-lg border border-line");
});
