import { expect, it } from "vitest";
import { fitRowsPerPage } from "../src/features/useRowsPerPage";

it("raises existing rows into leftover space while preserving the bottom gap", () => {
  const layout = fitRowsPerPage(330, 72, 6, {
    limit: 500, adaptiveBottomGap: 20, maxRowHeight: 120,
  });

  expect(layout.size).toBe(4);
  expect(layout.rowHeight).toBeCloseTo(79);
  expect(330 - (layout.size * layout.rowHeight - 6)).toBeCloseTo(20);
});

it("keeps the preferred height when the remaining space is smaller than the required gap", () => {
  const layout = fitRowsPerPage(290, 72, 6, {
    limit: 500, adaptiveBottomGap: 20, maxRowHeight: 120,
  });

  expect(layout.rowHeight).toBe(72);
  expect(layout.size).toBe(4);
});

it("caps the expanded height and leaves unrelated layouts unchanged", () => {
  expect(fitRowsPerPage(320, 72, 6, {
    limit: 500, adaptiveBottomGap: 20, maxRowHeight: 73,
  }).rowHeight).toBe(73);
  expect(fitRowsPerPage(330, 72, 6)).toEqual({ size: 4, rowHeight: 72, preferredRowHeight: 72 });
});
