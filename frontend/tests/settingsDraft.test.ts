import { expect, it } from "vitest";
import { SettingsView } from "../src/api/workbench";
import { defaultChatGPTEffort, makeSettingsDraft, repostNoticeLength, reviewSettingsDraft } from "../src/features/settingsDraft";

const saved: SettingsView = {
  bilibili: { configured: true, version: 1, account_id: "17001" },
  llm: {
    configured: true, can_set_reasoning_effort: true, provider: "openai_compatible", base_url: "https://api.deepseek.com",
    model: "deepseek-flash", version: 2, thinking_enabled: true, reasoning_effort: "high", extra_requirements: "",
  },
  review: { uncheck_small_by_default: true },
  sending: {
    item_min_seconds: 5, item_max_seconds: 7, rate_limit_seconds: 180, dual_account_enabled: false,
    repost_notice_enabled: true, repost_notice_text: "站内转载，因此会将之前的弹幕一并搬运过来（不含弹幕翻译）",
  },
};

it("treats restored fields, whitespace, and equivalent timing values as unchanged", () => {
  const draft = makeSettingsDraft(saved);
  expect(reviewSettingsDraft(saved, draft).dirty).toBe(false);
  draft.llm.thinking = false;
  draft.sending.itemMin = "6";
  expect(reviewSettingsDraft(saved, draft).dirty).toBe(true);
  draft.llm.thinking = true;
  draft.llm.requirements = "  ";
  draft.sending.itemMin = "05";
  expect(reviewSettingsDraft(saved, draft)).toEqual({ dirty: false, update: {}, errors: {} });
});

it("combines the edited sections and supports undoing key removal", () => {
  const draft = makeSettingsDraft(saved);
  draft.llm.removeKey = true;
  expect(reviewSettingsDraft(saved, draft).update.llm?.remove_api_key).toBe(true);
  draft.llm.removeKey = false;
  expect(reviewSettingsDraft(saved, draft).dirty).toBe(false);
  draft.llm.requirements = "合成要求";
  draft.sending.rateLimit = "45";
  expect(reviewSettingsDraft(saved, draft)).toMatchObject({
    dirty: true, errors: {}, update: {
      llm: { extra_requirements: "合成要求" },
      sending: { rate_limit_seconds: 45 },
    },
  });
});

it("flags invalid edits and leaves a default offline model alone when editing timing", () => {
  const initial: SettingsView = { ...saved, llm: {
    ...saved.llm, provider: "mock", base_url: null, model: "synthetic-v1", version: 0,
  } };
  const draft = makeSettingsDraft(initial);
  draft.sending.itemMin = "8";
  expect(reviewSettingsDraft(initial, draft)).toMatchObject({
    dirty: true, errors: { sending: expect.any(String) },
  });
  draft.sending.itemMin = "3";
  expect(reviewSettingsDraft(initial, draft)).toEqual({
    dirty: true, update: {}, errors: { sending: "每条投递间隔不能少于 5 秒。" },
  });
  draft.sending.itemMin = "5";
  draft.sending.itemMax = "4.5";
  expect(reviewSettingsDraft(initial, draft).errors.sending).toBe("每条投递间隔不能少于 5 秒。");
  draft.sending.itemMax = "5";
  expect(reviewSettingsDraft(initial, draft).update).toEqual({ sending: {
    item_min_seconds: 5, item_max_seconds: 5, rate_limit_seconds: 180,
  } });
});

it.each([
  ["https://models.example.test/custom/v1", "deepseek-flash"],
  ["https://api.deepseek.com/v1", "another-model"],
])("preserves the saved compatible endpoint %s and model %s when editing requirements", (base_url, model) => {
  const initial: SettingsView = { ...saved, llm: {
    ...saved.llm, base_url, model, deepseek_key_endpoint: "https://api.deepseek.com",
  } };
  const draft = makeSettingsDraft(initial);
  expect(draft.llm.provider).toBe("openai_compatible");
  expect(draft.llm.compatible).toEqual({ baseUrl: base_url, model });
  expect(reviewSettingsDraft(initial, draft).dirty).toBe(false);

  draft.llm.requirements = " 合成要求 ";
  expect(reviewSettingsDraft(initial, draft).update.llm).toMatchObject({
    provider: "openai_compatible", base_url, model, extra_requirements: "合成要求",
  });
  draft.llm.removeKey = true;
  expect(reviewSettingsDraft(initial, draft).update.llm).toMatchObject({
    base_url, remove_api_key: true,
  });

  draft.llm.removeKey = false;
  draft.llm.requirements = "";
  draft.llm.provider = "deepseek";
  expect(reviewSettingsDraft(initial, draft).update.llm).toMatchObject({
    base_url: "https://api.deepseek.com", model: "deepseek-flash",
  });
});

it("changes the dual-account setting independently of the timing fields", () => {
  const draft = makeSettingsDraft(saved);
  draft.sending.dualAccountEnabled = true;
  expect(reviewSettingsDraft(saved, draft).update).toEqual({ sending: { dual_account_enabled: true } });
  draft.sending.dualAccountEnabled = false;
  expect(reviewSettingsDraft(saved, draft).dirty).toBe(false);
});

it("saves the uploader notice settings independently and validates the enabled text", () => {
  const draft = makeSettingsDraft(saved);
  expect(draft.sending.repostNoticeEnabled).toBe(true);
  expect(draft.sending.repostNoticeText).toBe(saved.sending.repost_notice_text);
  draft.sending.repostNoticeText = " 自定义合成声明 ";
  expect(reviewSettingsDraft(saved, draft).update).toEqual({ sending: { repost_notice_text: " 自定义合成声明 " } });
  draft.sending.repostNoticeEnabled = false;
  expect(reviewSettingsDraft(saved, draft).update).toEqual({ sending: {
    repost_notice_enabled: false, repost_notice_text: " 自定义合成声明 ",
  } });
  draft.sending.repostNoticeText = "　 ";
  expect(reviewSettingsDraft(saved, draft)).toEqual({
    dirty: true, errors: {}, update: { sending: { repost_notice_enabled: false } },
  });
  draft.sending.repostNoticeEnabled = true;
  expect(reviewSettingsDraft(saved, draft).errors.sending).toBe("UP主声明弹幕内容不能为空。");
});

it("counts Unicode characters and keeps overlong uploader notice text out of saves", () => {
  const draft = makeSettingsDraft(saved);
  expect(repostNoticeLength(draft.sending.repostNoticeText)).toBe(28);
  const valid = "中😀".repeat(50);
  draft.sending.repostNoticeText = valid;
  expect(repostNoticeLength(valid)).toBe(100);
  expect(reviewSettingsDraft(saved, draft)).toEqual({
    dirty: true, update: { sending: { repost_notice_text: valid } }, errors: {},
  });
  draft.sending.repostNoticeText += "字";
  expect(repostNoticeLength(draft.sending.repostNoticeText)).toBe(101);
  expect(reviewSettingsDraft(saved, draft)).toEqual({
    dirty: true, update: {}, errors: { sending: "弹幕长度超出要求" },
  });
  draft.sending.repostNoticeEnabled = false;
  expect(reviewSettingsDraft(saved, draft)).toEqual({
    dirty: true, update: { sending: { repost_notice_enabled: false } }, errors: {},
  });
});

it("saves the review preference independently and detects undoing the change", () => {
  const draft = makeSettingsDraft(saved);
  draft.review.uncheck_small_by_default = false;
  expect(reviewSettingsDraft(saved, draft).update).toEqual({ review: { uncheck_small_by_default: false } });
  draft.review.uncheck_small_by_default = true;
  expect(reviewSettingsDraft(saved, draft).dirty).toBe(false);
});

it("saves only ChatGPT fields when switching from a DeepSeek draft", () => {
  const draft = makeSettingsDraft(saved);
  draft.llm.key = "synthetic-key";
  draft.llm.provider = "chatgpt_subscription";
  expect(reviewSettingsDraft(saved, draft).errors.llm).toBeTruthy();
  draft.llm.chatGPT = { accountId: "profile-one", model: "gpt-6.1-terra", effort: "none" };
  draft.llm.requirements = " 合成要求 ";
  const change = reviewSettingsDraft(saved, draft);
  expect(change.update.llm).toEqual({
    provider: "chatgpt_subscription", model: "gpt-6.1-terra", base_url: null, chatgpt_account_id: "profile-one",
    chatgpt_effort: "none", thinking_enabled: false, extra_requirements: "合成要求",
  });
  const persisted: SettingsView = { ...saved, llm: { ...saved.llm, ...change.update.llm! } };
  expect(reviewSettingsDraft(persisted, makeSettingsDraft(persisted)).dirty).toBe(false);
});

it("uses only model-supported thinking options", () => {
  const model = { slug: "example", display_name: "Example", efforts: ["none", "low"] as ("none" | "low")[],
    default_effort: "none" as const };
  expect(defaultChatGPTEffort(model, false)).toBe("none");
  expect(defaultChatGPTEffort(model, true)).toBe("low");
  expect(defaultChatGPTEffort({ ...model, efforts: ["low"] }, false)).toBe("low");
  expect(defaultChatGPTEffort({ ...model, efforts: [] }, true)).toBeNull();
});
