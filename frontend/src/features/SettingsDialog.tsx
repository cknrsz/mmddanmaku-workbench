import { useQuestion } from "../components/QuestionDialog";
import { FormEvent, useCallback, useEffect, useRef, useState } from "react";
import {
  ApiError, BilibiliLoginStatus, DEEPSEEK_MODEL, DEEPSEEK_MODEL_LABEL, getSettings,
  ReasoningEffort, saveSettings, SettingsView,
} from "../api/workbench";
import { ChatGPTSettings } from "./ChatGPTSettings";
import { EditModelDraft, GoogleAISettings } from "./GoogleAISettings";
import {
  deepSeekEndpoint, makeSettingsDraft, reviewSettingsDraft,
  MIN_SEND_INTERVAL_SECONDS, REPOST_NOTICE_LENGTH_WARNING, REPOST_NOTICE_MAX_LENGTH, repostNoticeLength,
  SettingsDraft, SettingsSection, settingsSections,
} from "./settingsDraft";

function ModelFields({ saved, value, edit, csrf, onUnauthorized, onModelChanged }: {
  saved: SettingsView; value: SettingsDraft["llm"]; edit: EditModelDraft;
  csrf: string; onUnauthorized: () => void; onModelChanged: () => void;
}) {
  const compatible = value.provider === "openai_compatible" ? value.compatible : null;
  const google = value.provider === "google_ai_studio";
  const endpoint = compatible ? compatible.baseUrl : deepSeekEndpoint(saved);
  const compatibleKey = saved.llm.base_url === endpoint ? saved.llm.configured
    : value.provider === "deepseek" && saved.llm.deepseek_key_endpoint === endpoint;
  const hasKey = google ? saved.llm.google_key_configured : compatibleKey;
  const chatGPT = value.provider === "chatgpt_subscription";
  const canRemoveKey = !google || (saved.llm.provider === value.provider && saved.llm.model === value.google.model
    && (saved.llm.google_thinking ?? null) === value.google.effort);
  const providerField = <label className="field">供应商
    <select value={value.provider} onChange={(event) => {
      const provider = event.currentTarget.value as SettingsDraft["llm"]["provider"];
      edit((draft) => ({ ...draft, provider, key: "", removeKey: false, google: { ...draft.google, models: null } }));
    }}>
      <option value="deepseek">DeepSeek</option>
      {value.compatible && <option value="openai_compatible">OpenAI 兼容服务</option>}
      <option value="chatgpt_subscription">ChatGPT订阅</option>
      <option value="google_ai_studio">Google AI Studio</option>
    </select>
  </label>;
  const keyFields = <>
    {hasKey && <div className="flex flex-wrap items-center justify-between gap-2">
      <span className="select-none text-sm">{value.removeKey ? "保存后删除密钥" : "API 密钥　••••••••　已保存"}</span>
      {canRemoveKey && <button type="button" className="secondary"
        onClick={() => edit((draft) => ({ ...draft, removeKey: !draft.removeKey,
          key: google ? "" : draft.key, google: { ...draft.google, models: null } }))}>
        {value.removeKey ? "撤销删除" : "删除密钥"}
      </button>}
    </div>}
    {!value.removeKey && <label className="field">{hasKey ? "替换 API 密钥" : "API 密钥"}
      <input name="api_key" type="password" autoComplete="new-password" maxLength={1024}
        value={value.key} onChange={(event) => {
          const key = event.currentTarget.value;
          edit((draft) => ({ ...draft, key, google: google && key.trim() !== draft.key.trim()
            ? { ...draft.google, models: null } : draft.google }));
        }}
        onCopy={(event) => event.preventDefault()} onCut={(event) => event.preventDefault()}
        onDragStart={(event) => event.preventDefault()} />
    </label>}
  </>;
  return <div className="space-y-4">
    <div className="grid gap-3 sm:grid-cols-2">
      {providerField}
      {google ? <GoogleAISettings saved={saved.llm} value={value} edit={edit} csrf={csrf}
        onUnauthorized={onUnauthorized} keyFields={keyFields} /> : !chatGPT && <label className="field">模型
        <select name="model" value={compatible?.model ?? DEEPSEEK_MODEL}>
          <option value={compatible?.model ?? DEEPSEEK_MODEL}>{compatible?.model ?? DEEPSEEK_MODEL_LABEL}</option>
        </select>
      </label>}
    </div>
    {compatible && <div className="text-sm">
      <span>API 端点</span>
      <p className="break-all">{compatible.baseUrl}</p>
    </div>}
    {chatGPT ? <ChatGPTSettings csrf={csrf} value={value.chatGPT}
      onChange={(chatGPT) => edit((draft) => ({ ...draft, chatGPT }))}
      onUnauthorized={onUnauthorized} onConnectionChanged={onModelChanged} /> : !google && <>
      {keyFields}
      <label className="flex items-center gap-2 text-sm">
        <input type="checkbox" checked={value.thinking}
          onChange={(event) => {
            const thinking = event.currentTarget.checked;
            edit((draft) => ({ ...draft, thinking }));
          }} />
        启用思考
      </label>
      <label className={value.thinking ? "field" : "field opacity-60"}>思考强度
        <select value={value.effort} disabled={!value.thinking}
          onChange={(event) => {
            const effort = event.currentTarget.value as ReasoningEffort;
            edit((draft) => ({ ...draft, effort }));
          }}>
          <option value="low">低</option><option value="high">高</option><option value="max">最高</option>
        </select>
      </label>
    </>}
    <label className="field">额外分析要求
      <textarea name="extra_requirements" rows={5} maxLength={4000} value={value.requirements}
        onChange={(event) => {
          const requirements = event.currentTarget.value;
          edit((draft) => ({ ...draft, requirements }));
        }} />
    </label>
  </div>;
}

function TimingFields({ value, onChange }: {
  value: SettingsDraft["sending"]; onChange: (value: SettingsDraft["sending"]) => void;
}) {
  return <div className="space-y-4">
    <div className="grid grid-cols-2 gap-3">
      <label className="field">每条间隔下限（秒）
        <input type="number" min={MIN_SEND_INTERVAL_SECONDS} max={86400} name="item_min_seconds" value={value.itemMin}
          onChange={(event) => onChange({ ...value, itemMin: event.currentTarget.value })} />
      </label>
      <label className="field">每条间隔上限（秒）
        <input type="number" min={MIN_SEND_INTERVAL_SECONDS} max={86400} name="item_max_seconds" value={value.itemMax}
          onChange={(event) => onChange({ ...value, itemMax: event.currentTarget.value })} />
      </label>
    </div>
    <label className="field">限流重试等待（秒）
      <input type="number" min={0} max={86400} name="rate_limit_seconds" value={value.rateLimit}
        onChange={(event) => onChange({ ...value, rateLimit: event.currentTarget.value })} />
    </label>
  </div>;
}

export function SettingsDialog({
  yukkuri, yukkuriChecking, onYukkuriChange, csrf, onClose, onUnauthorized, onModelChanged, onReviewSaved, onDualAccountSaved, onDualAccountDraftChange,
  secondaryLogin, secondaryBusy, secondaryError, onSecondaryAction,
}: {
  yukkuri: boolean; yukkuriChecking: boolean; onYukkuriChange: (enabled: boolean) => Promise<boolean>;
  csrf: string; onClose: () => void; onUnauthorized: () => void;
  onModelChanged: () => void;
  onReviewSaved: () => void;
  onDualAccountSaved: (enabled: boolean) => void; onDualAccountDraftChange: (enabled: boolean) => void;
  secondaryLogin?: BilibiliLoginStatus; secondaryBusy: boolean; secondaryError: string; onSecondaryAction: () => void;
}) {
  const { confirm } = useQuestion();
  const dialog = useRef<HTMLDialogElement>(null);
  const confirmExit = useRef<HTMLDialogElement>(null);
  const repostNoticeInput = useRef<HTMLTextAreaElement>(null);
  const [section, setSection] = useState<SettingsSection>("llm");
  const [saved, setSaved] = useState<SettingsView>();
  const [draft, setDraft] = useState<SettingsDraft>();
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<{ message: string; section?: SettingsSection }>();
  const [message, setMessage] = useState("");
  const change = saved && draft ? reviewSettingsDraft(saved, draft) : undefined;
  const noticeLength = repostNoticeLength(draft?.sending.repostNoticeText ?? "");
  const noticeError = section === "sending" && error?.section === "sending" &&
    error.message === REPOST_NOTICE_LENGTH_WARNING ? error : undefined;

  useEffect(() => { dialog.current?.showModal(); }, []);

  useEffect(() => {
    if (noticeError) repostNoticeInput.current?.focus();
  }, [noticeError]);

  useEffect(() => {
    const controller = new AbortController();
    getSettings(controller.signal).then((result) => {
      if (controller.signal.aborted) return;
      setSaved(result);
      setDraft(makeSettingsDraft(result));
    }).catch((error: unknown) => {
      if (controller.signal.aborted) return;
      if (error instanceof ApiError && error.status === 401) onUnauthorized();
      else setError({ message: error instanceof Error ? error.message : "无法读取设置" });
    });
    return () => controller.abort();
  }, [onUnauthorized]);

  function edit<K extends SettingsSection>(key: K, value: SettingsDraft[K]) {
    setDraft((current) => current && { ...current, [key]: value });
    setError((current) => current?.section && current.section !== key ? current : undefined);
    setMessage("");
  }

  const editModel = useCallback<EditModelDraft>((update, silent) => {
    setDraft((current) => current && { ...current, llm: update(current.llm) });
    if (!silent) {
      setError((current) => current?.section && current.section !== "llm" ? current : undefined);
      setMessage("");
    }
  }, []);

  function leave() {
    confirmExit.current?.close();
    dialog.current?.close();
    onClose();
  }

  function requestExit() {
    if (saving) return;
    if (change?.dirty) confirmExit.current?.showModal();
    else leave();
  }

  async function save(exit: boolean) {
    if (saving || !saved || !change?.dirty) return;
    const invalid = (Object.keys(change.errors) as SettingsSection[])[0];
    const validationMessage = change.errors[invalid];
    if (validationMessage) {
      confirmExit.current?.close();
      setSection(invalid);
      setError({ message: validationMessage, section: invalid });
      return;
    }
    setSaving(true);
    setError(undefined);
    try {
      const result = await saveSettings(change.update, csrf);
      setSaved(result);
      setDraft(makeSettingsDraft(result));
      if (result.llm.version !== saved.llm.version) onModelChanged();
      if (result.review.uncheck_small_by_default !== saved.review.uncheck_small_by_default) onReviewSaved();
      onDualAccountSaved(result.sending.dual_account_enabled);
      if (exit) leave();
      else setMessage("设置已保存");
    } catch (error) {
      confirmExit.current?.close();
      if (error instanceof ApiError && error.status === 401) onUnauthorized();
      else setError({ message: error instanceof Error ? error.message : "保存设置失败" });
    } finally {
      setSaving(false);
    }
  }

  const yukkuriHelp = () => confirm({
    title: "油库里拉绳",
    message: [
      "将当前用于切换UI外观的拉绳组件切换为油库里琪露诺/大妖精。",
      "需自行下载相应素材：",
      "油库里琪露诺：https://booth.pm/downloadables/5221454?variation_id=10373165",
      "油库里大妖精：https://booth.pm/downloadables/5221490?variation_id=10373209",
      import.meta.env.VITE_DANMAKU_PORTABLE === "1"
        ? "将两份psd文件放入 data\\yukkuri\\PSD 文件夹下，双击 tools\\yukkuri\\转换油库里素材.exe 即可。"
        : "将两份psd文件放入 frontend\\public\\yukkuri 文件夹下，双击 setup-yukkuri-assets.cmd 即可。",
    ].join("\n"),
    confirmLabel: "知道了",
    cancelLabel: null,
  });
  async function toggleYukkuri(enabled: boolean) {
    if (!await onYukkuriChange(enabled)) await yukkuriHelp();
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    void save(false);
  }

  const visibleError = !error?.section || error.section === section ? error?.message : undefined;

  return <>
    <dialog ref={dialog} onCancel={(event) => { event.preventDefault(); requestExit(); }}
      aria-labelledby="settings-title"
      className="size-[min(40rem,calc(100dvw_-_2rem),calc(100dvh_-_2rem))] max-h-none max-w-none overflow-hidden rounded-xl border border-line bg-panel p-0 text-ink shadow-xl backdrop:bg-scrim">
      <form onSubmit={submit} autoComplete="off" noValidate className="flex h-full flex-col">
        <header className="flex shrink-0 items-center justify-between border-b bg-panel px-5 py-3">
          <h2 id="settings-title" className="text-lg font-semibold">设置</h2>
          <button type="button" aria-label="退出设置" className="secondary px-2.5 text-lg leading-none"
            disabled={saving} onClick={requestExit}>×</button>
        </header>
        <div className="grid min-h-0 flex-1 grid-cols-[minmax(0,1fr)_minmax(0,2.5fr)] overflow-y-auto sm:grid-cols-[11rem_minmax(0,1fr)]">
          <nav aria-label="设置分类" className="space-y-1 border-r bg-canvas p-2 sm:p-3">
            {(Object.keys(settingsSections) as SettingsSection[]).map((key) => <button key={key} type="button"
              aria-pressed={section === key} aria-controls="settings-fields" disabled={saving}
              onClick={() => setSection(key)}
              className="w-full rounded-md px-3 py-2 text-left text-sm font-medium text-ink-secondary hover:bg-panel-muted aria-pressed:bg-accent-selected aria-pressed:text-accent-strong">
              {settingsSections[key]}
            </button>)}
          </nav>
          <section id="settings-fields" aria-labelledby="settings-section-title" className="space-y-4 p-4 sm:p-6">
            <h3 id="settings-section-title" className="font-semibold">{settingsSections[section]}</h3>
            {visibleError && !noticeError && <p role="alert" className="text-sm text-danger">{visibleError}</p>}
            {saved && draft ? <fieldset disabled={saving}>
              {section === "llm" && <ModelFields saved={saved} value={draft.llm} csrf={csrf}
                onUnauthorized={onUnauthorized} onModelChanged={onModelChanged}
                edit={editModel} />}
              {section === "review" && <div className="flex items-center gap-2 text-sm"><label className="flex items-center gap-2">
                <input type="checkbox" checked={draft.review.uncheck_small_by_default}
                  onChange={(event) => edit("review", { uncheck_small_by_default: event.currentTarget.checked })} />
                默认不勾选小字弹幕
              </label><button type="button" aria-label="小字弹幕说明" className="help-button" onClick={() => void confirm({ title: "小字弹幕说明", message: "小字弹幕在曾经的MMD中往往是翻译内容", confirmLabel: "知道了", cancelLabel: null })}>?</button></div>}
              {section === "sending" && <div className="space-y-4">
                <TimingFields value={draft.sending} onChange={(value) => edit("sending", value)} />
                <div className="flex items-center gap-2 text-sm"><label className="flex items-center gap-2">
                  <input type="checkbox" checked={draft.sending.dualAccountEnabled} onChange={(event) => {
                    const dualAccountEnabled = event.currentTarget.checked;
                    edit("sending", { ...draft.sending, dualAccountEnabled });
                    onDualAccountDraftChange(dualAccountEnabled);
                  }} />
                  启用双账号投递
                </label><button type="button" aria-label="双账号投递说明" className="help-button" onClick={() => void confirm({ title: "双账号投递说明", message: "主、次账号按各自等级尽量平分任务。\nLv3 及以上可发送本工具支持的普通弹幕，Lv2 仅可发送普通滚动弹幕，Lv1 仅可发送白色普通滚动弹幕。Lv0 请先答题转正。\nUP 主弹幕仅由等级达到 Lv3 的稿件所有者主账号发送。", confirmLabel: "知道了", cancelLabel: null })}>?</button></div>
                {draft.sending.dualAccountEnabled && <div className="space-y-2">
                  {!secondaryLogin && !secondaryError && <p role="status" className="text-sm">
                    正在检查次账号登录…
                  </p>}
                  {secondaryLogin && <button type="button" className="secondary" disabled={secondaryBusy}
                    aria-haspopup={secondaryLogin?.profile ? undefined : "dialog"} onClick={onSecondaryAction}>
                    {secondaryBusy ? "正在注销…" : secondaryLogin?.profile ? "注销次账号" : "登录次账号"}
                  </button>}
                  {secondaryLogin?.profile?.level === 0 && <p role="status" className="text-sm text-warning">
                    次账号无弹幕发送权限，请先答题转正
                  </p>}
                  {secondaryLogin?.status === "renewal_required" && <p role="status" className="text-sm text-warning">
                    次账号登录已失效，请重新扫码。
                  </p>}
                  {secondaryLogin?.status === "unavailable" && <p role="status" className="text-sm text-warning">
                    暂时无法验证次账号登录。
                  </p>}
                  {secondaryError && <p role="alert" className="text-sm text-danger">{secondaryError}</p>}
                </div>}
                <div className="flex items-center gap-2 text-sm"><label className="flex items-center gap-2">
                  <input type="checkbox" checked={draft.sending.repostNoticeEnabled}
                    onChange={(event) => edit("sending", { ...draft.sending, repostNoticeEnabled: event.currentTarget.checked })} />
                  UP主声明弹幕
                </label><button type="button" aria-label="UP主声明弹幕说明" className="help-button" onClick={() => void confirm({
                  title: "UP主声明弹幕说明",
                  message: "选择后会默认在视频第0.5秒处发送一条顶部的UP主弹幕，内容可以自定义。默认内容见文本框（已创建的项目不会受此影响）",
                  confirmLabel: "知道了", cancelLabel: null,
                })}>?</button></div>
                {draft.sending.repostNoticeEnabled && <div className="field">
                  <div className="relative">
                    <textarea ref={repostNoticeInput} name="repost_notice_text"
                      className="block h-[calc(2.5lh_+_0.5rem_+_1px)] resize-none pt-0.5 pb-3.5"
                      aria-label="UP主声明弹幕内容" aria-invalid={Boolean(noticeError)}
                      aria-describedby={noticeError ? "repost-notice-length repost-notice-error" : "repost-notice-length"}
                      value={draft.sending.repostNoticeText}
                      onChange={(event) => edit("sending", { ...draft.sending, repostNoticeText: event.currentTarget.value })} />
                    <span id="repost-notice-length" className={`pointer-events-none absolute right-4 bottom-0.5 bg-panel text-xs tabular-nums ${
                      noticeLength > REPOST_NOTICE_MAX_LENGTH ? "text-danger" : "text-ink-muted"
                    }`}>{noticeLength}/{REPOST_NOTICE_MAX_LENGTH}</span>
                  </div>
                  {noticeError && <p id="repost-notice-error" role="alert" className="text-sm text-danger">{noticeError.message}</p>}
                </div>}
              </div>}
            </fieldset> : !error && <p className="text-sm">正在读取设置…</p>}
          </section>
        </div>
        <footer className="flex shrink-0 items-center justify-end gap-2 border-t bg-panel px-5 py-3">
          <div className="mr-auto flex items-center gap-2 text-sm"><label className="flex items-center gap-2"><input type="checkbox" checked={yukkuri} disabled={yukkuriChecking} onChange={(event) => void toggleYukkuri(event.currentTarget.checked)} />启用油库里拉绳</label><button type="button" className="help-button" aria-label="油库里拉绳说明" onClick={() => void yukkuriHelp()}>?</button></div>
          {message && <p role="status" className="text-sm text-ink-muted">{message}</p>}
          <button type="button" className="secondary" disabled={saving} onClick={requestExit}>退出</button>
          <button type="submit" className="primary" disabled={!change?.dirty || saving}>{saving ? "正在保存…" : "保存"}</button>
        </footer>
      </form>
    </dialog>
    <dialog ref={confirmExit} aria-labelledby="unsaved-settings-title"
      onCancel={(event) => { event.preventDefault(); if (!saving) confirmExit.current?.close(); }}
      className="w-[calc(100%_-_2rem)] max-w-sm rounded-lg border border-line bg-panel p-5 shadow-xl backdrop:bg-scrim">
      <h2 id="unsaved-settings-title" className="font-semibold">有未保存的更改，是否保存？</h2>
      <div className="mt-5 flex justify-end gap-2">
        <button type="button" className="secondary" disabled={saving} onClick={leave}>退出</button>
        <button type="button" className="primary" disabled={saving} onClick={() => void save(true)}>
          {saving ? "正在保存…" : "保存"}
        </button>
      </div>
    </dialog>
  </>;
}
