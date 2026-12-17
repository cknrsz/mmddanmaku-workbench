import { expect, it } from "vitest";
import {
  canSaveSnapshotMerge, reconcileSnapshotSelection, toggleSnapshotSelection,
} from "../src/snapshotSelection";

const snapshots = [
  { id: "first", range_kind: "current_segments" },
  { id: "second", range_kind: "imported" },
  { id: "combined", range_kind: "merged" },
];

it("toggles selected snapshots for preview and always keeps one", () => {
  expect(toggleSnapshotSelection(["first"], "first")).toEqual(["first"]);
  expect(toggleSnapshotSelection(["first"], "second")).toEqual(["first", "second"]);
  expect(toggleSnapshotSelection(["first", "second"], "first")).toEqual(["second"]);
});

it("drops deleted snapshots and falls back to the chosen input or first snapshot", () => {
  expect(reconcileSnapshotSelection(["gone", "second"], snapshots, "first")).toEqual(["second"]);
  expect(reconcileSnapshotSelection(["gone"], snapshots, "first")).toEqual(["first"]);
  expect(reconcileSnapshotSelection(["gone"], snapshots)).toEqual(["first"]);
});

it("allows saving a merge only for two unmerged snapshots", () => {
  expect(canSaveSnapshotMerge(["first"], snapshots)).toBe(false);
  expect(canSaveSnapshotMerge(["first", "second"], snapshots)).toBe(true);
  expect(canSaveSnapshotMerge(["first", "combined"], snapshots)).toBe(false);
});
