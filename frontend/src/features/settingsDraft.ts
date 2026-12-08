import {
  ChatGPTEffort, ChatGPTModel, DEEPSEEK_ENDPOINT, DEEPSEEK_MODEL, GoogleModel, GoogleThinking, ReasoningEffort,
  SendTiming, SettingsUpdate, SettingsView,
} from "../api/workbench";

export const settingsSections = {
  llm: "弹幕LLM分析",
  review: "审核设置",
  sending: "弹幕投递",
};
export type SettingsSection = keyof typeof settingsSections;
export const MIN_SEND_INTERVAL_SECONDS = 5;
export const REPOST_NOTICE_MAX_LENGTH = 100;
export const REPOST_NOTICE_LENGTH_WARNING = "弹幕长度超出要求";

export function repostNoticeLength(text: string) {
  return Array.from(text).length;
}

export type SettingsDraft = {
  llm: {
    provider: "deepseek" | "openai_compatible" | "chatgpt_subscription" | "google_ai_studio";
    compatible: { baseUrl: string | null; model: string } | null;
    thinking: boolean; effort: ReasoningEffort; requirements: string; key: string; removeKey: boolean;
    chatGPT: { accountId: string | null; model: string; effort: ChatGPTEffort | null };
    google: { model: string; effort: GoogleThinking | null; models: GoogleModel[] | null };
  };
  review: SettingsView["review"];
  sending: {
    itemMin: string; itemMax: string; rateLimit: string; dualAccountEnabled: boolean;
    repostNoticeEnabled: boolean; repostNoticeText: string;
  };
};

export function deepSeekEndpoint(settings: SettingsView) {
  if (settings.llm.provider === "openai_compatible" && modelProvider(settings) === "deepseek") {
    return settings.llm.base_url;
  }
  return settings.llm.deepseek_key_endpoint ?? DEEPSEEK_ENDPOINT;
}

function modelProvider({ llm }: SettingsView): SettingsDraft["llm"]["provider"] {
  if (llm.provider === "chatgpt_subscription" || llm.provider === "google_ai_studio") return llm.provider;
  if (llm.provider === "openai_compatible" &&
      (llm.model !== DEEPSEEK_MODEL ||
        (llm.base_url !== DEEPSEEK_ENDPOINT && llm.base_url !== `${DEEPSEEK_ENDPOINT}/v1`))) {
    return llm.provider;
  }
  return "deepseek";
}

export function defaultChatGPTEffort(model: ChatGPTModel, enabled: boolean) {
  const efforts = model.efforts.filter((effort) => effort !== "none");
  if (!enabled && model.efforts.includes("none")) return "none";
  return efforts.find((effort) => effort === model.default_effort) ??
    efforts.find((effort) => effort === "medium") ?? efforts[0] ?? null;
}

export function withGoogleCatalog(draft: SettingsDraft["llm"]["google"], models: GoogleModel[]) {
  const selected = models.find((model) => model.id === draft.model);
  const effort = draft.effort && selected?.efforts.includes(draft.effort)
    ? draft.effort : selected?.default_effort ?? draft.effort;
  return { ...draft, models, effort };
}

export function makeSettingsDraft(settings: SettingsView): SettingsDraft {
  const timing = settings.sending;
  const provider = modelProvider(settings);
  const chatGPT = provider === "chatgpt_subscription";
  return {
    llm: {
      provider,
      compatible: provider === "openai_compatible"
        ? { baseUrl: settings.llm.base_url, model: settings.llm.model } : null,
      thinking: chatGPT || settings.llm.thinking_enabled, effort: chatGPT ? "high" : settings.llm.reasoning_effort,
      requirements: settings.llm.extra_requirements, key: "", removeKey: false,
      chatGPT: {
        accountId: settings.llm.chatgpt_account_id ?? null,
        model: chatGPT ? settings.llm.model : "", effort: settings.llm.chatgpt_effort ?? null,
      },
      google: {
        model: provider === "google_ai_studio" ? settings.llm.model : "",
        effort: settings.llm.google_thinking ?? null, models: null,
      },
    },
    review: { ...settings.review },
    sending: {
      itemMin: String(timing.item_min_seconds), itemMax: String(timing.item_max_seconds),
      rateLimit: String(timing.rate_limit_seconds), dualAccountEnabled: timing.dual_account_enabled,
      repostNoticeEnabled: timing.repost_notice_enabled, repostNoticeText: timing.repost_notice_text,
    },
  };
}

function intervalInSeconds(value: string) {
  const seconds = value.trim() ? Number(value) : NaN;
  return Number.isInteger(seconds) && seconds >= 0 && seconds <= 86400 ? seconds : null;
}

export function reviewSettingsDraft(saved: SettingsView, draft: SettingsDraft) {
  const update: SettingsUpdate = {};
  const errors: Partial<Record<SettingsSection, string>> = {};
  const { provider, compatible, thinking, effort, requirements, key, removeKey, chatGPT, google } = draft.llm;
  const cleanedKey = key.trim();
  const cleanedRequirements = requirements.trim();
  const savedChatGPT = saved.llm.provider === "chatgpt_subscription";
  if (provider === "google_ai_studio") {
    const same = saved.llm.provider === provider && google.model === saved.llm.model &&
      google.effort === (saved.llm.google_thinking ?? null);
    if (!same || cleanedKey || removeKey || cleanedRequirements !== saved.llm.extra_requirements) {
      const selected = google.models?.find((model) => model.id === google.model);
      if (removeKey && !same) {
        errors.llm = "请先保存当前模型和思考设置，再删除 Google 密钥。";
      } else if ((!same || cleanedKey) && (!selected || !google.effort || !selected.efforts.includes(google.effort))) {
        errors.llm = "请获取 Google 模型目录并选择可用的模型。";
      } else {
        update.llm = {
          provider, base_url: null, model: google.model, google_thinking: google.effort,
          extra_requirements: cleanedRequirements,
          ...(removeKey ? { remove_api_key: true } : cleanedKey ? { api_key: cleanedKey } : {}),
        };
      }
    }
  } else if (provider === "chatgpt_subscription") {
    if (!savedChatGPT || chatGPT.accountId !== saved.llm.chatgpt_account_id || chatGPT.model !== saved.llm.model ||
        chatGPT.effort !== (saved.llm.chatgpt_effort ?? null) || cleanedRequirements !== saved.llm.extra_requirements) {
      if (!chatGPT.accountId || !chatGPT.model) {
        errors.llm = "请登录 ChatGPT 并选择模型。";
      } else {
        update.llm = {
          provider, base_url: null, model: chatGPT.model, chatgpt_account_id: chatGPT.accountId,
          chatgpt_effort: chatGPT.effort, thinking_enabled: chatGPT.effort !== null && chatGPT.effort !== "none",
          extra_requirements: cleanedRequirements,
        };
      }
    }
  } else if (provider !== modelProvider(saved) || thinking !== saved.llm.thinking_enabled || effort !== saved.llm.reasoning_effort ||
      cleanedRequirements !== saved.llm.extra_requirements || cleanedKey || removeKey) {
    const target = provider === "openai_compatible"
      ? compatible : { baseUrl: deepSeekEndpoint(saved), model: DEEPSEEK_MODEL };
    if (!target?.baseUrl) {
      errors.llm = "缺少当前兼容模型的配置。";
    } else {
      update.llm = {
        provider: "openai_compatible", base_url: target.baseUrl, model: target.model,
        thinking_enabled: thinking, reasoning_effort: effort, extra_requirements: cleanedRequirements,
        ...(removeKey ? { remove_api_key: true } : cleanedKey ? { api_key: cleanedKey } : {}),
      };
    }
  }

  if (draft.review.uncheck_small_by_default !== saved.review.uncheck_small_by_default) {
    update.review = draft.review;
  }

  const { itemMin, itemMax, rateLimit, dualAccountEnabled, repostNoticeEnabled, repostNoticeText } = draft.sending;
  const min = intervalInSeconds(itemMin);
  const max = intervalInSeconds(itemMax);
  const retry = intervalInSeconds(rateLimit);
  const timingChanged = min !== saved.sending.item_min_seconds ||
    max !== saved.sending.item_max_seconds || retry !== saved.sending.rate_limit_seconds;
  if (timingChanged && [itemMin, itemMax].some(
    (value) => value.trim() && Number(value) < MIN_SEND_INTERVAL_SECONDS,
  )) {
    errors.sending = `每条投递间隔不能少于 ${MIN_SEND_INTERVAL_SECONDS} 秒。`;
  } else if (min === null || max === null || retry === null) {
    errors.sending = "请填写 0 到 86400 的整数秒。";
  } else if (min > max) {
    errors.sending = "每条间隔的上限必须大于或等于下限。";
  } else {
    const timing: SendTiming = {
      item_min_seconds: min, item_max_seconds: max, rate_limit_seconds: retry,
    };
    if (timingChanged) {
      update.sending = timing;
    }
    if (dualAccountEnabled !== saved.sending.dual_account_enabled) {
      update.sending = { ...update.sending, dual_account_enabled: dualAccountEnabled };
    }
    if (repostNoticeEnabled !== saved.sending.repost_notice_enabled) {
      update.sending = { ...update.sending, repost_notice_enabled: repostNoticeEnabled };
    }
    if (repostNoticeLength(repostNoticeText) > REPOST_NOTICE_MAX_LENGTH) {
      if (repostNoticeEnabled) errors.sending = REPOST_NOTICE_LENGTH_WARNING;
    } else if (!repostNoticeText.trim()) {
      if (repostNoticeEnabled) errors.sending = "UP主声明弹幕内容不能为空。";
    } else if (repostNoticeText !== saved.sending.repost_notice_text) {
      update.sending = { ...update.sending, repost_notice_text: repostNoticeText };
    }
  }

  return { update, errors, dirty: Object.keys(update).length > 0 || Object.keys(errors).length > 0 };
}
