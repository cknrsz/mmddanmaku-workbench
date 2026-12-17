import { renderToStaticMarkup } from "react-dom/server";
import { expect, it } from "vitest";
import { QuestionProvider } from "../src/components/QuestionDialog";
import {
  buildExternalPrompt, buildManualInstructions, hasPresetEditorChanges, MANUAL_EXAMPLES, parseManualInstructions,
  PresetDialog, PresetEditorDraft,
} from "../src/features/PresetDialog";

it("builds and parses structured manual filter instructions", () => {
  const fields = {
    goal: "去掉剧透弹幕",
    exclude: "提前剧透后续反转或结局",
    keep: "正常吐槽和玩梗",
    review: "模糊预警",
  };
  const combined = buildManualInstructions(fields);
  expect(combined).toContain("【任务目标】\n去掉剧透弹幕");
  expect(combined).toContain("【排除】\n提前剧透后续反转或结局");
  expect(combined).toContain("【保留】\n正常吐槽和玩梗");
  expect(combined).toContain("【待人工核对】\n模糊预警");
  expect(parseManualInstructions(combined)).toEqual(fields);
  expect(parseManualInstructions("自由编辑的自然语言规则")).toBeNull();
  expect(MANUAL_EXAMPLES.goal).toContain("例如：");
});

it("generates pure natural-language external LLM prompts tailored by subtitle policy", () => {
  const required = buildExternalPrompt("我想将弹幕中的剧透内容去掉", "required");
  expect(required).toContain("同时提供带起止时间的字幕");
  expect(required).toContain("涵盖以下 5 点");
  expect(required).toContain("5. 时间与字幕用法");
  expect(required).toContain("严禁包含 JSON 输出格式");
  expect(required).toContain("【我的筛选需求】\n我想将弹幕中的剧透内容去掉");

  const optional = buildExternalPrompt("过滤广告", "optional");
  expect(optional).toContain("可能提供带起止时间的字幕");
  expect(optional).toContain("涵盖以下 5 点");

  const none = buildExternalPrompt("", "none");
  expect(none).toContain("不提供字幕");
  expect(none).toContain("涵盖以下 4 点");
  expect(none).not.toContain("5. 时间与字幕用法");
  expect(none).toContain("先直接询问我想筛掉或保留哪类弹幕");
});

it("only marks a preset as changed when a saved field has a real modification", () => {
  const saved: PresetEditorDraft = {
    name: "筛选广告",
    description: "排除广告和引流信息",
    subtitlePolicy: "none",
    operations: ["filter"],
    instructions: "排除明确的广告。",
  };
  expect(hasPresetEditorChanges(saved, saved)).toBe(false);
  expect(hasPresetEditorChanges(saved, {
    ...saved,
    name: ` ${saved.name} `,
    description: ` ${saved.description} `,
    instructions: ` ${saved.instructions} `,
  })).toBe(false);

  for (const changed of [
    { ...saved, name: "筛选引流" },
    { ...saved, description: "只排除广告" },
    { ...saved, subtitlePolicy: "optional" as const },
    { ...saved, operations: [] },
    { ...saved, instructions: "排除明确的广告和引流信息。" },
  ]) {
    expect(hasPresetEditorChanges(saved, changed)).toBe(true);
  }
  expect(hasPresetEditorChanges(saved, { ...saved, instructions: saved.instructions })).toBe(false);
});

it("renders PresetDialog without import, disabled-preset toggle, or read-only wording", () => {
  const html = renderToStaticMarkup(
    <QuestionProvider>
      <PresetDialog csrf="synthetic" onClose={() => undefined} onChanged={() => undefined} onUnauthorized={() => undefined} />
    </QuestionProvider>,
  );
  expect(html).toContain("LLM分析预设");
  expect(html).toContain("新建预设");
  expect(html).toContain("请选择新建预设的方式，即想要如何描述需求");
  expect(html).not.toContain("导入");
  expect(html).not.toContain("只读");
  expect(html).not.toContain("显示已停用预设");
});
