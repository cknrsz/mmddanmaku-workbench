import { activeAdvancedFilterCount, timeValue, ExtraFilters, LocalTools } from "../src/features/ReviewTools";
import { renderToStaticMarkup } from "react-dom/server";
import { expect, it } from "vitest";
import type { ReviewCue, ReviewRow } from "../src/api/workbench";
import { ReviewCategoryOptions, ReviewDetails, reviewPageItems } from "../src/features/ReviewPanel";

const nearby: ReviewCue = {
  id: "zh:c1", start_ms: 1000, end_ms: 2000, plaintext: "同期合成字幕", style: "", line: 1, order: 1,
};
const row: ReviewRow = {
  item_id: "synthetic", offset_ms: 0, text_edited: false, time_ms: 1100, text: "合成弹幕",
  color_rgb: null, font_size: 25, mode: 1, checkbox_type: 0, selected: false, selection_source: "suggestion",
  classification: { id: "synthetic", category: "other", reason: null, cue_ids: ["zh:old"], diagnostic: "needs_review" },
  nearby_cues: [nearby], evidence_cues: [],
};

it("shows the manual review category between translation and other only when available", () => {
  const render = (hasNeedsReview: boolean) =>
    renderToStaticMarkup(<select><ReviewCategoryOptions hasNeedsReview={hasNeedsReview} /></select>);
  expect(render(true)).toMatch(/全部.*翻译.*value="needs_review">待人工核对.*其他/);
  expect(render(false)).toMatch(/全部.*翻译.*其他/);
  expect(render(false)).not.toContain("needs_review");

  const genericMarkup = renderToStaticMarkup(<select><ReviewCategoryOptions hasNeedsReview={true} genericFilter={true} /></select>);
  expect(genericMarkup).toMatch(/全部.*value="keep">保留.*value="exclude">排除.*value="review">待人工核对/);
});

it("shows generic filter decision labels without missing subtitle cue warnings", () => {
  const genericRow: ReviewRow = {
    ...row,
    classification: {
      id: "synthetic", category: null, reason: "含义模糊", cue_ids: [], diagnostic: "needs_review",
      result_kind: "generic_filter", protocol_version: 1, decision: "review",
    },
    evidence_cues: [],
  };
  const markup = renderToStaticMarkup(<ReviewDetails row={genericRow} analysisSkipped={false} />);
  expect(markup).toContain("待人工核对");
  expect(markup).toContain("含义模糊");
  expect(markup).not.toContain("缺少字幕依据");
});

it("shows missing classification evidence even when nearby subtitles and an unresolved reference exist", () => {
  const markup = renderToStaticMarkup(<ReviewDetails row={row} analysisSkipped={false} />);
  expect(markup).toContain("待人工核对 · 缺少字幕依据");
  expect(markup).toMatch(/同期字幕.*同期合成字幕.*分类依据字幕.*没有可定位的分类依据字幕/);
});

it("shows resolved evidence for a review item", () => {
  const evidence = { ...nearby, id: "zh:c2", plaintext: "被引用的合成字幕" };
  const withEvidence = { ...row, evidence_cues: [evidence] };
  const markup = renderToStaticMarkup(<ReviewDetails row={withEvidence} analysisSkipped={false} />);
  expect(markup).toContain("待人工核对");
  expect(markup).toMatch(/分类依据字幕.*被引用的合成字幕/);
  expect(markup).not.toContain("缺少字幕依据");
});

it("keeps the ordinary empty evidence label for a classified item without a diagnostic", () => {
  const ordinary: ReviewRow = {
    ...row,
    classification: { id: "synthetic", category: "other", reason: null, cue_ids: [], diagnostic: null },
  };
  const markup = renderToStaticMarkup(<ReviewDetails row={ordinary} analysisSkipped={false} />);
  expect(markup).toContain("没有引用字幕");
  expect(markup).not.toContain("待人工核对");
});

it("paginates review rows in exact groups of 100 and clamps out of range pages", () => {
  const items = Array.from({ length: 201 }, (_, index) => index);
  expect(reviewPageItems(items, 1).items).toEqual(items.slice(0, 100));
  expect(reviewPageItems(items, 2).items).toEqual(items.slice(100, 200));
  expect(reviewPageItems(items, 3).items).toEqual([200]);
  expect(reviewPageItems(items, 99)).toMatchObject({ items: [200], currentPage: 3, totalPages: 3 });
  expect(reviewPageItems(items.slice(0, 100), 2)).toMatchObject({ items: items.slice(0, 100), currentPage: 1, totalPages: 1 });
});


it("shows local tools without a model and keeps manual changes protected by default", () => {
  const props = { id: "project", version: { run_id: "run" },
    csrf: "mock", busy: false, perform: async () => {} };
  const markup = renderToStaticMarkup(<>
    <ExtraFilters sources={["合成来源"]} rows={[row]} busy={false} filter={() => {}} />
    <LocalTools {...props} filters={{}} reload={() => {}} onDerived={() => {}} />
  </>);
  expect(markup).toContain("合成来源");
  expect(markup).toContain("高级筛选");
  expect(markup).toContain("checked");
  expect(markup).toContain("导出弹幕");
  expect(markup).toContain("批量替换");
  expect(markup).toContain("弹幕去重");
  expect(markup).not.toContain("导出格式");
  expect(markup).toContain("另存为新快照");
  expect(markup).toContain("重置选择");
  expect(markup).toContain('role="separator"');
  expect(markup).toContain('role="menu"');
});

it("counts only active advanced filter conditions", () => {
  expect(activeAdvancedFilterCount({})).toBe(0);
  expect(activeAdvancedFilterCount({ q: "弹幕", category: "other", selected: true, decision: "keep" })).toBe(0);
  expect(activeAdvancedFilterCount({
    sources: [], colors: [0xffffff], start_ms: 0, end_ms: 5000, font_size: 18, match_none: true,
  })).toBe(6);
});

it("converts optional hour, minute and fractional second fields", () => {
  expect(timeValue("", "", "")).toBeUndefined();
  expect(timeValue("1", "2", "3.005")).toBe(3723005);
  expect(timeValue("", "", "4")).toBe(4000);
});

it("shows actual colors on contrasting backgrounds in the review filter", () => {
  const rows = [0, 0xffff00, null].map(color_rgb => ({ ...row, color_rgb }));
  const html = renderToStaticMarkup(<ExtraFilters sources={[]} rows={rows} filter={() => {}} busy={false} />);
  expect(html).toContain('color:#000000;background-color:#f1f5f9">■ #000000');
  expect(html).toContain('color:#ffff00;background-color:#1e293b">■ #FFFF00');
  expect(html).toContain("特殊颜色");
  const groups = html.split('role="group"').slice(1).map(group => group.split("</div>")[0]);
  expect(groups).toHaveLength(2);
  for (const group of groups) {
    expect(group).toContain("全选");
    const boxes = group.match(/<input[^>]+>/g) ?? [];
    expect(boxes.length).toBeGreaterThan(1);
    expect(boxes.every(box => box.includes('checked=""'))).toBe(true);
  }
});
