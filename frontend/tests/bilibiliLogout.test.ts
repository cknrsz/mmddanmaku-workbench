import { afterEach, expect, it, vi } from "vitest";
import { confirmBilibiliLogout } from "../src/features/bilibiliLogout";

const idle = {
  account_confirmation: "account-token",
  preload_confirmation: null,
  pause_required: false,
  secondary_impact: null,
};
const exited = () => new Response(null, { status: 204 });

afterEach(() => {
  vi.unstubAllGlobals();
});

it("closes a declined pause dialog without contacting the exit endpoint", async () => {
  const fetch = vi.fn().mockResolvedValue(Response.json({ ...idle, pause_required: true }));
  const confirm = vi.fn().mockResolvedValue(false);
  vi.stubGlobal("fetch", fetch);
  expect(await confirmBilibiliLogout("csrf", "primary", confirm, vi.fn())).toBe(false);
  expect(confirm).toHaveBeenCalledWith({
    title: "当前有投递任务正在进行，请先暂停投递",
    message: "暂停完成后将自动退出主账号。",
    confirmLabel: "暂停投递", cancelLabel: "取消",
  });
  expect(fetch).toHaveBeenCalledTimes(1);
});

it("uses a single confirmation for pausing and cancelling waiting preloads", async () => {
  let complete!: (response: Response) => void;
  const pending = new Promise<Response>((resolve) => { complete = resolve; });
  const fetch = vi.fn()
    .mockResolvedValueOnce(Response.json({ ...idle, pause_required: true, preload_confirmation: "preload-token" }))
    .mockReturnValueOnce(pending);
  const confirm = vi.fn().mockResolvedValue(true);
  const waiting = vi.fn();
  vi.stubGlobal("fetch", fetch);
  const exit = confirmBilibiliLogout("csrf", "primary", confirm, waiting);
  await vi.waitFor(() => expect(waiting).toHaveBeenLastCalledWith(true));
  expect(fetch).toHaveBeenCalledTimes(2);
  complete(exited());
  expect(await exit).toBe(true);
  expect(confirm).toHaveBeenCalledTimes(1);
  expect(confirm).toHaveBeenCalledWith(expect.objectContaining({
    message: expect.stringContaining("退出也会取消等待公开的预装投递"),
  }));
  const command = { account_confirmation: "account-token", preload_confirmation: "preload-token", pause_active: true };
  expect(JSON.parse(fetch.mock.calls[1][1].body)).toEqual(command);
  expect(waiting).toHaveBeenLastCalledWith(false);
});

it.each([
  ["takeover", "当前有投递任务正在进行，退出该账号将由主账号接管剩余任务", true],
  ["wait_for_primary", "当前有投递任务正在进行，退出该账号后需等原主账号恢复可用才能继续投递", true],
  ["takeover", "当前有投递任务正在进行，退出该账号将由主账号接管剩余任务", false],
] as const)("asks secondary exit confirmation for %s before acting", async (impact, title, accepted) => {
  const fetch = vi.fn()
    .mockResolvedValueOnce(Response.json({ ...idle, secondary_impact: impact }))
    .mockResolvedValueOnce(exited());
  const confirm = vi.fn().mockResolvedValue(accepted);
  vi.stubGlobal("fetch", fetch);
  expect(await confirmBilibiliLogout("csrf", "secondary", confirm, vi.fn())).toBe(accepted);
  expect(confirm).toHaveBeenCalledWith({ title, confirmLabel: "确定", cancelLabel: "取消" });
  expect(fetch).toHaveBeenCalledTimes(accepted ? 2 : 1);
  if (accepted) expect(JSON.parse(fetch.mock.calls[1][1].body).secondary_confirmation).toBe(impact);
});

it("keeps the existing warning for a primary exit with only waiting preloads", async () => {
  const fetch = vi.fn().mockResolvedValueOnce(Response.json({ ...idle, preload_confirmation: "preload-token" }));
  const confirm = vi.fn().mockResolvedValue(false);
  vi.stubGlobal("fetch", fetch);
  expect(await confirmBilibiliLogout("csrf", "primary", confirm, vi.fn())).toBe(false);
  expect(confirm).toHaveBeenCalledWith({
    title: "存在预装弹幕任务，退出登录将取消任务弹幕的投递",
    confirmLabel: "仍要退出", cancelLabel: "取消", danger: true,
  });
  expect(fetch).toHaveBeenCalledTimes(1);
});

it("exits the secondary account directly when no active batch depends on it", async () => {
  const fetch = vi.fn().mockResolvedValueOnce(Response.json(idle)).mockResolvedValueOnce(exited());
  const confirm = vi.fn();
  vi.stubGlobal("fetch", fetch);
  expect(await confirmBilibiliLogout("csrf", "secondary", confirm, vi.fn())).toBe(true);
  expect(confirm).not.toHaveBeenCalled();
  expect(fetch.mock.calls[1][0]).toBe("/api/v1/bilibili/login/?role=secondary");
});

it("requires another confirmation for a changed binding even after the batch pauses", async () => {
  const fetch = vi.fn()
    .mockResolvedValueOnce(Response.json({ ...idle, pause_required: true }))
    .mockResolvedValueOnce(Response.json({ error: { code: "bilibili_logout_confirmation" } }, { status: 409 }))
    .mockResolvedValueOnce(Response.json({ ...idle, account_confirmation: "new-account-token" }));
  const confirm = vi.fn().mockResolvedValueOnce(true).mockResolvedValueOnce(false);
  vi.stubGlobal("fetch", fetch);
  expect(await confirmBilibiliLogout("csrf", "primary", confirm, vi.fn())).toBe(false);
  expect(confirm).toHaveBeenLastCalledWith({
    title: "账号或投递状态已变化，仍要退出吗？", confirmLabel: "确定", cancelLabel: "取消",
  });
  expect(fetch).toHaveBeenCalledTimes(3);
});
