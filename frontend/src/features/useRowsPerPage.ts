import { useLayoutEffect, useRef, useState } from "react";

export function fitRowsPerPage(
  height: number, preferredRowHeight: number, trailingGap: number,
  { limit = Infinity, adaptiveBottomGap, maxRowHeight = preferredRowHeight }: {
    limit?: number;
    adaptiveBottomGap?: number;
    maxRowHeight?: number;
  } = {},
) {
  const rows = Math.floor((height + trailingGap) / preferredRowHeight);
  const size = Math.min(limit, Math.max(1, rows));
  let rowHeight = preferredRowHeight;
  if (adaptiveBottomGap !== undefined && rows >= 1 && rows <= limit) {
    const expanded = (height + trailingGap - adaptiveBottomGap) / rows;
    if (expanded > rowHeight) rowHeight = Math.min(maxRowHeight, expanded);
  }
  return { size, rowHeight, preferredRowHeight };
}

// The row height includes spacing between rows. A list with no gap after the
// final row can use that space for the last card.
export function useRowsPerPage(
  rowHeightRem: number,
  { limit = Infinity, trailingGapRem = 0, adaptiveBottomGapRem, rowHeightPx, maxRowHeightPx }: {
    limit?: number;
    trailingGapRem?: number;
    adaptiveBottomGapRem?: number;
    rowHeightPx?: (rem: number) => number;
    maxRowHeightPx?: (rem: number) => number;
  } = {},
) {
  const viewport = useRef<HTMLDivElement>(null);
  const [layout, setLayout] = useState({ size: 1, rowHeight: `${rowHeightRem}rem`, preferredRowHeight: `${rowHeightRem}rem` });
  useLayoutEffect(() => {
    const element = viewport.current;
    if (!element) return;
    const measure = () => {
      const rem = parseFloat(getComputedStyle(document.documentElement).fontSize);
      const height = element.getBoundingClientRect().height;
      const preferredRowHeight = rowHeightPx ? rowHeightPx(rem) : rowHeightRem * rem;
      const formattedRowHeight = (rowHeight: number) => rowHeightPx ? `${rowHeight}px` : `${rowHeight / rem}rem`;
      const fitted = fitRowsPerPage(height, preferredRowHeight, trailingGapRem * rem, {
        limit,
        adaptiveBottomGap: adaptiveBottomGapRem === undefined ? undefined : adaptiveBottomGapRem * rem,
        maxRowHeight: maxRowHeightPx ? maxRowHeightPx(rem) : preferredRowHeight,
      });
      const next = {
        size: fitted.size,
        rowHeight: formattedRowHeight(fitted.rowHeight),
        preferredRowHeight: formattedRowHeight(fitted.preferredRowHeight),
      };
      setLayout((current) => current.size === next.size && current.rowHeight === next.rowHeight &&
        current.preferredRowHeight === next.preferredRowHeight ? current : next);
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    window.addEventListener("resize", measure);
    return () => {
      observer.disconnect();
      window.removeEventListener("resize", measure);
    };
  }, [rowHeightRem, limit, trailingGapRem, adaptiveBottomGapRem, rowHeightPx, maxRowHeightPx]);
  return { viewport, ...layout };
}
