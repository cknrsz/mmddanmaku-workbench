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
