// @vitest-environment jsdom
import { act } from "react";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeAll, expect, it, vi } from "vitest";
import { showModalDialog } from "../src/dialogLayer";
import { WorkbenchTopBar, type WorkbenchTopBarProps } from "../src/features/WorkbenchTopBar";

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
  document.querySelectorAll("dialog, [data-window-control-layer='true']").forEach((element) => element.remove());
  vi.restoreAllMocks();
});

const topBarProps: WorkbenchTopBarProps = {
  session: true,
  interruptedSends: 0,
  resumingSends: false,
  onResumeSends: () => undefined,
  onOpenPresets: () => undefined,
  onOpenSettings: () => undefined,
  onLogin: () => undefined,
  onLogout: () => undefined,
  darkTheme: false,
  activeYukkuri: null,
  yukkuriAvatarWidth: 58.8,
  onToggleTheme: () => undefined,
  windowMaximized: false,
  onMinimize: () => undefined,
  onToggleMaximize: () => undefined,
  onBeginDrag: () => undefined,
  onClose: () => undefined,
};

it("keeps the desktop window controls interactive in the topmost dialog or custom overlay", async () => {
  const onMinimize = vi.fn();
  const onToggleMaximize = vi.fn();
  const onClose = vi.fn();
  render(<WorkbenchTopBar {...topBarProps}
    onMinimize={onMinimize} onToggleMaximize={onToggleMaximize} onClose={onClose} />);
  const controls = () => screen.getByRole("group", { name: "窗口控制" });
  const slot = controls().closest('[data-window-controls-slot="true"]');
  expect(slot).not.toBeNull();

  const dialog = document.createElement("dialog");
  await act(async () => {
    document.body.appendChild(dialog);
    showModalDialog(dialog);
    await Promise.resolve();
  });
  await waitFor(() => expect(controls().parentElement).toBe(dialog));
  expect(controls().getAttribute("data-window-controls-floating")).toBe("true");
  expect(controls().className).toContain("fixed");
  expect(controls().className).toContain("h-[44px]");
  expect(controls().className).toContain("right-px top-px");

  fireEvent.click(screen.getByRole("button", { name: "最小化" }));
  fireEvent.click(screen.getByRole("button", { name: "最大化" }));
  fireEvent.click(screen.getByRole("button", { name: "关闭" }));
  expect(onMinimize).toHaveBeenCalledOnce();
  expect(onToggleMaximize).toHaveBeenCalledOnce();
  expect(onClose).toHaveBeenCalledOnce();

  const nested = document.createElement("dialog");
  await act(async () => {
    document.body.appendChild(nested);
    showModalDialog(nested);
    await Promise.resolve();
  });
  await waitFor(() => expect(controls().parentElement).toBe(nested));
  act(() => nested.close());
  await waitFor(() => expect(controls().parentElement).toBe(dialog));
  act(() => dialog.close());
  await waitFor(() => expect(slot?.contains(controls())).toBe(true));

  const overlay = document.createElement("div");
  overlay.dataset.windowControlLayer = "true";
  await act(async () => {
    document.body.appendChild(overlay);
    await Promise.resolve();
  });
  await waitFor(() => expect(controls().parentElement).toBe(overlay));
  act(() => overlay.remove());
  await waitFor(() => expect(slot?.contains(controls())).toBe(true));
});
