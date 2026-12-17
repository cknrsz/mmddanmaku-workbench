import { ReactNode, useCallback, useEffect, useRef, useState } from "react";
import { ApiError, getGoogleModels, GoogleModel, GoogleThinking, ModelSettings } from "../api/workbench";
import { SettingsDraft, withGoogleCatalog } from "./settingsDraft";

type ModelDraft = SettingsDraft["llm"];
export type EditModelDraft = (edit: (draft: ModelDraft) => ModelDraft, silent?: boolean) => void;

const effortLabels: Record<GoogleThinking, string> = {
  default: "默认", off: "关闭", auto: "自动", minimal: "最低", low: "低", medium: "中", high: "高", xhigh: "最高",
};

function ThinkingFields({ model, effort, select }: {
  model: GoogleModel; effort: GoogleThinking; select: (effort: GoogleThinking) => void;
}) {
  if (model.thinking_mode === "none") return null;
  if (model.thinking_mode === "default") return <p className="text-sm text-ink-muted">思考强度使用 Google 默认设置。</p>;
  const gemma = model.thinking_mode === "gemma";
  const optional = model.thinking_mode === "optional";
  const enabled = effort !== "off";
  const choices = gemma ? model.efforts : model.efforts.filter((option) => option !== "off");
  return <>
    {!gemma && <label className="flex items-center gap-2 text-sm">
      <input type="checkbox" checked={enabled} disabled={!optional}
        onChange={(event) => select(event.currentTarget.checked ? (choices[0] ?? model.default_effort) : "off")} />
      启用思考
      {!optional && <span className="text-warning">此模型要求思考</span>}
    </label>}
    <label className={!gemma && !enabled ? "field opacity-60" : "field"}>{gemma ? "思考" : "思考强度"}
      <select value={gemma || enabled ? effort : choices[0]} disabled={!gemma && !enabled}
        onChange={(event) => select(event.currentTarget.value as GoogleThinking)}>
        {choices.map((option) => <option key={option} value={option}>
          {gemma && option === "high" ? "开启" : effortLabels[option]}
        </option>)}
      </select>
    </label>
  </>;
}

export function GoogleAISettings({ saved, value, edit, csrf, onUnauthorized, keyFields }: {
  saved: ModelSettings; value: ModelDraft; edit: EditModelDraft; csrf: string;
  onUnauthorized: () => void; keyFields: ReactNode;
}) {
  const request = useRef<AbortController>();
  const [activity, setActivity] = useState<{ loading: boolean; message?: string }>();
  const key = value.key.trim();
  const hasKey = saved.google_key_configured;
  const { model, models, effort } = value.google;
  const selected = models?.find((entry) => entry.id === model);

  const load = useCallback((key: string) => {
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setActivity({ loading: true });
    edit((draft) => ({ ...draft, google: { ...draft.google, models: null } }), true);
    getGoogleModels(csrf, key, controller.signal).then(({ models }) => {
      if (controller.signal.aborted) return;
      edit((draft) => draft.provider === "google_ai_studio" && !draft.removeKey && draft.key.trim() === key
        ? { ...draft, google: withGoogleCatalog(draft.google, models) } : draft, true);
      setActivity(undefined);
    }).catch((error: unknown) => {
      if (controller.signal.aborted) return;
      if (error instanceof ApiError && error.status === 401) onUnauthorized();
      setActivity({ loading: false, message: error instanceof Error ? error.message : "无法获取 Google 模型目录" });
    });
  }, [csrf, edit, onUnauthorized]);

  useEffect(() => {
    setActivity(undefined);
    if (!key && hasKey && !value.removeKey) load("");
    return () => request.current?.abort();
  }, [key, hasKey, load, saved.version, value.removeKey]);

  return <>
    <label className="field">模型
      <select name="model" value={model} disabled={!models?.length || value.removeKey}
        onChange={(event) => {
          const next = models?.find((entry) => entry.id === event.currentTarget.value);
          if (next) edit((draft) => ({ ...draft, google: {
            ...draft.google, model: next.id, effort: next.default_effort,
          } }));
        }}>
        <option value="" disabled>请选择模型</option>
        {model && !selected && <option value={model} disabled>{model}{models ? "（不可用）" : ""}</option>}
        {models?.map((entry) => <option key={entry.id} value={entry.id}>{entry.display_name}</option>)}
      </select>
    </label>
    <div className="space-y-4 sm:col-span-2">
      {keyFields}
      {!value.removeKey && <>
        <button type="button" className="secondary" disabled={activity?.loading || (!hasKey && !key)}
          onClick={() => load(key)}>
          {activity?.loading ? "正在获取模型…" : activity?.message ? "重试" : models ? "刷新模型" : "获取模型"}
        </button>
        {activity?.message && <p role="alert" className="text-sm text-danger">{activity.message}</p>}
        {models && model && !selected && <p role="status" className="text-sm text-warning">此模型已不在目录中，请重新选择。</p>}
        {models?.length === 0 && !model && <p role="status" className="text-sm text-ink-muted">当前密钥没有可用于弹幕分析的模型。</p>}
        {selected && effort && <ThinkingFields model={selected} effort={effort}
          select={(effort) => edit((draft) => ({ ...draft, google: { ...draft.google, effort } }))} />}
      </>}
    </div>
  </>;
}
