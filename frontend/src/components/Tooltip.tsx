import { ReactNode, useId, useState } from "react";
import { createPortal } from "react-dom";
import { rootRemPx } from "../uiScale";

export function Tooltip({ text, children }: { text: string; children: ReactNode }) {
  const id = useId();
  const [position, setPosition] = useState<{ left: number; top: number }>();
  function show(element: HTMLElement) {
    const rect = element.getBoundingClientRect();
    const rem = rootRemPx();
    const width = Math.min(18.75 * rem, window.innerWidth - rem);
    setPosition({
      left: Math.min(rect.left, window.innerWidth - width - 0.5 * rem),
      top: rect.bottom + 0.375 * rem,
    });
  }
  return <span className="inline-block" aria-describedby={position ? id : undefined}
    onMouseEnter={(event) => show(event.currentTarget)} onMouseLeave={() => setPosition(undefined)}
    onFocus={(event) => show(event.currentTarget)} onBlur={(event) => {
      if (!event.currentTarget.contains(event.relatedTarget)) setPosition(undefined);
    }}>
    {children}
    {position && createPortal(<span id={id} role="tooltip" style={{ position: "fixed", left: position.left, top: position.top, zIndex: 1000 }}
      className="max-w-[min(18.75rem,calc(100vw_-_1rem))] rounded border border-slate-300 bg-white px-2 py-1 text-left text-xs font-normal text-slate-900 shadow-md">
      {text}
    </span>, document.body)}
  </span>;
}
