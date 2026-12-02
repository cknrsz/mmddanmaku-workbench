import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { QuestionProvider, useQuestion } from "./components/QuestionDialog";
import { readHealth } from "./api/health";
import { flushDiagnostics, installBrowserDiagnostics, setDiagnosticSession } from "./api/diagnostics";
import { setCsrfSession } from "./api/localCsrf";
import { watchPortablePage } from "./api/portablePage";
import { DiagnosticBoundary } from "./components/DiagnosticBoundary";
import {
  ApiError, BilibiliAccountRole, BilibiliLoginStatus, cancelSendTask, decideOverduePublication, getBilibiliLogin,
  getInterruptedSendCount, getOverduePublicationDetails, getPausedSendHead,
  getDualUpgradeCount, getSendConnection, getSendRate, getSettings, openLocalSession,
  OverduePublicationDetails, reconfirmSend, resumeInterruptedSends, SendRate, SendReconfirmation, Session, upgradeSendQueue,
} from "./api/workbench";
import { loadYukkuriAssets, PullCord as YukkuriCord, type YukkuriAssets } from "./components/galactrex/pull-cord-yukkuri";
import { PullCord as OldCord } from "./components/galactrex/pull-cord-old";
import { BilibiliAccountMenu, BilibiliLoginDialog } from "./features/BilibiliLogin";
import { confirmBilibiliLogout } from "./features/bilibiliLogout";
import { Workbench } from "./features/Workbench";
import { SettingsDialog } from "./features/SettingsDialog";
import { poll } from "./poll";
import "./styles.css";

function Startup() {
  const { choose, confirm, prompt } = useQuestion();
  const [yukkuri, setYukkuri] = useState<YukkuriAssets | "checking" | null>(null);
  const yukkuriRequest = useRef<AbortController>();
  const changeYukkuri = useCallback(async (enabled: boolean, savePreference = true) => {
    yukkuriRequest.current?.abort();
    let assets: YukkuriAssets | null = null;
    if (enabled) {
      const request = new AbortController();
      yukkuriRequest.current = request;
      setYukkuri("checking");
      assets = await loadYukkuriAssets(request.signal);
      if (request.signal.aborted) return true;
    }
    yukkuriRequest.current = undefined;
    setYukkuri(assets);
    if (savePreference && (!enabled || assets)) {
      try { localStorage.setItem("yukkuri-cord", String(enabled)); } catch { /* Storage is optional. */ }
    }
    return !enabled || assets !== null;
  }, []);
  useEffect(() => {
    try { if (localStorage.getItem("yukkuri-cord") === "true") void changeYukkuri(true, false); } catch { /* Storage is optional. */ }
    return () => yukkuriRequest.current?.abort();
  }, [changeYukkuri]);
  const [darkTheme, setDarkTheme] = useState(() => document.documentElement.dataset.theme === "dark");
  const portable = import.meta.env.VITE_DANMAKU_PORTABLE === "1";
  const [backend, setBackend] = useState<"connecting" | "connected" | "disconnected">("connecting");
  const [session, setSession] = useState<Session>();
  const [connection, setConnection] = useState(0);
  const [logins, setLogins] = useState<Partial<Record<BilibiliAccountRole, BilibiliLoginStatus>>>({});
  const [bilibiliErrors, setBilibiliErrors] = useState<Partial<Record<BilibiliAccountRole, string>>>({});
  const [loginRole, setLoginRole] = useState<BilibiliAccountRole>();
  const [overduePublication, setOverduePublication] = useState<OverduePublicationDetails | null>(null);
  const [overduePending, setOverduePending] = useState(false);
  const [overdueError, setOverdueError] = useState("");
  const [openReconfirmation, setOpenReconfirmation] = useState<SendReconfirmation>();
  const consumeReconfirmation = useCallback((request: SendReconfirmation) => {
    setOpenReconfirmation((current) => current === request ? undefined : current);
  }, []);
  const [loggingOut, setLoggingOut] = useState<BilibiliAccountRole>();
  const [waitingToLogout, setWaitingToLogout] = useState(false);
  const [dualAccountEnabled, setDualAccountEnabled] = useState<boolean>();
  const previousDualAccount = useRef<string | null>();
  const [dualUpgradeError, setDualUpgradeError] = useState("");
  const [dualAccountDraft, setDualAccountDraft] = useState<boolean>();
  const secondaryChecked = useRef(false);
  const [showSettings, setShowSettings] = useState(false);
  const [interruptedSends, setInterruptedSends] = useState(0);
  const [resumingSends, setResumingSends] = useState(false);
  const [resumeError, setResumeError] = useState("");
  const [modelSettingsRevision, setModelSettingsRevision] = useState(0);
  const modelSettingsChanged = useCallback(() => setModelSettingsRevision((value) => value + 1), []);
  const [reviewRefresh, setReviewRefresh] = useState(0);
  const [bilibiliVersion, setBilibiliVersion] = useState(0);
  const [sendRate, setSendRate] = useState<SendRate | null>(null);
  const [sendConnected, setSendConnected] = useState<boolean | null>(null);
  const [sendRateRefresh, setSendRateRefresh] = useState(0);
  const bilibiliLogin = logins.primary;
  const accountId = bilibiliLogin?.profile?.account_id;
  const secondaryProfile = (dualAccountDraft ?? dualAccountEnabled) ? logins.secondary?.profile : undefined;
  const checkSecondary = dualAccountEnabled === true || dualAccountDraft === true;

  useEffect(() => {
    if (portable && session) return watchPortablePage();
  }, [portable, session]);

  useLayoutEffect(() => {
    const theme = darkTheme ? "dark" : "light";
    const { dataset } = document.documentElement;
    if (dataset.theme === theme) return;
    dataset.theme = theme;
    try {
      localStorage.setItem("danmaku-workbench-theme", theme);
    } catch {
      // The theme still applies when browser storage is unavailable.
    }
  }, [darkTheme]);

  const reconnect = useCallback(() => {
    setCsrfSession();
    setDiagnosticSession();
    setSession(undefined);
    setShowSettings(false);
    setLoginRole(undefined);
    setLogins({});
    setBilibiliErrors({});
    setDualAccountEnabled(undefined);
    previousDualAccount.current = undefined;
    setDualUpgradeError("");
    setDualAccountDraft(undefined);
    secondaryChecked.current = false;
    setInterruptedSends(0);
    setOverdueError("");
    setOverduePublication(null);
    setOpenReconfirmation(undefined);
    setSendConnected(null);
    setResumeError("");
    setBackend("connecting");
    setConnection((value) => value + 1);
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    let timer: number | undefined;
    let sessionOpened = false;
    let consecutiveFailures = 0;
    async function checkBackend() {
      try {
        const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(3000)]);
        await readHealth(signal);
        if (!sessionOpened) {
          const current = await openLocalSession(signal);
          if (controller.signal.aborted) return;
          sessionOpened = true;
          setSession(current);
          setDiagnosticSession(current.csrf_token);
          setCsrfSession(current.csrf_token, (token) => {
            setDiagnosticSession(token);
            setSession({ csrf_token: token });
          });
        }
        if (!controller.signal.aborted) {
          consecutiveFailures = 0;
          setBackend("connected");
          void flushDiagnostics().then((result) => {
            if (!controller.signal.aborted && result === "session_expired") reconnect();
          });
        }
      } catch {
        if (!controller.signal.aborted) {
          consecutiveFailures += 1;
          if (!portable || consecutiveFailures >= 3) setBackend("disconnected");
        }
      } finally {
        if (!controller.signal.aborted) timer = window.setTimeout(checkBackend, 1000);
      }
    }
    void checkBackend();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [connection, portable, reconnect]);

  useEffect(() => {
    if (!session) return;
    const controller = new AbortController();
    getSettings(controller.signal).then((settings) => {
      if (!controller.signal.aborted) setDualAccountEnabled(settings.sending.dual_account_enabled);
    }).catch((reason: unknown) => {
      if (!controller.signal.aborted && reason instanceof ApiError && reason.status === 401) reconnect();
    });
    return () => controller.abort();
  }, [session, reconnect]);

  useEffect(() => {
    if (!checkSecondary) {
      secondaryChecked.current = false;
      setLogins((current) => current.secondary ? { ...current, secondary: undefined } : current);
    }
    if (!session || loginRole || loggingOut) return;
    const { csrf_token } = session;
    const controller = new AbortController();
    async function check(role: BilibiliAccountRole) {
      try {
        const force = role === "secondary" && !secondaryChecked.current;
        const login = await getBilibiliLogin(csrf_token, controller.signal, role, force);
        if (controller.signal.aborted) return;
        if (role === "secondary") {
          secondaryChecked.current = true;
          if (force) setBilibiliErrors((current) => ({ ...current, secondary: "" }));
        }
        setLogins((current) => ({ ...current, [role]: login }));
      } catch (reason) {
        if (controller.signal.aborted) return;
        if (reason instanceof ApiError && reason.status === 401) reconnect();
        else if (role === "secondary" && !secondaryChecked.current) {
          setBilibiliErrors((current) => ({ ...current, secondary: "暂时无法验证次账号登录，稍后会自动重试。" }));
        }
      }
    }
    function refresh() {
      void check("primary");
      if (checkSecondary && (dualAccountEnabled || !secondaryChecked.current)) void check("secondary");
    }
    refresh();
    const timer = window.setInterval(refresh, 60_000);
    return () => { window.clearInterval(timer); controller.abort(); };
  }, [session, loginRole, loggingOut, reconnect, checkSecondary, dualAccountEnabled]);

  useEffect(() => {
    if (!session || overduePending) return;
    return poll(async (signal) => {
      if (document.hidden) return;
      try {
        const overdue = await getOverduePublicationDetails(signal);
        if (!signal.aborted) setOverduePublication(overdue);
      } catch (reason) {
        if (signal.aborted) return;
        if (reason instanceof ApiError && reason.status === 401) reconnect();
        else setOverdueError(reason instanceof Error ? reason.message : "预装弹幕队列读取失败");
      }
    }, 3000);
  }, [session, overduePending, reconnect]);

  const canContinueOverdue = bilibiliLogin?.status === "valid" && accountId === overduePublication?.account_id;

  async function actOnOverdue(action: "send" | "cancel" | "reconfirm") {
    if (!session || !overduePublication || overduePending) return;
    const { task } = overduePublication;
    setOverduePending(true);
    setOverdueError("");
    try {
      if (action === "send") {
        await decideOverduePublication(task.task_id, true, session.csrf_token);
        setOverduePublication(null);
      } else if (action === "cancel") {
        if (!await confirm({ title: "取消此预装弹幕投递？", confirmLabel: "取消投递", cancelLabel: "保留", danger: true })) return;
        await cancelSendTask({ id: task.task_id, version: task.expected_version }, session.csrf_token);
        setOverduePublication(null);
      } else {
        setOpenReconfirmation(await reconfirmSend(task, session.csrf_token));
      }
    } catch (reason) {
      if (reason instanceof ApiError && reason.status === 401) reconnect();
      else setOverdueError(reason instanceof Error ? reason.message : "预装弹幕队列处理失败");
    } finally {
      setOverduePending(false);
    }
  }

  useEffect(() => {
    if (!session || resumingSends) return;
    return poll(async (signal) => {
      try {
        if (!document.hidden) {
          const count = await getInterruptedSendCount(signal);
          if (!signal.aborted) setInterruptedSends(count);
        }
      } catch (error) {
        if (!signal.aborted && error instanceof ApiError && error.status === 401) reconnect();
      }
    }, 3000);
  }, [session, resumingSends, reconnect]);

  const refreshSendRate = useCallback(() => setSendRateRefresh((value) => value + 1), []);

  useEffect(() => {
    if (!session) return;
    return poll(async (signal) => {
      try {
        const connected = await getSendConnection(signal);
        if (!signal.aborted) setSendConnected(connected);
      } catch (error) {
        if (!signal.aborted && error instanceof ApiError && error.status === 401) reconnect();
      }
    }, 1000);
  }, [session, reconnect]);

  useEffect(() => setSendRate(null), [session, accountId]);

  useEffect(() => {
    if (!session || !accountId) return;
    return poll(async (signal) => {
      try {
        if (!document.hidden) {
          const rate = await getSendRate(signal);
          if (!signal.aborted) setSendRate(rate);
        }
      } catch (error) {
        if (!signal.aborted && error instanceof ApiError && error.status === 401) reconnect();
      }
    }, 5000);
  }, [session, accountId, reconnect, sendRateRefresh]);

  useEffect(() => {
    setBilibiliVersion((value) => value + 1);
  }, [accountId, bilibiliLogin?.status, dualAccountEnabled,
    logins.secondary?.profile?.account_id, logins.secondary?.profile?.level]);

  const secondary = logins.secondary?.profile;
  const availableSecondaryId = dualAccountEnabled && accountId && (secondary?.level ?? 0) > 0
    ? secondary?.account_id ?? null : null;
  const accountStateLoaded = dualAccountEnabled !== undefined && !!logins.primary
    && (!dualAccountEnabled || !!logins.secondary);
  useEffect(() => {
    if (!session || !accountStateLoaded) return;
    const previous = previousDualAccount.current;
    previousDualAccount.current = availableSecondaryId;
    if (!availableSecondaryId || previous === undefined || previous === availableSecondaryId) return;
    const secondaryId = availableSecondaryId;
    setDualUpgradeError("");
    async function offerUpgrade(csrf: string) {
      try {
        if (!await getDualUpgradeCount() || previousDualAccount.current !== secondaryId) return;
        const answer = await prompt({
          title: "是否为当前正在进行的弹幕发送任务启用双账号发送？",
          message: "在途弹幕结算后，会重新分配当前任务的待发送弹幕，以及队列中符合条件的其他任务。",
          confirmLabel: "启用双账号发送",
        });
        if (answer !== "confirm" || previousDualAccount.current !== secondaryId) return;
        await upgradeSendQueue(secondaryId, csrf);
        setBilibiliVersion((value) => value + 1);
        refreshSendRate();
      } catch (reason) {
        if (reason instanceof ApiError && reason.status === 401) reconnect();
        else setDualUpgradeError(reason instanceof Error ? reason.message : "切换双账号发送失败");
      }
    }
    void offerUpgrade(session.csrf_token);
  }, [session, accountStateLoaded, availableSecondaryId, prompt, reconnect, refreshSendRate]);

  const finishLogin = useCallback((role: BilibiliAccountRole, login: BilibiliLoginStatus) => {
    setLogins((current) => ({ ...current, [role]: login }));
    setBilibiliErrors((current) => ({ ...current, [role]: "" }));
    setLoginRole(undefined);
  }, []);

  async function resumeSends() {
    if (!session || resumingSends) return;
    setResumingSends(true);
    setResumeError("");
    try {
      const head = await getPausedSendHead();
      const confirmed = head && await choose({
        title: "解除任务暂停？",
        message: `任务「${head.project_name}」之前被人为暂停。`,
        confirmLabel: "解除暂停",
        alternativeLabel: "保留暂停",
      });
      if (head && confirmed === null) return;
      await resumeInterruptedSends(session.csrf_token, confirmed
        ? { task_id: head.task_id, expected_version: head.expected_version }
        : undefined);
      refreshSendRate();
      setInterruptedSends(0);
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) reconnect();
      else setResumeError(error instanceof Error ? error.message : "恢复发送任务失败，请重试");
    } finally {
      setResumingSends(false);
    }
  }

  async function logout(role: BilibiliAccountRole) {
    if (!session || loggingOut) return;
    setLoggingOut(role);
    setBilibiliErrors((current) => ({ ...current, [role]: "" }));
    try {
      if (!await confirmBilibiliLogout(session.csrf_token, role, confirm, setWaitingToLogout)) return;
      const login: BilibiliLoginStatus = { status: "unconfigured", profile: null, auto_refresh: false };
      setLogins((current) => ({ ...current, [role]: login }));
      refreshSendRate();
    } catch (reason) {
      if (reason instanceof ApiError && reason.status === 401) reconnect();
      else setBilibiliErrors((current) => ({
        ...current, [role]: reason instanceof ApiError ? reason.message : "退出登录失败，请重试",
      }));
    } finally {
      setLoggingOut(undefined);
    }
  }

  function secondaryAction() {
    if (logins.secondary?.profile) void logout("secondary");
    else setLoginRole("secondary");
  }

  const offline = session && sendConnected === false;
  const visibleSendRate = session && accountId ? sendRate : null;
  const yukkuriAvatarWidth = 58.8;
  const cordTheme = darkTheme ? "dark" : "light";
  const yukkuriEnabled = yukkuri !== null && yukkuri !== "checking";
  const activeYukkuri = yukkuriEnabled ? yukkuri[cordTheme] : null;
  const cordHandleWidth = activeYukkuri ? yukkuriAvatarWidth : 20;
  // The handle is centered in the 48px cord slot. Leave 8px beside its left edge.
  const sendStatusInset = 24 + cordHandleWidth / 2 + 8;
  const backendLabels = portable
    ? { connecting: "正在启动工作台…", connected: "", disconnected: "暂时无法连接本地后台，正在重试" }
    : { connecting: "正在连接后端…", connected: "后端已连接", disconnected: "后端未连接" };
  const backendLabel = backendLabels[backend];

  return (
    <main data-backend={backend} className="workbench flex h-dvh flex-col gap-4 overflow-x-clip bg-canvas px-3 py-3 sm:px-6 sm:py-4">
      <header className="relative flex min-h-9 shrink-0 flex-wrap items-center justify-between gap-x-3 gap-y-2 rounded-lg bg-canvas">
        <div className="flex min-w-0 flex-wrap items-baseline gap-x-3 gap-y-0.5">
          <h1 className="text-lg font-semibold tracking-tight sm:text-2xl">弹幕迁移工作台</h1>
          {backendLabel && <p role="status" className="inline-flex items-center gap-1.5 text-xs text-ink-muted">
            <span aria-hidden="true" className={`size-2 rounded-full ${backend === "connected" ? "bg-success-dot" : backend === "disconnected" ? "bg-danger-dot" : "bg-idle"}`} />
            {backendLabel}
          </p>}
        </div>
        <div className="ml-auto flex max-w-full shrink-0 flex-wrap items-center justify-end gap-1 sm:gap-2">
          {session && <>
            {interruptedSends > 1 && <button type="button"
              className="secondary whitespace-nowrap border-success-line bg-success-tint px-2 py-1.5 text-success sm:px-2.5"
              title="恢复因后台中断而暂停的弹幕发送任务" disabled={resumingSends} onClick={() => void resumeSends()}>
              {resumingSends ? "正在恢复…" : "恢复所有任务"}
            </button>}
            <button type="button" className="secondary inline-flex items-center gap-1.5 px-2.5 py-1.5"
              aria-haspopup="dialog" onClick={() => setShowSettings(true)}>
              <span aria-hidden="true" className="text-lg leading-none">⚙</span>
              设置
            </button>
            {!bilibiliLogin?.profile && <button type="button" className="secondary px-2.5 py-1.5"
              aria-haspopup="dialog" onClick={() => setLoginRole("primary")}>登录</button>}
            {(bilibiliLogin?.profile || secondaryProfile) && <BilibiliAccountMenu
              primary={bilibiliLogin?.profile} secondary={secondaryProfile} busy={loggingOut}
              onLogout={(role) => void logout(role)} />}
          </>}
          <div className="relative z-10 h-9 w-12 overflow-visible">
            {activeYukkuri ? <YukkuriCord className="pointer-events-none -top-3 sm:-top-4" length={81} threshold={50} avatarWidth={yukkuriAvatarWidth}
              label={darkTheme ? "开灯，切换到日间模式" : "关灯，切换到夜间模式"}
              theme={cordTheme} assets={activeYukkuri} onPull={() => setDarkTheme((dark) => !dark)} /> : <OldCord className="pointer-events-none -top-3 sm:-top-4" length={81} threshold={50} label={darkTheme ? "开灯，切换到日间模式" : "关灯，切换到夜间模式"} onPull={() => setDarkTheme((dark) => !dark)} />}
          </div>
        </div>
        {backend === "connected" && (offline || visibleSendRate) && (
          <p role="status" style={{ right: sendStatusInset }} className={`pointer-events-none absolute top-full mt-2 whitespace-nowrap text-right font-mono text-xs leading-3 font-semibold tabular-nums ${offline ? "text-danger" : "text-success"}`}>
            {offline ? "网络未连接" : visibleSendRate &&
              `发送速度 ${visibleSendRate.items_per_hour.toLocaleString("zh-CN", {
                minimumFractionDigits: 1, maximumFractionDigits: visibleSendRate.items_per_hour < 0.1 ? 2 : 1,
              })} 条/小时`}
          </p>
        )}
      </header>
      {session && resumeError && <p role="alert" className="shrink-0 text-sm text-danger">{resumeError}</p>}
      {session && overdueError && <p role="alert" className="shrink-0 text-sm text-danger">{overdueError}</p>}
      {session && overduePublication && <div className="flex shrink-0 flex-wrap items-center gap-2 rounded border border-warning-line bg-warning-tint px-3 py-1.5 text-sm">
        <p role="status">{canContinueOverdue ? "预装弹幕任务已到期。" : "预装弹幕任务已到期，原发送账号当前不可用。"}</p>
        {canContinueOverdue && <button className="primary" disabled={overduePending}
          onClick={() => void actOnOverdue("send")}>继续发送</button>}
        <button className="secondary" disabled={overduePending}
          onClick={() => void actOnOverdue("reconfirm")}>重新确认投递</button>
        <button className="secondary text-danger" disabled={overduePending}
          onClick={() => void actOnOverdue("cancel")}>取消投递</button>
      </div>}
      {session && bilibiliErrors.primary && <p role="alert" className="shrink-0 text-sm text-danger">{bilibiliErrors.primary}</p>}
      {session && waitingToLogout && <p role="status" className="shrink-0 text-sm text-ink-secondary">
        正在暂停投递，等待已发出的弹幕回执后将自动退出主账号。
      </p>}
      {session && !showSettings && bilibiliErrors.secondary && <p role="alert" className="shrink-0 text-sm text-danger">
        {bilibiliErrors.secondary}
      </p>}
      {session && bilibiliLogin?.status === "renewal_required" && <p role="status" className="shrink-0 text-sm text-warning">
        B 站登录已失效，请重新扫码。
      </p>}
      {session && dualAccountEnabled && logins.secondary?.status === "renewal_required" &&
        <div className="flex shrink-0 items-center gap-2 text-sm text-warning">
          <p role="status">次账号登录已失效，请重新扫码。</p>
          <button type="button" className="underline" aria-haspopup="dialog"
            disabled={!!loggingOut} onClick={() => setLoginRole("secondary")}>登录次账号</button>
        </div>}
      {session && bilibiliLogin?.status === "unavailable" && <p role="status" className="shrink-0 text-sm text-warning">
        暂时无法验证 B 站登录，稍后会自动重试。
      </p>}
      {session && bilibiliLogin?.status === "valid" && !bilibiliLogin.auto_refresh && <p className="shrink-0 text-sm text-ink-muted">
        当前 B 站登录无法自动续期。<button type="button" className="ml-2 underline" aria-haspopup="dialog"
          disabled={!!loggingOut} onClick={() => setLoginRole("primary")}>扫码启用自动续期</button>
      </p>}
      {dualUpgradeError && <p role="alert" className="text-sm text-danger">{dualUpgradeError}</p>}
      {session && <Workbench session={session} onUnauthorized={reconnect} modelSettingsRevision={modelSettingsRevision} reviewRefresh={reviewRefresh}
        bilibiliVersion={bilibiliVersion} sendRate={offline ? null : visibleSendRate} onSendControl={refreshSendRate}
        openReconfirmation={openReconfirmation} onReconfirmationOpened={consumeReconfirmation} />}
      {session && showSettings && <SettingsDialog yukkuri={yukkuriEnabled} yukkuriChecking={yukkuri === "checking"} onYukkuriChange={changeYukkuri} csrf={session.csrf_token} onUnauthorized={reconnect}
        onClose={() => { setShowSettings(false); setDualAccountDraft(undefined); }}
        onReviewSaved={() => setReviewRefresh((value) => value + 1)}
        onModelChanged={modelSettingsChanged}
        onDualAccountSaved={setDualAccountEnabled} onDualAccountDraftChange={setDualAccountDraft}
        secondaryLogin={logins.secondary} secondaryBusy={loggingOut === "secondary"}
        secondaryError={bilibiliErrors.secondary ?? ""} onSecondaryAction={secondaryAction} />}
      {session && loginRole && <BilibiliLoginDialog csrf={session.csrf_token} role={loginRole} onUnauthorized={reconnect}
        onClose={() => setLoginRole(undefined)} onLogin={finishLogin} />}
    </main>
  );
}

installBrowserDiagnostics();
createRoot(document.getElementById("root")!).render(
  <DiagnosticBoundary><QuestionProvider><Startup /></QuestionProvider></DiagnosticBoundary>,
);

