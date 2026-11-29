export function formatDuration(milliseconds: number) {
  const sign = milliseconds < 0 ? "-" : "";
  const absoluteMs = Math.abs(milliseconds);
  const minutes = Math.floor(absoluteMs / 60_000);
  const seconds = Math.floor(absoluteMs % 60_000 / 1000);
  const remainderMs = absoluteMs % 1000;
  return `${sign}${String(minutes).padStart(2, "0")}:${String(seconds).padStart(2, "0")}.${String(remainderMs).padStart(3, "0")}`;
}

export function formatDurationSeconds(milliseconds: number) {
  const seconds = Math.ceil(milliseconds / 1000);
  return `${Math.floor(seconds / 60)}分${seconds % 60}秒`;
}
