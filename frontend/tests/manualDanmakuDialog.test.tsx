// @vitest-environment jsdom
import { act } from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeAll, expect, it, vi } from "vitest";
import { ManualDanmakuDialog } from "../src/features/ManualDanmakuDialog";

beforeAll(() => {
  (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  Object.defineProperty(HTMLDialogElement.prototype, "showModal", {
    configurable: true,
    value(this: HTMLDialogElement) { this.setAttribute("open", ""); },
  });
  Object.defineProperty(HTMLDialogElement.prototype, "close", {
    configurable: true,
    value(this: HTMLDialogElement) { this.removeAttribute("open"); },
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("keeps rapid text and color edits when an event is followed by another pending update", () => {
  render(<ManualDanmakuDialog projectId="project-1" csrf="csrf-token"
    onResult={() => {}} onClose={() => {}} report={() => {}} />);
  const text = screen.getByPlaceholderText("输入最多 100 个字符") as HTMLTextAreaElement;
  const color = screen.getByLabelText("颜色值") as HTMLInputElement;

  expect(() => act(() => {
    fireEvent.change(text, { target: { value: "弹" } });
    fireEvent.change(text, { target: { value: "弹幕" } });
    fireEvent.change(color, { target: { value: "#fe" } });
    fireEvent.change(color, { target: { value: "#fe0302" } });
  })).not.toThrow();

  expect(text.value).toBe("弹幕");
  expect(color.value).toBe("#FE0302");
});
