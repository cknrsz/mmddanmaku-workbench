import { fetchWithCsrfRecovery } from "./localCsrf";

type Capture = "network" | "http" | "decode" | "sse" | "render" | "unhandled" | "resource";
type Operation = "api" | "health" | "task_events" | "workbench" | "asset" | "window";

type Diagnostic = {
  id: string;
  observed_at: number;
  capture: Capture;
  operation: Operation;
  error_type: string;
  message: string;
  stack: string;
  status?: number;
  request_id?: string;
};

const storageKey = "danmaku-diagnostics-v1";
const maxAge = 24 * 60 * 60 * 1000;
const maxBytes = 128 * 1024;
const captures: readonly Capture[] = ["network", "http", "decode", "sse", "render", "unhandled", "resource"];
const operations: readonly Operation[] = ["api", "health", "task_events", "workbench", "asset", "window"];
const sensitive = /(["']?\b(?:authorization|proxy[-_]authorization|cookie|set[-_]cookie|sessdata|bili_jct|bilicsrf|dedeuserid|buvid3|refresh_csrf|csrf(?:[-_]token)?|x[-_]csrf[-_]token|danmaku_session|x[-_]api[-_]key|(?:api|private|secret)[-_ ]?key|(?:access|id|refresh|oauth|session)[-_ ]?token|token|client[-_]secret|password|code[-_]verifier|(?:auth(?:orization)?[-_])code|state|nonce|qrcode[-_]key)\b["']?\s*[:=]\s*)[\s\S]*/gi;
const credentials = /\b(?:Bearer|Basic)\s+[^\s,;]+|\bsk-[\w-]+|\beyJ[\w-]+\.[\w-]+\.[\w-]+/gi;
const urls = /\b(?:https?|wss?):\/\/[^\s"'<>]+|(?<!\w)\/[^\s"'<>]*[?#][^\s"'<>]+/gi;

function clean(value: string, limit: number): string {
  let text = value;
  for (let i = 0; i < 2; i++) {
    // Decode even when a malformed escape occurs elsewhere in the message.
    text = text.replace(/(?:%[0-9a-f]{2})+/gi, (part) => {
      try { return decodeURIComponent(part); } catch { return part; }
    });
  }
  if (/\\(?:u[0-9a-f]{4}|x[0-9a-f]{2})/i.test(text)) return "[redacted]";
  return text.replace(urls, (url) => {
    const base = url.split(/[?#]/, 1)[0];
    return /^[a-z]+:\/\/[^/]*@/i.test(base) ? "[redacted]" : base;
  }).replace(/([?&])code=[^\s&#]+/gi, "$1code=[redacted]")
    .replace(credentials, "[redacted]").replace(sensitive, "$1[redacted]").slice(0, limit)
    .replace(/[\uD800-\uDFFF]/gu, "");
}

function frames(stack: string): string {
  // Browser stack headers and parser error messages can include response text.
  return stack.split(/\r?\n/).flatMap((line) => {
    const frame = line.match(/(?:https?|file):\/\/[^\s()]+?(?::\d+){1,2}(?=\)?$)/i)?.[0];
    if (!frame) return [];
    const source = frame.match(/\/([\w.%-]+\.(?:[cm]?js|tsx?))(?=[?:])/i)?.[1];
    const position = frame.match(/:\d+(?::\d+)?$/)?.[0];
    const name = line.match(/^\s*(?:at\s+)?([\w.$<>]{1,100})\s*(?:\(|@)/)?.[1];
    return source && position ? [`${name ? `${name} ` : ""}${source}${position}`] : [];
  }).join("\n").slice(0, 4096);
}

function summarize(error: unknown, capture: Capture) {
  const name = error instanceof Error && /^[a-z][\w.]{0,63}$/i.test(error.name) ? error.name : "Error";
  return {
    error_type: name,
    message: error instanceof Error && name !== "SyntaxError" && capture !== "decode" && capture !== "http"
      ? clean(error.message, 1024) : "",
    stack: error instanceof Error && error.stack ? frames(error.stack) : "",
  };
}

let memory: Diagnostic[] = [];
let csrf: string | undefined;
let sending = false;
let nextAttempt = 0;
let delay = 1000;

function sanitizeStored(value: unknown): Diagnostic[] {
  if (!Array.isArray(value)) return [];
  return value.slice(-50).flatMap((item) => {
    if (!item || typeof item.id !== "string" || !/^[a-f0-9-]{32,36}$/.test(item.id)
        || !Number.isSafeInteger(item.observed_at) || !captures.includes(item.capture)
        || !operations.includes(item.operation)) return [];
    return [{
      id: item.id,
      observed_at: item.observed_at,
      capture: item.capture,
      operation: item.operation,
      error_type: typeof item.error_type === "string" && /^[a-z][\w.]{0,63}$/i.test(item.error_type)
        ? item.error_type : "Error",
      message: typeof item.message === "string" ? clean(item.message, 1024) : "",
      stack: typeof item.stack === "string" ? clean(item.stack, 4096) : "",
      ...correlation(item),
    }];
  });
}

function correlation({ status, request_id }: { status?: unknown; request_id?: unknown }) {
  return {
    status: typeof status === "number" && Number.isInteger(status) && status >= 100 && status <= 599
      ? status : undefined,
    request_id: typeof request_id === "string" && /^[a-f0-9]{32}$/.test(request_id) ? request_id : undefined,
  };
}

function readQueue(): Diagnostic[] {
  let stored: Diagnostic[] = [];
  try {
    const raw = localStorage.getItem(storageKey);
    if (raw && raw.length <= maxBytes) stored = sanitizeStored(JSON.parse(raw));
  } catch { /* Private mode or storage unavailable. */ }
  return [...new Map([...stored, ...memory].map((item) => [item.id, item])).values()]
    .filter((item) => item.observed_at <= Date.now() && Date.now() - item.observed_at < maxAge)
    .sort((a, b) => a.observed_at - b.observed_at);
}

function saveQueue(entries: Diagnostic[]) {
  memory = entries.slice(-50);
  const encoder = new TextEncoder();
  while (encoder.encode(JSON.stringify(memory)).length > maxBytes) memory.shift();
  try {
    if (memory.length) localStorage.setItem(storageKey, JSON.stringify(memory));
    else localStorage.removeItem(storageKey);
  } catch { /* Memory queue remains available. */ }
}

export function report(capture: Capture, operation: Operation, error?: unknown, response?: Response) {
  try {
    if (error instanceof Error && error.name === "AbortError") return;
    const diagnostic = summarize(error, capture);
    const identifiers = correlation({
      status: response?.status,
      request_id: response?.headers?.get("X-Request-ID"),
    });
    const pending = readQueue();
    // HTTP responses with IDs already have a server-side record. Keep a single
    // matching client event to avoid polling filling the offline queue.
    const recent = pending.find((item) => Date.now() - item.observed_at < 60_000 && item.capture === capture
      && item.operation === operation && item.error_type === diagnostic.error_type
      && item.message === diagnostic.message && item.stack === diagnostic.stack && item.status === identifiers.status);
    if (recent) return;
    const id = typeof crypto.randomUUID === "function" ? crypto.randomUUID()
      : Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) => byte.toString(16).padStart(2, "0")).join("");
    saveQueue([...pending, { ...diagnostic, ...identifiers, id, capture, operation, observed_at: Date.now() }]);
  } catch { /* Diagnostics must preserve the original caller's behavior. */ }
}

export function setDiagnosticSession(token?: string) {
  csrf = token;
}

export async function flushDiagnostics() {
  if (sending || !csrf || Date.now() < nextAttempt) return;
  const token = csrf;
  const queue = readQueue();
  if (!queue.length) {
    saveQueue([]);
    return;
  }
  const batch = queue.slice(0, 5);
  sending = true;
  try {
    const response = await fetchWithCsrfRecovery((init) => fetch("/api/v1/diagnostics/browser", init), {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": token },
      body: JSON.stringify({ events: batch }),
      signal: AbortSignal.timeout(5000),
    });
    if (response.status === 401 && csrf === token) return "session_expired";
    if (response.status !== 204) throw new Error("Diagnostics delivery deferred");
    const acknowledged = new Set(batch.map((item) => item.id));
    saveQueue(readQueue().filter((item) => !acknowledged.has(item.id)));
    delay = 1000;
    nextAttempt = 0;
  } catch {
    nextAttempt = Date.now() + delay;
    delay = Math.min(delay * 2, 60_000);
  } finally {
    sending = false;
  }
}

export function installBrowserDiagnostics() {
  window.addEventListener("error", (event: Event) => {
    if (event instanceof ErrorEvent) report("unhandled", "window", event.error);
    else if (event.target instanceof HTMLElement && ["SCRIPT", "LINK", "IMG"].includes(event.target.tagName)) {
      report("resource", "asset");
    }
  }, true);
  window.addEventListener("unhandledrejection", (event) => report("unhandled", "window", event.reason));
}

export async function diagnosticFetch(operation: "api" | "health", path: string, init?: RequestInit) {
  try {
    return await fetch(path, init);
  } catch (error) {
    if (!init?.signal?.aborted || init.signal.reason?.name === "TimeoutError") report("network", operation, error);
    throw error;
  }
}

export async function diagnosticJson(operation: "api" | "health", response: Response) {
  try {
    return await response.json();
  } catch (error) {
    report("decode", operation, error, response);
    throw error;
  }
}
