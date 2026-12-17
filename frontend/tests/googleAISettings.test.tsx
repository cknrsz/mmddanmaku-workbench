import { renderToStaticMarkup } from "react-dom/server";
import { expect, it } from "vitest";
import { GoogleModel, SettingsView } from "../src/api/workbench";
import { GoogleAISettings } from "../src/features/GoogleAISettings";
import { makeSettingsDraft, reviewSettingsDraft, withGoogleCatalog } from "../src/features/settingsDraft";

const gemma: GoogleModel = {
  id: "gemma-4-31b-it", display_name: "Gemma 4", thinking_mode: "gemma",
  efforts: ["default", "off", "high"], default_effort: "default",
};
const neon: GoogleModel = {
  id: "gemini-4-neon", display_name: "Gemini 4 Neon", thinking_mode: "required",
  efforts: ["low", "medium", "high", "xhigh"], default_effort: "high",
};
const lite: GoogleModel = {
  id: "gemini-2.5-flash-lite", display_name: "Gemini 2.5 Flash-Lite", thinking_mode: "optional",
  efforts: ["off", "auto", "low", "medium", "high"], default_effort: "off",
};
const alias: GoogleModel = {
  id: "gemini-flash-latest", display_name: "Gemini Flash Latest", thinking_mode: "default",
  efforts: ["default"], default_effort: "default",
};
const models = [gemma, neon, lite, alias];
const saved: SettingsView = {
  bilibili: { configured: false, version: 0, account_id: null },
  llm: {
    provider: "google_ai_studio", base_url: "https://generativelanguage.googleapis.com/v1beta", version: 1,
    configured: true, google_key_configured: true, can_set_reasoning_effort: false,
    model: gemma.id, google_thinking: "default", thinking_enabled: true, reasoning_effort: "high", extra_requirements: "",
  },
  sending: {
    item_min_seconds: 5, item_max_seconds: 7, rate_limit_seconds: 180, dual_account_enabled: false,
    repost_notice_enabled: false, repost_notice_text: "合成声明",
  },
};

function render(model: GoogleModel, effort = model.default_effort) {
  const { llm } = makeSettingsDraft(saved);
  llm.google = { model: model.id, effort, models };
  return renderToStaticMarkup(<GoogleAISettings value={llm} saved={saved.llm} csrf="synthetic"
    edit={() => undefined} onUnauthorized={() => undefined} keyFields={null} />);
}

it("displays only the model's available thinking choices and explains required thinking", () => {
  const gemmaMarkup = render(gemma);
  expect(gemmaMarkup).toMatch(/默认.*关闭.*开启/);
  expect(gemmaMarkup).not.toContain('type="checkbox"');
  expect(gemmaMarkup).not.toContain("此模型要求思考");

  const neonMarkup = render(neon);
  expect(neonMarkup).toMatch(/<input type="checkbox" disabled="" checked=""/);
  expect(neonMarkup).toContain('value="xhigh">最高');
  expect(neonMarkup).not.toContain('value="minimal"');
  expect(neonMarkup).toContain('<span class="text-warning">此模型要求思考</span>');

  const liteMarkup = render(lite);
  expect(liteMarkup).toContain('<input type="checkbox"/>');
  expect(liteMarkup).toContain('思考强度<select disabled="">');
  expect(liteMarkup).not.toContain("此模型要求思考");
  expect(render(lite, "auto")).toContain('value="auto" selected="">自动');
  expect(render(alias)).toContain("使用 Google 默认设置");
  expect(render(alias)).not.toContain('type="checkbox"');
});

it("keeps valid choices on refresh and requires a newly available selection before replacing a key", () => {
  const draft = makeSettingsDraft(saved);
  expect(reviewSettingsDraft(saved, draft).dirty).toBe(false);
  draft.llm.google = withGoogleCatalog({ model: neon.id, effort: "xhigh", models: null }, [neon]);
  expect(draft.llm.google.effort).toBe("xhigh");
  draft.llm.google = withGoogleCatalog(draft.llm.google, [{ ...neon, efforts: ["low", "high"] }]);
  expect(draft.llm.google.effort).toBe("high");

  draft.llm.key = " replacement-key ";
  draft.llm.google = withGoogleCatalog(draft.llm.google, [gemma]);
  expect(reviewSettingsDraft(saved, draft).errors.llm).toContain("可用的模型");
  draft.llm.google = { model: gemma.id, effort: "off", models: [gemma] };
  expect(reviewSettingsDraft(saved, draft).update.llm).toEqual({
    provider: "google_ai_studio", base_url: null, model: gemma.id, google_thinking: "off",
    api_key: "replacement-key",
  });
});
