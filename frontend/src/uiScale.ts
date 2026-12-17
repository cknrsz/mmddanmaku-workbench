import { useEffect, useState } from "react";

export const DESIGN_REM_PX = 16;

export function rootRemPx() {
  if (typeof document === "undefined") return DESIGN_REM_PX;
  return parseFloat(getComputedStyle(document.documentElement).fontSize) || DESIGN_REM_PX;
}

export function useUiScale() {
  const [rem, setRem] = useState(rootRemPx);
  useEffect(() => {
    const update = () => setRem(rootRemPx());
    update();
    window.addEventListener("resize", update);
    window.visualViewport?.addEventListener("resize", update);
    return () => {
      window.removeEventListener("resize", update);
      window.visualViewport?.removeEventListener("resize", update);
    };
  }, []);
  return rem / DESIGN_REM_PX;
}
