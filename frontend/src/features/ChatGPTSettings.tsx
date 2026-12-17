import { useEffect, useRef, useState } from "react";
import {
  acknowledgeChatGPT, ApiError, cancelChatGPTLogin, CHATGPT_USAGE_URL, ChatGPTCatalog, ChatGPTEffort,
  ChatGPTStatus, getChatGPTModels, getChatGPTStatus, logoutChatGPT, refreshChatGPTModels,
  selectChatGPTAccount, startChatGPTLogin,
} from "../api/workbench";
import { defaultChatGPTEffort, SettingsDraft } from "./settingsDraft";

const mark = new URL("../assets/chatgpt-button-white-21.svg", import.meta.url).href;

const effortLabels: Record<Exclude<ChatGPTEffort, "none">, string> = {
  minimal: "最低", low: "低", medium: "中", high: "高", xhigh: "很高", max: "最高",
};

type ChatGPTDraft = SettingsDraft["llm"]["chatGPT"];

function withClockHint(message: string) {
  return message === "无法验证 ChatGPT 账户身份" ? `${message}（请校准系统时间）` : message;
}

export function ChatGPTSettings({ csrf, value, onChange, onUnauthorized, onConnectionChanged }: {
  csrf: string;
  value: ChatGPTDraft;
  onChange: (value: ChatGPTDraft) => void;
  onUnauthorized: () => void;
  onConnectionChanged: () => void;
}) {
  const [status, setStatus] = useState<ChatGPTStatus>();
  const [catalog, setCatalog] = useState<ChatGPTCatalog>();
  const [busy, setBusy] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [readError, setReadError] = useState("");
  const [actionError, setActionError] = useState("");
  const [notice, setNotice] = useState("");
  const lastStatus = useRef<ChatGPTStatus>();
  const shouldRefresh = useRef(true);

  function report(error: unknown, setError: (message: string) => void) {
    if (error instanceof ApiError && error.status === 401) onUnauthorized();
    else setError(withClockHint(error instanceof Error ? error.message : "ChatGPT 请求失败"));
  }

  function acceptStatus(next: ChatGPTStatus) {
    const previous = lastStatus.current;
    if ((!previous && next.active_account) || (previous?.login === "pending" && next.login === "succeeded") || (
      previous && JSON.stringify(previous.accounts) !== JSON.stringify(next.accounts)
    )) onConnectionChanged();
    lastStatus.current = next;
    setStatus(next);
  }

  useEffect(() => {
    if (busy) return;
    const controller = new AbortController();
    const { signal } = controller;
    let poll: ReturnType<typeof setTimeout>;

    async function read() {
      try {
        const next = await getChatGPTStatus(signal);
        if (signal.aborted) return;
        acceptStatus(next);
        const sharing = next.accounts.find((account) => account.id === next.active_account)?.sharing;
        const reload = shouldRefresh.current && sharing;
        shouldRefresh.current = false;
        const models = reload ? await refreshChatGPTModels(csrf, signal) : await getChatGPTModels(signal);
        if (signal.aborted) return;
        setCatalog(models);
        setReadError("");
        if (next.login === "pending" || models.state === "loading" || next.active_account !== models.account_id) {
          poll = setTimeout(() => void read(), 750);
        } else if (next.active_account) {
          poll = setTimeout(() => void read(), 4000);
        }
      } catch (error) {
        if (!signal.aborted) {
          report(error, setReadError);
          if (!(error instanceof ApiError && error.status === 401)) poll = setTimeout(() => void read(), 4000);
        }
      }
    }

    void read();
    return () => { controller.abort(); clearTimeout(poll); };
  }, [busy, csrf, onConnectionChanged, onUnauthorized, refresh]);

  async function action(run: () => Promise<ChatGPTStatus>) {
    setActionError("");
    setNotice("");
    setBusy(true);
    try {
      acceptStatus(await run());
    } catch (error) {
      report(error, setActionError);
    } finally {
      setBusy(false);
    }
  }

  function retry() {
    setReadError("");
    setActionError("");
    shouldRefresh.current = true;
    setRefresh((value) => value + 1);
  }

  const active = status?.accounts.find((account) => account.id === status.active_account);
  const pending = status?.login === "pending";
  const error = actionError || readError;
  const currentCatalog = catalog?.account_id === active?.id ? catalog : undefined;
  const models = currentCatalog?.models ?? [];
  const model = value.accountId === active?.id ? models.find((entry) => entry.slug === value.model) : undefined;
  const hasEfforts = !!model?.efforts.some((effort) => effort !== "none");
  const canDisable = model?.efforts.includes("none") ?? false;
  const enabled = hasEfforts && (!canDisable || value.effort !== "none");
  const effort = model && value.effort && model.efforts.includes(value.effort)
    ? value.effort : model && defaultChatGPTEffort(model, enabled);

  if (!status) return <div className="space-y-2">
    {error ? <><p role="alert" className="text-sm text-danger">{error}</p>
      <button type="button" className="secondary" onClick={retry}>重新读取 ChatGPT 设置</button></>
      : <p role="status" className="text-sm text-ink-muted">正在读取 ChatGPT 登录状态…</p>}
  </div>;

  return <div className="space-y-4">
    <div className="space-y-3 rounded-lg border border-line bg-panel-muted p-3.5">
      {status.accounts.length > 0 && <label className="field">ChatGPT 账户
        <select value={status.active_account ?? ""} disabled={busy || pending} onChange={(event) => {
          const account = event.currentTarget.value;
          void action(() => selectChatGPTAccount(csrf, account));
        }}>
          {!status.active_account && <option value="" disabled>选择账户</option>}
          {status.accounts.map((account) => <option key={account.id} value={account.id}>
            {account.label}{status.accounts.some((other) => other.id !== account.id && other.label === account.label)
              ? ` · ${account.id.slice(0, 6)}` : ""}
          </option>)}
        </select>
      </label>}
      {pending ? <div className="flex flex-wrap items-center gap-2">
        <span role="status" className="text-sm text-ink-muted">请在浏览器中完成 ChatGPT 授权。</span>
        <button type="button" className="secondary" disabled={busy}
          onClick={() => void action(() => cancelChatGPTLogin(csrf))}>取消登录</button>
      </div> : <div className="flex flex-wrap items-center gap-2">
        {active?.connected ? <button type="button" className="secondary" disabled={busy}
          onClick={() => void action(async () => {
            const result = await logoutChatGPT(csrf, active.id);
            if (!result.revocation_confirmed) setNotice("已退出本地登录。请在 ChatGPT 设置中确认是否已撤销授权。");
            return result.status;
          })}>{busy ? "正在处理…" : "退出登录"}</button> : <button type="button" data-oai-siwc-button=""
          className="inline-flex min-h-10 items-center gap-2 rounded-md border border-transparent bg-black px-3.5 py-2 text-sm font-semibold text-white hover:bg-neutral-800 disabled:opacity-50"
          disabled={busy} onClick={() => void action(() => startChatGPTLogin(csrf, active?.id ?? null, false))}>
          <img src={mark} alt="" width={21} height={21} className="size-[1.3125rem]" aria-hidden="true" />Sign in with ChatGPT
        </button>}
        {active?.connected && !active.sharing && <button type="button" className="secondary"
          disabled={busy} onClick={() => void action(() => startChatGPTLogin(csrf, active.id, true))}>授权订阅用量</button>}
        {status.accounts.length > 0 && <button type="button" className="secondary" disabled={busy}
          onClick={() => void action(() => startChatGPTLogin(csrf, null, false, true))}>添加账户</button>}
      </div>}
      {status.login_message && <p role={status.login === "failed" ? "alert" : "status"}
        className="text-sm text-warning">{withClockHint(status.login_message)}</p>}
      {notice && <p role="status" className="text-sm text-warning">{notice}</p>}
      {error && <div className="space-y-1"><p role="alert" className="text-sm text-danger">{error}</p>
        <button type="button" className="secondary" disabled={busy} onClick={retry}>重试读取</button></div>}
    </div>
    {active?.sharing && <>
      {status.first_use && <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-line bg-panel-muted p-3">
        <p role="status" className="text-sm">弹幕分析将使用你的 ChatGPT 订阅额度。</p>
        <button type="button" className="secondary" disabled={busy}
          onClick={() => void action(() => acknowledgeChatGPT(csrf))}>知道了</button>
      </div>}
      <label className="field">模型
        <select value={model?.slug ?? ""} disabled={busy || !models.length}
          onChange={(event) => {
            const chosen = models.find((entry) => entry.slug === event.currentTarget.value);
            if (chosen) onChange({
              accountId: active.id, model: chosen.slug,
              effort: defaultChatGPTEffort(chosen, chosen.default_effort !== "none"),
            });
          }}>
          <option value="" disabled>{currentCatalog?.state === "loading" ? "正在更新模型…" : "选择模型"}</option>
          {models.map((entry) => <option key={entry.slug} value={entry.slug}>{entry.display_name}</option>)}
        </select>
      </label>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-sm text-ink-muted">
        <span>使用 ChatGPT 订阅</span>
        <a className="text-accent-strong underline" href={CHATGPT_USAGE_URL} target="_blank" rel="noreferrer">管理用量</a>
      </div>
      {(!currentCatalog || currentCatalog.state === "loading") &&
        <p role="status" className="text-sm text-ink-muted">正在更新 ChatGPT 模型列表…</p>}
      {currentCatalog?.state === "failed" && <div className="flex flex-wrap items-center gap-2">
        <p role="alert" className="text-sm text-danger">{withClockHint(currentCatalog.message)}</p>
        <button type="button" className="secondary" disabled={busy} onClick={retry}>重新获取模型</button>
      </div>}
      {currentCatalog?.state === "ready" && value.model && !model &&
        <p role="status" className="break-all text-sm text-warning">当前账户无法使用 {value.model}，请选择可用模型。</p>}
      {currentCatalog?.state === "ready" && !models.length &&
        <p role="status" className="text-sm text-warning">当前账户没有可选模型。</p>}
      {model && hasEfforts && <>
        <label className="flex items-center gap-2 text-sm">
          <input type="checkbox" checked={enabled} disabled={!canDisable}
            onChange={(event) => onChange({ ...value, effort: defaultChatGPTEffort(model, event.currentTarget.checked) })} />
          启用思考
          {!canDisable && <span className="text-warning">此模型要求思考</span>}
        </label>
        {enabled && <label className="field">思考强度
          <select value={effort ?? ""} onChange={(event) => onChange({ ...value, effort: event.currentTarget.value as ChatGPTEffort })}>
            {model.efforts.filter((entry) => entry !== "none")
              .map((entry) => <option key={entry} value={entry}>{effortLabels[entry]}</option>)}
          </select>
        </label>}
      </>}
    </>}
  </div>;
}
