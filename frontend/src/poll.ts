export function poll(refresh: (signal: AbortSignal) => Promise<void>, interval: number) {
  const controller = new AbortController();
  const { signal } = controller;
  let timer: number | undefined;

  async function run() {
    await refresh(signal);
    if (!signal.aborted) timer = window.setTimeout(run, interval);
  }

  void run();
  return () => {
    controller.abort();
    window.clearTimeout(timer);
  };
}
