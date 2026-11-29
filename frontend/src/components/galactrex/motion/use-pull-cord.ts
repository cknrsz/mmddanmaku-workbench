"use client";
/*
 * Interaction from Galactrex UI Components: Pull Cord (free component)
 * Free to use in your own and client projects. Do not resell or republish it as part of a component library or kit.
 * https://galactrex.com/ui/license/
 */
import { useRef, type MouseEvent } from "react";
import { animate, useMotionTemplate, useMotionValue, useTransform } from "motion/react";
import { useReducedMotion } from "./use-reduced-motion";

export function usePullCord({
  onPull, length, threshold, attachOffset = 0, onGesture,
}: {
  onPull: () => void;
  length: number;
  threshold: number;
  attachOffset?: number;
  onGesture?: () => void;
}) {
  const reduced = useReducedMotion();
  const x = useMotionValue(0);
  const y = useMotionValue(0);
  const pulled = useRef(false);
  const dragged = useRef(false);
  const tipX = useTransform(x, (v) => 24 + v);
  const tipY = useTransform(y, (v) => length + v - attachOffset);
  const bendX = useTransform(x, (v) => 24 + v * 0.35);
  const bendY = useTransform(y, (v) => (length + v - attachOffset) * 0.55);
  const path = useMotionTemplate`M 24 0 Q ${bendX} ${bendY} ${tipX} ${tipY}`;

  function release() {
    const spring = { type: "spring" as const, stiffness: 260, damping: reduced ? 40 : 9, mass: 0.8 };
    animate(x, 0, spring);
    animate(y, 0, spring);
  }

  function check() {
    if (!pulled.current && y.get() > threshold) {
      pulled.current = true;
      onPull();
    }
  }

  function tug() {
    pulled.current = false;
    onGesture?.();
    if (reduced) {
      onPull();
      return;
    }
    animate(y, threshold + 12, { duration: 0.12, ease: "easeIn", onComplete: () => { check(); release(); } });
  }

  const handleInteraction = {
    drag: true as const,
    dragMomentum: false,
    dragConstraints: { left: -28, right: 28, top: 0, bottom: threshold + 40 },
    dragElastic: 0.12,
    onPointerDown: () => { dragged.current = false; },
    onDragStart: () => { pulled.current = false; dragged.current = true; },
    onDragEnd: () => {
      onGesture?.();
      check();
      release();
    },
    onClick: (event: MouseEvent<HTMLButtonElement>) => {
      if (event.detail === 0 || !dragged.current) tug();
    },
  };
  return { path, x, y, handleInteraction };
}
