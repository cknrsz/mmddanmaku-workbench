import { type ReactNode, useEffect, useRef, useState } from "react";
import {
  ApiError, BilibiliSettings, createSend, getBilibiliSettings, getSendPreview, SendItem,
  SendPreview as Preview, SendPreviewItem, SendReplacement, Task,
} from "../api/workbench";
import { useQuestion } from "../components/QuestionDialog";
import { formatDuration } from "../formatDuration";
import { danmakuColorLabel, danmakuModeLabel } from "./DanmakuAppearance";

const effects = {
  unsupported_mode: "模式不支持", unsupported_color: "颜色不支持", unsupported_font_size: "字号不支持",
};

export function SendAttributes({ item, accountRole = item.account_role }: {
  item: SendItem; accountRole?: SendItem["account_role"];
}) {
  return <span className="text-ink-muted">
    {formatDuration(item.time_ms)} · 字号 {item.font_size} · {danmakuColorLabel(item.color_rgb)} · {danmakuModeLabel(item.mode)}
    {item.checkbox_type === 4 && " · UP 主弹幕"}
    {item.effect_differences.map((effect) => <span key={effect} className="text-warning"> · {effects[effect]}</span>)}
    {accountRole && (accountRole === "secondary" ? " · 次账号发送" : " · 主账号发送")}
  </span>;
}

export function SendPreviewRow({ item }: { item: SendPreviewItem }) {
  return <li className="break-words rounded-md border border-line bg-panel px-3 py-2">
    {item.source_name && <div className="text-xs text-ink-muted">{item.source_name}</div>}
    <div>{item.text}</div><SendAttributes item={item} />
    {item.level_skip && <p className="text-warning">账号等级不足，将跳过该弹幕</p>}
  </li>;
}

export function SendPreviewWarnings({ preview }: {
  preview: Pick<Preview, "level_skip_count" | "uploader_skip_count" | "preload_uses_saved_time">;
}) {
  return <>
    {preview.level_skip_count > 0 && <p role="status" className="font-semibold text-warning">
      账号等级不足，部分弹幕无法发送
    </p>}
    {preview.uploader_skip_count > 0 && <p role="status" className="font-semibold text-warning">
      {preview.preload_uses_saved_time
        ? "当前登录的主账号非该计划任务的账号，UP主弹幕不会被发送"
        : "当前登录的主账号不是目标稿件的所有者，UP主弹幕不会被发送"}。
    </p>}
    {preview.preload_uses_saved_time && <p role="status" className="font-semibold text-warning">
      当前账号无法核对原稿件的定时公开信息，软件无法自动感知稿件改期。
    </p>}
  </>;
}

export function SendPreview({
  projectId, runId, reviewConfirmation, csrf, sendInQueue, publishAt, replaces,
  onSendConflict, onCreated, onUnauthorized, onStale, onReplacementConflict, recordSelector,
}: {
  projectId: string; runId: string; csrf: string;
  recordSelector?: ReactNode;
  reviewConfirmation: string | null;
  sendInQueue: boolean; onSendConflict: () => void;
  publishAt?: number | null;
  replaces?: SendReplacement;
  onReplacementConflict: () => void;
  onCreated: (task: Task) => void; onUnauthorized: () => void; onStale: () => void;
}) {
  const { confirm } = useQuestion();
  const [preview, setPreview] = useState<Preview>();
  const [settings, setSettings] = useState<BilibiliSettings>();
  const [confirmed, setConfirmed] = useState(false);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [settingsError, setSettingsError] = useState("");
  const [settingsLoading, setSettingsLoading] = useState(true);
  const [refresh, setRefresh] = useState(0);
  const [settingsRefresh, setSettingsRefresh] = useState(0);
  const mounted = useRef(false);

  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    let pageCursor: string | undefined;
    async function loadPreview() {
      pageCursor = undefined;
      const first = await getSendPreview(projectId, runId, undefined, controller.signal);
      if (first.review_confirmation !== reviewConfirmation) return first;

      const items = [...first.items];
      let nextCursor = first.next_cursor;
      while (nextCursor && !controller.signal.aborted) {
        pageCursor = nextCursor;
        const page = await getSendPreview(projectId, runId, pageCursor, controller.signal);
        items.push(...page.items);
        nextCursor = page.next_cursor;
      }
      return { ...first, items, next_cursor: nextCursor };
    }
    loadPreview().catch((error: unknown) => {
      if (!controller.signal.aborted && error instanceof ApiError && error.status === 400 && pageCursor) {
        return loadPreview();
      }
      throw error;
    }).then((result) => {
      if (!controller.signal.aborted) setPreview(result);
    }).catch((error: unknown) => {
      if (controller.signal.aborted) return;
      if (error instanceof ApiError && error.status === 401) onUnauthorized();
      else if (error instanceof ApiError && error.status === 400 && pageCursor) onStale();
      else setError(error instanceof Error ? error.message : "读取投递预览失败");
    });
    return () => controller.abort();
  }, [projectId, runId, reviewConfirmation, refresh, onUnauthorized]);

  useEffect(() => {
    const controller = new AbortController();
    setSettingsLoading(true);
    setSettingsError("");
    getBilibiliSettings(controller.signal).then((result) => {
      if (!controller.signal.aborted) {
        setSettings(result);
        setSettingsLoading(false);
      }
    }).catch((error: unknown) => {
      if (controller.signal.aborted) return;
      setSettingsLoading(false);
      if (error instanceof ApiError && error.status === 401) onUnauthorized();
      else setSettingsError(error instanceof Error ? error.message : "读取 B 站账号设置失败");
    });
    return () => controller.abort();
  }, [settingsRefresh, onUnauthorized]);

  const accountId = settings?.configured ? settings.account_id : null;
  const reviewCurrent = !!reviewConfirmation && !!preview &&
    preview.review_confirmation === reviewConfirmation;
  const canSubmit = !sendInQueue && reviewCurrent && !!preview &&
    !!preview.selected_count && !preview.outside_count && !preview.uploader_owner_unknown
    && preview.live_target && !!accountId && confirmed;

  useEffect(() => {
    if (sendInQueue) setConfirmed(false);
  }, [sendInQueue]);

  function reload() {
    setPreview(undefined);
    setSettings(undefined);
    setSettingsLoading(true);
    setConfirmed(false);
    setError("");
    setSettingsError("");
    setRefresh((value) => value + 1);
    setSettingsRefresh((value) => value + 1);
  }

  async function submit(primaryOnly: boolean) {
    if (!canSubmit || !preview || !reviewConfirmation || !accountId || pending) return;
    if (primaryOnly && preview.primary_only_extra_skip_count > 0 && !await confirm({
      title: publishAt ? "是否仅使用主账号预装？" : "是否仅使用主账号发送？",
      message: `主账号等级不足，仅使用主账号会额外跳过 ${preview.primary_only_extra_skip_count} 条弹幕。`,
      confirmLabel: publishAt ? "继续预装" : "继续发送",
    })) return;
    if (preview.duration_mismatch_message && !await confirm({
      title: "是否继续真实投递？", message: preview.duration_mismatch_message, confirmLabel: "继续投递",
    })) return;
    const confirmation = {
      target_cid: preview.target.cid, account_id: accountId,
      primary_level: preview.primary_level,
      secondary_account_id: primaryOnly ? null : preview.secondary_account_id ?? null,
      secondary_level: primaryOnly ? null : preview.secondary_level ?? null,
      ...(primaryOnly ? { primary_only: true } : {}),
      ...(preview.uploader_skip_count ? { skip_uploader_comments: true } : {}),
      ...(preview.preload_uses_saved_time ? { allow_saved_publication_time: true } : {}),
    };
    setPending(true);
    setError("");
    const accountKey = primaryOnly ? `${accountId}:primary-only` : confirmation.secondary_account_id
      ? `${accountId}:${confirmation.secondary_account_id}:${confirmation.secondary_level}` : accountId;
    const storageKey = `danmaku:send:${projectId}:${runId}:${reviewConfirmation}:live:${accountKey}:lv=${confirmation.primary_level}`;
    try {
      const key = sessionStorage.getItem(storageKey) ?? crypto.randomUUID();
      sessionStorage.setItem(storageKey, key);
      const task = await createSend(projectId, runId, reviewConfirmation, key, csrf, confirmation, replaces);
      sessionStorage.removeItem(storageKey);
      if (mounted.current) onCreated(task);
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) onUnauthorized();
      else if (error instanceof ApiError && error.code === "send_active") {
        sessionStorage.removeItem(storageKey);
        setConfirmed(false);
        if (mounted.current) onSendConflict();
      } else if (error instanceof ApiError && error.code === "review_confirmation_changed") {
        sessionStorage.removeItem(storageKey);
        onStale();
      } else if (error instanceof ApiError && error.code === "publication_queue_changed" && replaces) {
        sessionStorage.removeItem(storageKey);
        if (mounted.current) onReplacementConflict();
      } else if (error instanceof ApiError && error.code === "target_confirmation_mismatch") {
        setError("目标分 P 与投递记录不符，请刷新页面后重新确认。");
      } else {
        if (error instanceof ApiError && [
          "bilibili_account_changed", "send_accounts_changed", "send_publication_confirmation_changed",
          "send_uploader_confirmation_changed", "send_uploader_owner_unknown",
        ].includes(error.code ?? "")) {
          sessionStorage.removeItem(storageKey);
          reload();
        }
        setError(error instanceof Error ? error.message : "创建投递失败");
      }
    } finally {
      setPending(false);
    }
  }

  return <section aria-label="投递预览" className="flex min-h-0 flex-1 flex-col items-start gap-3 rounded-lg border border-line bg-canvas p-4 text-sm">
    <div className="flex w-full shrink-0 flex-col-reverse gap-3 lg:flex-row lg:items-start lg:justify-between">
      <div className="min-w-0 flex-1 space-y-2 break-words">
        {error && <p role="alert" className="text-danger">{error}</p>}
        {!preview && (error ? <button className="secondary" onClick={() => {
          setError("");
          setRefresh((value) => value + 1);
        }}>重新读取预览</button> : <p role="status">正在读取投递预览…</p>)}
        {preview && <>
          {(preview.source_parts ?? [preview.source]).map((part, index, parts) => <p key={index}>
            <strong>来源{parts.length > 1 ? index + 1 : ""}</strong>{" "}
            {"bvid" in part
              ? `${part.bvid} P${part.page} · ${part.video_title?.trim() || part.title.trim() || "未记录标题"} · ${formatDuration(part.duration_ms)}`
              : "kind" in part && part.kind === "review" ? part.title
                : "kind" in part && part.kind === "manual" ? `${part.title} · 手动添加`
                  : "kind" in part ? `${part.title} · ${part.format.toUpperCase()} · 片长未知` : `CID ${part.cid} · 片长未知`}
          </p>)}
          {preview.has_notice && <p className="text-warning">已选中 1 条转载公告</p>}
          <p><strong>目标</strong> {preview.target.bvid} P{preview.target.page} · {preview.target.title} · {formatDuration(preview.target.duration_ms)}</p>
          {preview.duration_mismatch_message && <p className="text-warning">
            {preview.duration_mismatch_message}请核对弹幕是否对齐。
          </p>}
          <p>整个运行已选 {preview.selected_count} 条 · 效果不支持将计为失败 {preview.unsupported_count} 条</p>
          <p>重复投递将跳过 {preview.duplicate_count} 条 · 缺少稳定弹幕 ID 将计为失败 {preview.unstable_count} 条</p>
          {preview.outside_count > 0 && <p role="alert" className="text-danger">
            {preview.outside_count} 条已选弹幕超出视频时间轴。请返回审核调整偏移或取消勾选相关条目。
          </p>}
        </>}
      </div>
      {recordSelector && <div className="ml-auto max-w-full shrink-0 self-end lg:self-start">{recordSelector}</div>}
    </div>
    {preview && <>
      {preview.items.length > 0 && <ul
        aria-label={preview.outside_count ? "越界弹幕" : "真实投递已选弹幕"}
        tabIndex={0}
        className="min-h-16 max-h-[36rem] w-full space-y-2 overflow-y-auto overscroll-contain focus-visible:-outline-offset-2">
        {preview.items.map((item) => <SendPreviewRow key={item.item_id} item={item} />)}
      </ul>}
      <div className="w-full shrink-0 space-y-2">
        {!reviewCurrent && <p role="alert" className="text-warning">审核确认已过期，请重新核对。
          <button className="secondary ml-2" onClick={onStale}>刷新审核</button>
        </p>}
        {!preview.live_target && <p>真实投递需要已解析的 B 站目标分 P。</p>}
        {preview.uploader_owner_unknown && <p role="alert" className="text-warning">
          暂时无法核实稿件所有者。请重查归属或返回审核取消勾选 UP 主弹幕。
          <button type="button" className="secondary ml-2" disabled={pending} onClick={reload}>重查归属</button>
          <button type="button" className="secondary ml-2" disabled={pending} onClick={onStale}>返回审核</button>
        </p>}
        {settingsError && <p role="alert" className="text-danger">{settingsError}
          <button type="button" className="secondary ml-2" disabled={pending} onClick={() => {
            setSettings(undefined);
            setSettingsLoading(true);
            setSettingsError("");
            setConfirmed(false);
            setSettingsRefresh((value) => value + 1);
          }}>重试读取账号设置</button>
        </p>}
        {sendInQueue ? <p role="status" className="text-warning">投递任务正在进行，请先取消该投递</p>
          : preview.live_target && (accountId ? <label className="flex items-start gap-2">
          <input type="checkbox" checked={confirmed} disabled={pending} onChange={(event) => setConfirmed(event.currentTarget.checked)} />
          <span>我确认使用 UID {accountId}
            {preview.secondary_account_id && ` 和次账号 UID ${preview.secondary_account_id}`}
            {" "}向 {preview.target.bvid} P{preview.target.page} 发送已选弹幕。</span>
        </label> : <p>{settingsLoading ? "正在读取 B 站账号设置…" :
          settings ? "请在右上角登录 B 站。" : "无法读取 B 站账号设置。"}</p>)}
        <SendPreviewWarnings preview={preview} />
        <div className="flex flex-wrap gap-2">
          <button className="primary" disabled={pending || !canSubmit}
            onClick={() => void submit(false)}>{pending ? "正在创建…" : publishAt ? "确认预装弹幕" : "确认并发送"}</button>
          <button className="secondary" disabled={pending || !canSubmit}
            onClick={() => void submit(true)}>{publishAt ? "使用主账号预装" : "使用主账号发送"}</button>
        </div>
        <p className="text-ink-muted">{publishAt
          ? `预计 ${new Date(publishAt * 1000).toLocaleString("zh-CN")} 公开，${preview.preload_uses_saved_time
            ? "按原定时间晚 5 秒开始投递。"
            : "公开时间前 10 秒核对计划，公开时间后 5 秒开始投递。"}`
          : "投递默认按提交顺序执行。队首暂停时，排队批次仍可插队。"}</p>
      </div>
    </>}
  </section>;
}
