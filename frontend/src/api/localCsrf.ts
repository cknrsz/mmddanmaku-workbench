type TokenListener = (token: string) => void;

let currentToken: string | undefined;
let onRecovered: TokenListener | undefined;
let pending: Promise<string | undefined> | undefined;

export function setCsrfSession(token?: string, listener?: TokenListener) {
  currentToken = token;
  onRecovered = listener;
  pending = undefined;
}

async function readCurrentToken(): Promise<string | undefined> {
  try {
    const response = await fetch("/api/v1/session", { signal: AbortSignal.timeout(3000) });
    if (!response.ok) return;
    const session = await response.json();
    if (typeof session?.csrf_token === "string" && session.csrf_token) return session.csrf_token;
  } catch {
    // The caller can still surface the original rejection.
  }
}

function recoverToken(rejected: string) {
  if (pending) return pending;
  if (currentToken !== rejected) return currentToken;

  const recovery = readCurrentToken().then((token) => {
    if (pending !== recovery || !token || token === rejected) return;
    currentToken = token;
    onRecovered?.(token);
    return token;
  }).finally(() => {
    if (pending === recovery) pending = undefined;
  });
  pending = recovery;
  return recovery;
}

export async function fetchWithCsrfRecovery(
  issue: (init?: RequestInit) => Promise<Response>, init?: RequestInit,
): Promise<Response> {
  const response = await issue(init);
  if (response.status !== 403 || !init?.method || /^(GET|HEAD|OPTIONS)$/i.test(init.method)) return response;

  const headers = new Headers(init.headers);
  const rejected = headers.get("X-CSRF-Token");
  if (!rejected || !currentToken) return response;
  const body = await response.clone().json().catch(() => undefined);
  if (body?.error?.code !== "csrf_rejected") return response;

  init.signal?.throwIfAborted();
  const token = await recoverToken(rejected);
  init.signal?.throwIfAborted();
  if (!token || (init.body != null && typeof init.body !== "string" && !(init.body instanceof Blob))) return response;

  headers.set("X-CSRF-Token", token);
  return issue({ ...init, headers });
}
