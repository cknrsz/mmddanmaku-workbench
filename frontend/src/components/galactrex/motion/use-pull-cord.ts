"use client";
/*
 * Interaction from Galactrex UI Components: Pull Cord (free component)
 * Free to use in your own and client projects. Do not resell or republish it as part of a component library or kit.
 * https://galactrex.com/ui/license/
 */
import { useRef, type MouseEvent } from "react";
import { animate, useMotionTemplate, useMotionValue, useTransform } from "motion/react";
import { useReducedMotion } from "./use-reduced-motion";

// Keep the rope flush with its mount while leaving the rest of the viewport unclipped.
export const PULL_CORD_TOP_CLIP = "inset(0 -100vmax -100vmax -100vmax)";

export function pullCordGeometry({
  length, threshold, attachOffset = 0, scale = 1,
}: {
  length: number; threshold: number; attachOffset?: number; scale?: number;
}) {
  return {
    center: 24 * scale,
    length: length * scale,
    threshold: threshold * scale,
    attachOffset: attachOffset * scale,
    dragLeft: -28 * scale,
    dragRight: 28 * scale,
    dragBottom: (threshold + 40) * scale,
    tugDistance: (threshold + 12) * scale,
  };
}

export function usePullCord({
  onPull, length, threshold, attachOffset = 0, onGesture, scale = 1,
}: {
  onPull: () => void;
  length: number;
  threshold: number;
  attachOffset?: number;
  onGesture?: () => void;
  scale?: number;
}) {
  const reduced = useReducedMotion();
  const x = useMotionValue(0);
  const y = useMotionValue(0);
  const pulled = useRef(false);
  const dragged = useRef(false);
  const geometry = pullCordGeometry({ length, threshold, attachOffset, scale });
  const {
    center, length: scaledLength, threshold: scaledThreshold,
    attachOffset: scaledAttachOffset, dragLeft, dragRight, dragBottom, tugDistance,
  } = geometry;
  const tipX = useTransform(x, (v) => center + v);
  const tipY = useTransform(y, (v) => scaledLength + v - scaledAttachOffset);
  const bendX = useTransform(x, (v) => center + v * 0.35);
  const bendY = useTransform(y, (v) => (scaledLength + v - scaledAttachOffset) * 0.55);
  const path = useMotionTemplate`M ${center} 0 Q ${bendX} ${bendY} ${tipX} ${tipY}`;

  function release() {
    const spring = { type: "spring" as const, stiffness: 260, damping: reduced ? 40 : 9, mass: 0.8 };
    animate(x, 0, spring);
    animate(y, 0, spring);
  }

  function check() {
    if (!pulled.current && y.get() > scaledThreshold) {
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
    animate(y, tugDistance, { duration: 0.12, ease: "easeIn", onComplete: () => { check(); release(); } });
  }

  const handleInteraction = {
    drag: true as const,
    dragMomentum: false,
    dragConstraints: { left: dragLeft, right: dragRight, top: 0, bottom: dragBottom },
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
