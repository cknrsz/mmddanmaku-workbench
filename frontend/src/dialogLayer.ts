const dialogOpenOrder = new WeakMap<HTMLDialogElement, number>();
const listeners = new Set<() => void>();
let nextOrder = 0;

function notify() {
  for (const listener of listeners) listener();
}

export function subscribeDialogLayer(listener: () => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

export function showModalDialog(dialog: HTMLDialogElement | null | undefined) {
  if (!dialog || dialog.open) return;
  dialog.showModal();
  dialogOpenOrder.set(dialog, ++nextOrder);
  notify();
}

export function currentWindowControlLayer(): HTMLElement | null {
  if (typeof document === "undefined") return null;
  const dialogs = Array.from(document.querySelectorAll<HTMLDialogElement>("dialog[open]"))
    .filter((dialog) => dialog.isConnected)
    .sort((left, right) => (dialogOpenOrder.get(left) ?? 0) - (dialogOpenOrder.get(right) ?? 0));
  if (dialogs.length) return dialogs[dialogs.length - 1] ?? null;
  const layers = Array.from(document.querySelectorAll<HTMLElement>("[data-window-control-layer='true']"))
    .filter((layer) => layer.isConnected);
  return layers[layers.length - 1] ?? null;
}
