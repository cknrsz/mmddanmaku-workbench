import { useEffect, useRef, useState } from "react";
import {
  ApiError, createPreset, deletePreset, duplicatePreset, listPresets, listPresetVersions,
  PresetVersionView, PresetView, SubtitlePolicy, updatePreset,
} from "../api/workbench";
import { useQuestion } from "../components/QuestionDialog";
import { showModalDialog } from "../dialogLayer";

export const subtitlePolicyLabels: Record<SubtitlePolicy, string> = {
  required: "必须提供字幕",
  optional: "字幕可选",
  none: "不使用字幕（不外发）",
};

export type ManualPresetFields = {
  goal: string;
  exclude: string;
  keep: string;
  review: string;
};

export type PresetEditorDraft = {
  name: string;
  description: string;
  subtitlePolicy: SubtitlePolicy;
  operations: PresetView["operations"];
  instructions: string;
};

export function hasPresetEditorChanges(saved: PresetEditorDraft, current: PresetEditorDraft): boolean {
  const nameChanged = saved.name.trim() !== current.name.trim();
  const descriptionChanged = saved.description.trim() !== current.description.trim();
  const instructionsChanged = saved.instructions.trim() !== current.instructions.trim();
  const operationsChanged = saved.operations.length !== current.operations.length
    || saved.operations.some((operation, index) => operation !== current.operations[index]);
  return nameChanged || descriptionChanged || instructionsChanged || operationsChanged
    || saved.subtitlePolicy !== current.subtitlePolicy;
}

export const MANUAL_EXAMPLES: ManualPresetFields = {
  goal: "例如：结合提供的字幕内容与时间轴，识别并排除在剧情尚未演到对应节点时，提前泄露后续发展、关键反转、隐藏身份或最终结局的剧透弹幕。",
  exclude: "例如：对照字幕时间轴，排除在剧情尚未演到对应节点时提前泄露后续情节、反转、角色命运或结局的剧透弹幕（含原作设定剧透）。",
  keep: "例如：同步画面的即时吐槽、玩梗、情绪表达、基于当前已播线索的合理猜测等，原则上与剧情无关的内容也应保留。",
  review: "例如：“前方高能”等模糊预警，或拿不准是事后感叹还是提前剧透的弹幕",
};

const EMPTY_MANUAL: ManualPresetFields = { goal: "", exclude: "", keep: "", review: "" };

export function buildManualInstructions(fields: ManualPresetFields): string {
  const sections: string[] = [];
  const entries: [string, string][] = [
    ["任务目标", fields.goal.trim()],
    ["排除", fields.exclude.trim()],
    ["保留", fields.keep.trim()],
    ["待人工核对", fields.review.trim()],
  ];
  for (const [label, value] of entries) {
    if (value) sections.push(`【${label}】\n${value}`);
  }
  return sections.join("\n\n");
}

export function parseManualInstructions(text: string): ManualPresetFields | null {
  const headings = ["任务目标", "排除", "保留", "待人工核对"] as const;
  const pattern = /^【(任务目标|排除|保留|待人工核对)】\s*$/gm;
  const matches = [...text.matchAll(pattern)];
  if (!matches.length) return null;
  const parsed: ManualPresetFields = { ...EMPTY_MANUAL };
  const keyMap: Record<(typeof headings)[number], keyof ManualPresetFields> = {
    "任务目标": "goal",
    "排除": "exclude",
    "保留": "keep",
    "待人工核对": "review",
  };
  for (let i = 0; i < matches.length; i += 1) {
    const heading = matches[i][1] as (typeof headings)[number];
    const start = (matches[i].index ?? 0) + matches[i][0].length;
    const end = i + 1 < matches.length ? matches[i + 1].index ?? text.length : text.length;
    parsed[keyMap[heading]] = text.slice(start, end).trim();
  }
  return parsed;
}

export function buildExternalPrompt(brief: string, subtitlePolicy: SubtitlePolicy): string {
  const subtitleContext = subtitlePolicy === "required"
    ? "同时提供带起止时间的字幕"
    : subtitlePolicy === "optional"
      ? "可能提供带起止时间的字幕"
      : "不提供字幕";
  const hasSubtitles = subtitlePolicy !== "none";
  const ruleCount = hasSubtitles ? 5 : 4;
  const rules = [
    "1. 明确排除的标准：按语义列清要筛掉的类别，附几个典型说法或常见变体（如隐晦表达、谐音词、特定类型）。",
    "2. 保留标准与例外：明确哪些容易被误伤但必须保留的弹幕（如正常剧情讨论、引用台词吐槽、作品内梗）。",
    "3. 混合内容的优先级：当一条弹幕一半正常、一半沾边排除条件时，明确是「沾边即排除」还是「按主要意图判断」。",
    "4. 交人工核对的边界：明确什么模糊情况不要强行二选一，直接交由人工核对并用一句话简述拿不准的原因（不超过 120 字）。",
  ];
  if (hasSubtitles) {
    rules.push("5. 时间与字幕用法：明确如何结合同期或前后字幕语境、时间先后以及相邻弹幕连续性进行判断。");
  }
  const requirement = brief.trim() || "（我暂未填写具体筛选需求，请先直接询问我想筛掉或保留哪类弹幕。）";

  return [
    "我现在要对视频的弹幕进行基于大语言模型的内容筛选，你来帮助我对视频弹幕筛选规则进行设计。请根据我在文末提供的需求（或现有草稿），帮我编写一段纯自然语言的筛选规则。",
    "",
    "【软件运行背景】",
    "- 软件运行时会自动在规则前后拼接固定系统外壳，负责防提示词注入、禁止修改原弹幕，并约束下游模型按固定协议输出「保留 / 排除 / 待人工核对」、简短理由（最多 120 字）以及字幕引用。",
    "- 因此，最终规则只需写纯业务判断逻辑，严禁包含 JSON 输出格式、字段名、返回示例或模型/接口配置。",
    `- 运行时下游模型会收到带出现时间（毫秒）的弹幕列表（${subtitleContext}）。`,
    "",
    "【交互方式：先判断，必要时再追问】",
    "1. 如果我还没有填写具体需求，请先直接询问我想筛掉或保留哪类弹幕。",
    "2. 先判断我的需求是否已经足够清晰、边界明确：",
    "   - 若需求本身足够简单明确（无明显主观分歧），直接输出最终规则。",
    "   - 若存在会明显影响误杀率或筛选口径的模糊边界，**先不要输出完整规则**，仅提出 2–4 个简短的边界问题（每个问题可附带简短选项或推荐默认值，方便我快速回复）；等我确认后再输出最终规则。",
    "",
    "【最终规则要求】",
    `输出最终规则时，请使用精炼自然的中文（4000 字以内，建议 200–800 字），放在单个纯文本代码块中方便我一键复制，涵盖以下 ${ruleCount} 点：`,
    ...rules,
    "",
    "【我的筛选需求】",
    requirement,
  ].join("\n");
}

type EditorMeta = {
  name: string;
  description: string;
  subtitlePolicy: SubtitlePolicy;
};

type Mode =
  | "view"
  | "create-manual"
  | "create-llm-brief"
  | "create-llm-paste";

function metaFromPreset(preset: PresetView): EditorMeta {
  return {
    name: preset.name,
    description: preset.description,
    subtitlePolicy: preset.subtitle_policy,
  };
}

export function PresetDialog({
  csrf, initialPresetId, onClose, onChanged, onUnauthorized,
}: {
  csrf: string;
  initialPresetId?: string;
  onClose: () => void;
  onChanged: (selectedId?: string) => void;
  onUnauthorized: () => void;
}) {
  const { confirm } = useQuestion();
  const dialog = useRef<HTMLDialogElement>(null);
  const modeChooserDialog = useRef<HTMLDialogElement>(null);
  const promptPreviewDialog = useRef<HTMLDialogElement>(null);

  const [presets, setPresets] = useState<PresetView[]>([]);
  const [selectedId, setSelectedId] = useState<string>(initialPresetId ?? "");
  const [mode, setMode] = useState<Mode>("view");
  const [showModeChooser, setShowModeChooser] = useState(false);

  const [meta, setMeta] = useState<EditorMeta>({ name: "", description: "", subtitlePolicy: "optional" });
  const [manualFields, setManualFields] = useState<ManualPresetFields>({ ...EMPTY_MANUAL });
  const [freeInstructions, setFreeInstructions] = useState("");
  const [editingStructured, setEditingStructured] = useState(false);
  const [editorBaseline, setEditorBaseline] = useState<PresetEditorDraft | null>(null);

  const [llmBrief, setLlmBrief] = useState("");
  const [generatedPrompt, setGeneratedPrompt] = useState("");
  const [showPromptDialog, setShowPromptDialog] = useState(false);
  const [copyStatus, setCopyStatus] = useState("");

  const [versions, setVersions] = useState<PresetVersionView[]>([]);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    showModalDialog(dialog.current);
  }, []);

  useEffect(() => {
    const chooser = modeChooserDialog.current;
    if (!chooser) return;
    if (showModeChooser && !chooser.open) showModalDialog(chooser);
    else if (!showModeChooser && chooser.open) chooser.close();
  }, [showModeChooser]);

  useEffect(() => {
    const promptDlg = promptPreviewDialog.current;
    if (!promptDlg) return;
    if (showPromptDialog && !promptDlg.open) showModalDialog(promptDlg);
    else if (!showPromptDialog && promptDlg.open) promptDlg.close();
  }, [showPromptDialog]);

  function report(err: unknown) {
    if (err instanceof ApiError && err.status === 401) onUnauthorized();
    else setError(err instanceof Error ? err.message : "操作失败");
  }

  function applySelectedToEditor(target: PresetView) {
    setMeta(metaFromPreset(target));
    const parsed = parseManualInstructions(target.instructions);
    let baselineInstructions: string;
    if (parsed) {
      setEditingStructured(true);
      setManualFields(parsed);
      setFreeInstructions(target.instructions);
      baselineInstructions = buildManualInstructions(parsed);
    } else {
      setEditingStructured(false);
      setManualFields({ ...EMPTY_MANUAL });
      setFreeInstructions(target.instructions);
      baselineInstructions = target.instructions.trim();
    }
    setEditorBaseline({
      name: target.name,
      description: target.description,
      subtitlePolicy: target.subtitle_policy,
      operations: ["filter"],
      instructions: baselineInstructions,
    });
  }

  async function reloadList(preferredId?: string) {
    setLoading(true);
    setError("");
    try {
      const items = await listPresets(false);
      setPresets(items);
      const targetId = preferredId && items.some((item) => item.id === preferredId)
        ? preferredId
        : items.find((item) => item.id === selectedId)?.id ?? items[0]?.id ?? "";
      setSelectedId(targetId);
      const target = items.find((item) => item.id === targetId);
      if (target && mode === "view") {
        applySelectedToEditor(target);
      }
    } catch (err) {
      report(err);
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    void reloadList(initialPresetId);
  }, []);

  const selected = presets.find((item) => item.id === selectedId);

  useEffect(() => {
    if (mode !== "view" || !selected) {
      setVersions([]);
      return;
    }
    applySelectedToEditor(selected);
    const controller = new AbortController();
    listPresetVersions(selected.id, controller.signal).then((items) => {
      if (!controller.signal.aborted) setVersions(items);
    }).catch((err: unknown) => {
      if (!controller.signal.aborted && err instanceof ApiError && err.status === 401) onUnauthorized();
    });
    return () => controller.abort();
  }, [selected?.id, selected?.current_version, mode]);

  function resetDrafts() {
    setMeta({ name: "", description: "", subtitlePolicy: "optional" });
    setManualFields({ ...EMPTY_MANUAL });
    setFreeInstructions("");
    setLlmBrief("");
    setGeneratedPrompt("");
    setCopyStatus("");
  }

  function chooseNewMode(target: "manual" | "llm") {
    setShowModeChooser(false);
    setError("");
    setNotice("");
    resetDrafts();
    setMode(target === "manual" ? "create-manual" : "create-llm-brief");
  }

  function selectItem(item: PresetView) {
    setError("");
    setNotice("");
    setMode("view");
    setSelectedId(item.id);
    applySelectedToEditor(item);
  }

  async function copyText(text: string) {
    try {
      await navigator.clipboard.writeText(text);
      setCopyStatus("已自动复制到剪贴板，可直接粘贴给常用大模型。");
    } catch {
      setCopyStatus("未能自动写入剪贴板，请手动复制下方提示词。");
    }
  }

  async function openPromptModal() {
    setError("");
    const prompt = buildExternalPrompt(llmBrief, meta.subtitlePolicy);
    setGeneratedPrompt(prompt);
    setShowPromptDialog(true);
    await copyText(prompt);
  }

  function activeInstructions(): string {
    if (mode === "create-manual" || (mode === "view" && editingStructured)) {
      return buildManualInstructions(manualFields);
    }
    return freeInstructions.trim();
  }

  async function saveNewPreset() {
    const instructions = activeInstructions();
    if (busy || !meta.name.trim() || !instructions) return;
    setError("");
    setNotice("");
    setBusy(true);
    try {
      const created = await createPreset({
        name: meta.name,
        description: meta.description,
        operations: ["filter"],
        subtitle_policy: meta.subtitlePolicy,
        instructions,
      }, csrf);
      setMode("view");
      await reloadList(created.id);
      onChanged(created.id);
      setNotice("已创建预设 v1");
    } catch (err) {
      report(err);
    } finally {
      setBusy(false);
    }
  }

  async function saveVersion() {
    const instructions = activeInstructions();
    if (busy || !selected || selected.builtin || !instructions || !hasChanges) return;
    setError("");
    setNotice("");
    setBusy(true);
    try {
      const updated = await updatePreset(selected.id, {
        name: meta.name,
        description: meta.description,
        operations: ["filter"],
        subtitle_policy: meta.subtitlePolicy,
        instructions,
        expected_version: selected.current_version,
      }, csrf);
      await reloadList(updated.id);
      onChanged(updated.id);
      setNotice(`已保存为 v${updated.current_version}`);
    } catch (err) {
      report(err);
      if (err instanceof ApiError && err.code === "version_conflict") {
        await reloadList(selected.id);
      }
    } finally {
      setBusy(false);
    }
  }

  async function duplicateSelected(version?: number) {
    if (busy || !selected) return;
    setError("");
    setNotice("");
    setBusy(true);
    try {
      const copy = await duplicatePreset(selected.id, csrf, version ? { version } : undefined);
      setMode("view");
      await reloadList(copy.id);
      onChanged(copy.id);
      setNotice(`已复制为「${copy.name}」`);
    } catch (err) {
      report(err);
    } finally {
      setBusy(false);
    }
  }

  async function deleteSelected() {
    if (busy || !selected || selected.builtin) return;
    if (!await confirm({
      title: `永久删除预设「${selected.name}」？`,
      message: "删除后预设将永久消失，无法恢复。已创建的分析记录和历史任务不受影响。",
      confirmLabel: "删除预设",
      danger: true,
    })) return;
    setError("");
    setNotice("");
    setBusy(true);
    try {
      await deletePreset(selected.id, csrf);
      await reloadList();
      onChanged();
      setNotice("预设已删除");
    } catch (err) {
      report(err);
    } finally {
      setBusy(false);
    }
  }

  const instructionsValid = activeInstructions().length > 0;
  const hasChanges = editorBaseline !== null && hasPresetEditorChanges(editorBaseline, {
    name: meta.name,
    description: meta.description,
    subtitlePolicy: meta.subtitlePolicy,
    operations: ["filter"],
    instructions: activeInstructions(),
  });

  return <>
    <dialog ref={dialog} aria-labelledby="preset-dialog-title" onCancel={(e) => { e.preventDefault(); onClose(); }}
      className="size-[min(58rem,calc(100dvw_-_2rem),calc(100dvh_-_2rem))] max-h-none max-w-none overflow-hidden rounded-xl border border-line bg-panel p-0 text-ink shadow-xl backdrop:bg-scrim">
      <div className="flex h-full flex-col">
        <header className="flex shrink-0 items-center justify-between border-b px-5 py-3">
          <h2 id="preset-dialog-title" className="text-lg font-semibold">LLM分析预设</h2>
          <button type="button" aria-label="关闭预设管理" className="secondary px-2.5 text-lg leading-none"
            onClick={onClose}>×</button>
        </header>
        <div className="grid min-h-0 flex-1 md:grid-cols-[16rem_minmax(0,1fr)]">
          <aside className="flex min-h-0 flex-col gap-2 border-b p-3 md:border-r md:border-b-0">
            <button type="button" className="primary w-full text-sm" disabled={busy}
              onClick={() => setShowModeChooser(true)}>新建预设</button>
            <ul className="min-h-0 flex-1 space-y-1 overflow-y-auto text-sm">
              {loading && <li className="text-xs text-ink-muted">正在读取…</li>}
              {presets.map((item) => (
                <li key={item.id}>
                  <button type="button"
                    className={`w-full rounded-md border px-2.5 py-2 text-left transition ${
                      mode === "view" && item.id === selectedId
                        ? "border-accent bg-panel-muted font-medium"
                        : "border-transparent hover:bg-panel-muted"
                    }`}
                    onClick={() => selectItem(item)}>
                    <div className="truncate">{item.name}</div>
                    <div className="mt-0.5 text-xs text-ink-muted">
                      {item.builtin ? "内置" : `v${item.current_version}`}
                    </div>
                  </button>
                </li>
              ))}
            </ul>
          </aside>

          <div className="min-h-0 overflow-y-auto p-4 text-sm space-y-4">
            {error && <p role="alert" className="whitespace-pre-wrap text-danger">{error}</p>}
            {notice && <p role="status" className="text-success">{notice}</p>}

            {mode === "view" && selected?.builtin ? (
              <div className="space-y-3">
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div>
                    <h3 className="text-base font-semibold">{selected.name}</h3>
                    <p className="text-xs text-ink-muted">
                      内置预设 · v{selected.current_version} · {subtitlePolicyLabels[selected.subtitle_policy]}
                    </p>
                  </div>
                  <button type="button" className="primary" disabled={busy} onClick={() => void duplicateSelected()}>
                    复制为新预设
                  </button>
                </div>
                <p className="text-ink-muted">{selected.description}</p>
                <div>
                  <div className="mb-1 font-medium">规则说明</div>
                  <pre className="whitespace-pre-wrap break-words rounded-md border border-line bg-panel-muted p-3 text-xs leading-relaxed">
                    {selected.instructions}
                  </pre>
                </div>
              </div>
            ) : mode === "create-llm-brief" ? (
              <div className="space-y-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <h3 className="text-base font-semibold">新建预设 · LLM辅助填写</h3>
                  <button type="button" className="secondary text-xs" onClick={() => setShowModeChooser(true)}>
                    切换创建方式
                  </button>
                </div>
                <div className="grid gap-3 sm:grid-cols-2">
                  <label className="field">预设名称
                    <input type="text" maxLength={80} placeholder="例如：去掉剧透弹幕"
                      value={meta.name} onChange={(e) => setMeta({ ...meta, name: e.currentTarget.value })} />
                  </label>
                  <label className="field">字幕要求
                    <select value={meta.subtitlePolicy}
                      onChange={(e) => setMeta({ ...meta, subtitlePolicy: e.currentTarget.value as SubtitlePolicy })}>
                      <option value="optional">字幕可选</option>
                      <option value="required">必须提供字幕</option>
                      <option value="none">不使用字幕（不外发）</option>
                    </select>
                  </label>
                </div>
                <label className="field">用途说明（可选，非提示词）
                  <input type="text" maxLength={200}
                    placeholder="例如：识别视频中提前泄露后续剧情、反转或结局的弹幕"
                    value={meta.description}
                    onChange={(e) => setMeta({ ...meta, description: e.currentTarget.value })} />
                </label>
                <label className="field">想筛选的内容（简要描述即可）
                  <textarea rows={5} maxLength={2000}
                    placeholder="例如：我想将弹幕中的剧透内容去掉"
                    value={llmBrief}
                    onChange={(e) => setLlmBrief(e.currentTarget.value)} />
                </label>
                <div className="flex flex-wrap gap-2">
                  <button type="button" className="primary" disabled={busy}
                    onClick={() => void openPromptModal()}>生成提示词</button>
                  <button type="button" className="secondary" disabled={busy}
                    onClick={() => setMode("create-llm-paste")}>直接前往粘贴筛选规则</button>
                </div>
              </div>
            ) : mode === "create-llm-paste" ? (
              <div className="space-y-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <h3 className="text-base font-semibold">新建预设 · 粘贴筛选规则</h3>
                  <button type="button" className="secondary text-xs" onClick={() => setMode("create-llm-brief")}>
                    返回修改简要需求
                  </button>
                </div>
                <div className="grid gap-3 sm:grid-cols-2">
                  <label className="field">预设名称
                    <input type="text" maxLength={80} placeholder="例如：去掉剧透弹幕"
                      value={meta.name} onChange={(e) => setMeta({ ...meta, name: e.currentTarget.value })} />
                  </label>
                  <label className="field">字幕要求
                    <select value={meta.subtitlePolicy}
                      onChange={(e) => setMeta({ ...meta, subtitlePolicy: e.currentTarget.value as SubtitlePolicy })}>
                      <option value="optional">字幕可选</option>
                      <option value="required">必须提供字幕</option>
                      <option value="none">不使用字幕（不外发）</option>
                    </select>
                  </label>
                </div>
                <label className="field">用途说明（可选，非提示词）
                  <input type="text" maxLength={200}
                    placeholder="例如：识别视频中提前泄露后续剧情、反转或结局的弹幕"
                    value={meta.description}
                    onChange={(e) => setMeta({ ...meta, description: e.currentTarget.value })} />
                </label>
                <label className="field">筛选规则（请将大模型生成的纯自然语言规则粘贴至此处）
                  <textarea rows={9} maxLength={4000}
                    placeholder="将外部大模型生成的筛选规则正文粘贴至此处（纯自然语言，无需包含 JSON 格式要求）。"
                    value={freeInstructions}
                    onChange={(e) => setFreeInstructions(e.currentTarget.value)} />
                </label>
                <div className="flex flex-wrap gap-2">
                  <button type="button" className="primary"
                    disabled={busy || !meta.name.trim() || !instructionsValid}
                    onClick={() => void saveNewPreset()}>保存新预设</button>
                  <button type="button" className="secondary" disabled={busy}
                    onClick={() => void openPromptModal()}>重新查看提示词</button>
                </div>
              </div>
            ) : mode === "create-manual" || (mode === "view" && selected && !selected.builtin) ? (
              <div className="space-y-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <h3 className="text-base font-semibold">
                    {mode === "create-manual" ? "新建预设 · 自行编辑" : `${selected?.name} · v${selected?.current_version}`}
                  </h3>
                  {mode === "create-manual" && (
                    <button type="button" className="secondary text-xs" onClick={() => setShowModeChooser(true)}>
                      切换创建方式
                    </button>
                  )}
                </div>
                <div className="grid gap-3 sm:grid-cols-2">
                  <label className="field">预设名称
                    <input type="text" maxLength={80} placeholder="例如：去掉剧透弹幕"
                      value={meta.name} onChange={(e) => setMeta({ ...meta, name: e.currentTarget.value })} />
                  </label>
                  <label className="field">字幕要求
                    <select value={meta.subtitlePolicy}
                      onChange={(e) => setMeta({ ...meta, subtitlePolicy: e.currentTarget.value as SubtitlePolicy })}>
                      <option value="optional">字幕可选</option>
                      <option value="required">必须提供字幕</option>
                      <option value="none">不使用字幕（不外发）</option>
                    </select>
                  </label>
                </div>
                <label className="field">用途说明（可选，非提示词）
                  <input type="text" maxLength={200}
                    placeholder="例如：识别视频中提前泄露后续剧情、反转或结局的弹幕"
                    value={meta.description}
                    onChange={(e) => setMeta({ ...meta, description: e.currentTarget.value })} />
                </label>

                {mode === "create-manual" || editingStructured ? (
                  <div className="space-y-3">
                    <label className="field">任务目标
                      <textarea rows={3} maxLength={1000} placeholder={MANUAL_EXAMPLES.goal}
                        value={manualFields.goal}
                        onChange={(e) => setManualFields({ ...manualFields, goal: e.currentTarget.value })} />
                    </label>
                    <fieldset className="space-y-2 rounded-md border border-line bg-panel-muted p-3">
                      <legend className="px-1 text-sm font-medium">筛选规则</legend>
                      <label className="field">排除
                        <textarea className="bg-canvas" rows={3} maxLength={1200} placeholder={MANUAL_EXAMPLES.exclude}
                          value={manualFields.exclude}
                          onChange={(e) => setManualFields({ ...manualFields, exclude: e.currentTarget.value })} />
                      </label>
                      <label className="field">保留
                        <textarea className="bg-canvas" rows={3} maxLength={1200} placeholder={MANUAL_EXAMPLES.keep}
                          value={manualFields.keep}
                          onChange={(e) => setManualFields({ ...manualFields, keep: e.currentTarget.value })} />
                      </label>
                      <label className="field">待人工核对
                        <textarea className="bg-canvas" rows={2} maxLength={800} placeholder={MANUAL_EXAMPLES.review}
                          value={manualFields.review}
                          onChange={(e) => setManualFields({ ...manualFields, review: e.currentTarget.value })} />
                      </label>
                    </fieldset>
                  </div>
                ) : (
                  <label className="field">筛选规则
                    <textarea rows={8} maxLength={4000} value={freeInstructions}
                      onChange={(e) => setFreeInstructions(e.currentTarget.value)} />
                  </label>
                )}

                <div className="flex flex-wrap gap-2">
                  {mode === "create-manual" ? (
                    <button type="button" className="primary"
                      disabled={busy || !meta.name.trim() || !instructionsValid}
                      onClick={() => void saveNewPreset()}>保存新预设</button>
                  ) : (
                    <>
                      <button type="button" className="primary"
                        disabled={busy || !meta.name.trim() || !instructionsValid || !hasChanges}
                        onClick={() => void saveVersion()}>保存为新版本</button>
                      <button type="button" className="secondary" disabled={busy}
                        onClick={() => void duplicateSelected()}>复制为新预设</button>
                      <button type="button"
                        className="secondary border-danger-line text-danger hover:bg-danger-tint"
                        disabled={busy} onClick={() => void deleteSelected()}>删除预设</button>
                    </>
                  )}
                </div>

                {mode === "view" && versions.length > 0 && (
                  <details className="rounded-md border border-line p-3">
                    <summary className="cursor-pointer font-medium">历史版本（共 {versions.length} 版）</summary>
                    <ul className="mt-2 space-y-2 text-xs">
                      {versions.map((ver) => (
                        <li key={ver.version} className="rounded border border-line bg-panel-muted p-2 space-y-1">
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <span className="font-medium">v{ver.version} · {subtitlePolicyLabels[ver.spec.subtitle_policy]}</span>
                            <button type="button" className="secondary px-2 py-0.5 text-xs" disabled={busy}
                              onClick={() => void duplicateSelected(ver.version)}>从该版本复制</button>
                          </div>
                          <p className="line-clamp-3 whitespace-pre-wrap text-ink-muted">{ver.spec.instructions}</p>
                        </li>
                      ))}
                    </ul>
                  </details>
                )}
              </div>
            ) : (
              <p className="text-ink-muted">请选择预设，或点击左上角新建预设。</p>
            )}
          </div>
        </div>
      </div>
    </dialog>

    <dialog ref={modeChooserDialog} aria-labelledby="preset-mode-title"
      onCancel={(e) => { e.preventDefault(); setShowModeChooser(false); }}
      className="w-[min(34rem,calc(100dvw_-_2rem))] rounded-xl border border-line bg-panel p-5 text-ink shadow-xl backdrop:bg-scrim">
      <div className="space-y-4 text-sm">
        <h3 id="preset-mode-title" className="text-base font-semibold">新建预设</h3>
        <p className="font-medium">请选择新建预设的方式，即想要如何描述需求</p>
        <div className="space-y-2 rounded-md border border-line bg-panel-muted p-3 text-ink-secondary">
          <p><strong className="text-ink">自行编辑：</strong>用自然语言描述希望LLM如何对弹幕进行分析（完善接下来出现的表单）。适合较简单的需求，或对编写提示词，处理边界条件有把握</p>
          <p><strong className="text-ink">LLM辅助填写：</strong>先简单描述需求，随后系统会生成一段提示词，请将其自行发给常用的大模型，让大模型帮完善需求后再将提示词粘贴至此处。适合较复杂的LLM分析需求。</p>
        </div>
        <div className="flex flex-wrap justify-end gap-2">
          <button type="button" className="secondary" onClick={() => setShowModeChooser(false)}>取消</button>
          <button type="button" className="secondary" onClick={() => chooseNewMode("manual")}>自行编辑</button>
          <button type="button" className="primary" onClick={() => chooseNewMode("llm")}>LLM辅助填写</button>
        </div>
      </div>
    </dialog>

    <dialog ref={promptPreviewDialog} aria-labelledby="preset-prompt-title"
      onCancel={(e) => { e.preventDefault(); setShowPromptDialog(false); }}
      className="w-[min(46rem,calc(100dvw_-_2rem))] max-h-[calc(100dvh_-_2rem)] rounded-xl border border-line bg-panel p-5 text-ink shadow-xl backdrop:bg-scrim">
      <div className="flex max-h-[calc(100dvh_-_6rem)] flex-col gap-3 text-sm">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 id="preset-prompt-title" className="text-base font-semibold">生成的提示词</h3>
          {copyStatus && <span className="text-xs text-success">{copyStatus}</span>}
        </div>
        <pre className="min-h-0 flex-1 overflow-auto whitespace-pre-wrap break-words rounded-md border border-line bg-panel-muted p-3 text-xs leading-relaxed">
          {generatedPrompt}
        </pre>
        <div className="flex flex-wrap justify-end gap-2">
          <button type="button" className="secondary" onClick={() => setShowPromptDialog(false)}>取消</button>
          <button type="button" className="secondary" onClick={() => void copyText(generatedPrompt)}>重新复制</button>
          <button type="button" className="primary" onClick={() => {
            setShowPromptDialog(false);
            setMode("create-llm-paste");
          }}>前往粘贴筛选规则</button>
        </div>
      </div>
    </dialog>
  </>;
}
