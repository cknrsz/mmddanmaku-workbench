import {
  ApiError, BilibiliAccountRole, BilibiliLogoutImpact, getBilibiliLogoutImpact, logoutBilibili,
} from "../api/workbench";
import type { useQuestion } from "../components/QuestionDialog";

function logoutQuestion(impact: BilibiliLogoutImpact, changed: boolean) {
  const cancelLabel = "取消";
  if (impact.pause_required) {
    const preload = "退出也会取消等待公开的预装投递，项目、审核勾选和原定公开时间会保留。";
    return {
      title: "当前有投递任务正在进行，请先暂停投递",
      message: "暂停完成后将自动退出主账号。" + (impact.preload_confirmation ? "\n" + preload : ""),
      confirmLabel: "暂停投递", cancelLabel,
    };
  }
  if (impact.preload_confirmation) {
    return {
      title: "存在预装弹幕任务，退出登录将取消任务弹幕的投递",
      confirmLabel: "仍要退出", cancelLabel, danger: true,
    };
  }
  if (impact.secondary_impact) {
    return {
      title: impact.secondary_impact === "takeover"
        ? "当前有投递任务正在进行，退出该账号将由主账号接管剩余任务"
        : "当前有投递任务正在进行，退出该账号后需等原主账号恢复可用才能继续投递",
      confirmLabel: "确定", cancelLabel,
    };
  }
  if (changed) return { title: "账号或投递状态已变化，仍要退出吗？", confirmLabel: "确定", cancelLabel };
}

export async function confirmBilibiliLogout(
  csrf: string, role: BilibiliAccountRole, confirm: ReturnType<typeof useQuestion>["confirm"],
  onWaiting: (waiting: boolean) => void,
): Promise<boolean> {
  let changed = false;
  while (true) {
    const impact = await getBilibiliLogoutImpact(role);
    if (!impact.account_confirmation) return true;
    const question = logoutQuestion(impact, changed);
    if (question && !await confirm(question)) return false;
    const command = {
      account_confirmation: impact.account_confirmation,
      preload_confirmation: impact.preload_confirmation ?? undefined,
      pause_active: impact.pause_required || undefined,
      secondary_confirmation: impact.secondary_impact ?? undefined,
    };
    try {
      if (impact.pause_required) onWaiting(true);
      await logoutBilibili(csrf, role, command);
      return true;
    } catch (error) {
      if (!(error instanceof ApiError)
          || (error.code !== "bilibili_logout_confirmation" && error.code !== "preload_logout_confirmation")) throw error;
      changed = true;
    } finally {
      onWaiting(false);
    }
  }
}
