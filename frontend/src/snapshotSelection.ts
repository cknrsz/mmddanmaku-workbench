type SnapshotIdentity = { id: string };

export function toggleSnapshotSelection(current: string[], id: string): string[] {
  if (current.includes(id)) return current.length === 1 ? current : current.filter((item) => item !== id);
  return [...current, id];
}

export function reconcileSnapshotSelection(
  current: string[], snapshots: SnapshotIdentity[], fallbackId?: string,
): string[] {
  const available = new Set(snapshots.map((snapshot) => snapshot.id));
  const retained = current.filter((id) => available.has(id));
  if (retained.length) return retained;
  if (fallbackId && available.has(fallbackId)) return [fallbackId];
  return snapshots.length ? [snapshots[0].id] : [];
}

export function canSaveSnapshotMerge(current: string[], snapshots: Array<SnapshotIdentity & { range_kind: string }>) {
  const chosen = snapshots.filter((snapshot) => current.includes(snapshot.id));
  return chosen.length >= 2 && chosen.every((snapshot) => snapshot.range_kind !== "merged");
}
