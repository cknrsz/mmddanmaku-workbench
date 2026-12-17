import { PreloadPart } from "../api/workbench";

export function preloadPartKey(entry: PreloadPart) {
  return `${entry.part.bvid}:${entry.part.page}`;
}

export function formatPreloadPublishAt(timestamp: number) {
  return new Date(timestamp * 1000).toLocaleString("zh-CN");
}

export function PreloadPicker({ entries, selected, disabled, onSelect }: {
  entries: PreloadPart[];
  selected?: string;
  disabled: boolean;
  onSelect: (key: string) => void;
}) {
  return <div role="radiogroup" aria-label="待公开稿件"
    className="max-h-72 space-y-2 overflow-y-auto overscroll-contain pr-1">
    {entries.map((entry) => {
      const key = preloadPartKey(entry);
      const checked = selected === key;
      const unavailable = entry.already_created;
      return <label key={key} className={`flex items-start gap-3 rounded-lg border p-3 transition-colors ${checked
        ? "border-accent-line bg-accent-tint"
        : "border-line bg-canvas hover:bg-panel-muted"} ${unavailable ? "cursor-not-allowed opacity-60" : "cursor-pointer"}`}>
        <input type="radio" name="preload-part" className="mt-1 shrink-0" checked={checked}
          disabled={disabled || unavailable} onChange={() => onSelect(key)} />
        <span className="min-w-0 flex-1 break-words">
          <span className="flex flex-wrap items-center gap-2">
            <span className={`font-semibold ${checked ? "text-accent-strong" : "text-ink"}`}>
              {entry.part.video_title || entry.part.bvid}
            </span>
            {unavailable && <span className="rounded border border-line bg-panel-muted px-1.5 py-0.5 text-xs text-ink-muted">
              项目已创建
            </span>}
          </span>
          <span className="mt-1 block text-xs leading-5 text-ink-muted">
            <span className="font-mono">{entry.part.bvid}</span>
            {" · "}P{entry.part.page} {entry.part.title}
          </span>
          <span className="mt-1.5 inline-flex rounded border border-warning-line bg-warning-tint px-2 py-0.5 text-xs text-warning">
            预计公开：{formatPreloadPublishAt(entry.publish_at)}
          </span>
        </span>
      </label>;
    })}
  </div>;
}
