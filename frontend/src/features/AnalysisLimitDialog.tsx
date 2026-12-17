import { useEffect, useRef, useState } from "react";
import { AnalysisPreflightResponse } from "../api/workbench";
import { showModalDialog } from "../dialogLayer";

function fmt(value: number) {
  return value.toLocaleString("zh-CN");
}

const limitSourceLabels: Record<AnalysisPreflightResponse["limit_source"], string> = {
  provider_catalog: "模型目录参数",
  known_model: "已知模型规格",
  conservative_default: "保守默认容量",
};

export function AnalysisLimitDialog({
  preflight,
  onBatch,
  onForceSingle,
  onCancel,
}: {
  preflight: AnalysisPreflightResponse;
  onBatch: () => void;
  onForceSingle: () => void;
  onCancel: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [confirmForce, setConfirmForce] = useState(false);

  useEffect(() => {
    const element = dialog.current;
    showModalDialog(element);
    return () => element?.close();
  }, []);

  return (
    <dialog
      ref={dialog}
      aria-labelledby="analysis-limit-title"
      onCancel={(event) => {
        event.preventDefault();
        if (confirmForce) setConfirmForce(false);
        else onCancel();
      }}
      className="w-[calc(100%_-_2rem)] max-w-lg rounded-xl border border-line bg-panel p-5 text-ink shadow-xl backdrop:bg-scrim"
    >
      {!confirmForce ? (
        <div className="space-y-4">
          <h2 id="analysis-limit-title" className="text-base font-semibold text-ink">
            预计输出或上下文可能超出模型上限
          </h2>
          <div className="space-y-2 rounded-lg border border-line bg-panel-muted p-3 text-sm">
            <div className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1">
              <span className="text-ink-muted">当前模型</span>
              <span className="break-all font-medium">{preflight.model}</span>
              <span className="text-ink-muted">待处理弹幕</span>
              <span>{fmt(preflight.item_count)} 条</span>
              <span className="text-ink-muted">输入 Token</span>
              <span>
                {fmt(preflight.input_tokens)}（{preflight.input_source === "provider_api" ? "官方 Token 计算器" : "本地校准估算"}）
              </span>
              <span className="text-ink-muted">预计输出</span>
              <span>
                约 {fmt(preflight.estimated_output_tokens)} tokens
                <span className="ml-1 text-xs text-ink-muted">
                  （格式 JSON 约 {fmt(preflight.estimated_json_output_tokens)}
                  {preflight.estimated_thinking_tokens > 0
                    ? ` + 思考预留约 ${fmt(preflight.estimated_thinking_tokens)}`
                    : ""}）
                </span>
              </span>
              <span className="text-ink-muted">模型上限</span>
              <span>
                输出 {fmt(preflight.output_limit)} / 上下文 {fmt(preflight.context_limit)}
                <span className="ml-1 text-xs text-ink-muted">（{limitSourceLabels[preflight.limit_source]}）</span>
              </span>
              <span className="text-ink-muted">分批建议</span>
              <span>
                分为 {preflight.recommended_batch_count} 批送入
                {preflight.recommended_batch_item_limit
                  ? `（每批最多约 ${fmt(preflight.recommended_batch_item_limit)} 条）`
                  : ""}
              </span>
            </div>
          </div>
          {preflight.warnings.length > 0 && (
            <ul className="space-y-1 text-sm text-warning">
              {preflight.warnings.map((warning) => (
                <li key={warning}>{warning}</li>
              ))}
            </ul>
          )}
          <p className="text-sm text-ink-body">
            建议选择「分批送入」以避免输出截断并支持断点恢复，或取消后在右上角设置中更换容量更大的模型。
          </p>
          <div className="flex flex-wrap justify-end gap-2 pt-1">
            <button type="button" className="secondary" onClick={onCancel}>
              取消 / 换模型
            </button>
            <button type="button" className="danger" onClick={() => setConfirmForce(true)}>
              强制开始
            </button>
            <button type="button" className="primary" onClick={onBatch}>
              分批送入（推荐）
            </button>
          </div>
        </div>
      ) : (
        <div className="space-y-4">
          <h2 id="analysis-limit-title" className="text-base font-semibold text-danger">
            确认强制整批开始？
          </h2>
          <p className="whitespace-pre-wrap text-sm text-ink-body">
            当前任务预计输出约 {fmt(preflight.estimated_output_tokens)} tokens（模型单次输出上限为{" "}
            {fmt(preflight.output_limit)} tokens），强行整批一次性送入极可能触发输出截断、JSON
            不完整或超限失败，且已消耗的模型额度无法退回。
          </p>
          <div className="flex flex-wrap justify-end gap-2 pt-1">
            <button type="button" className="secondary" onClick={() => setConfirmForce(false)}>
              返回选择
            </button>
            <button type="button" className="danger" onClick={onForceSingle}>
              确认强制整批开始
            </button>
          </div>
        </div>
      )}
    </dialog>
  );
}
