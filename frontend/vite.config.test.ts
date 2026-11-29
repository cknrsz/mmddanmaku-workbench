import { afterEach, expect, it, vi } from "vitest";
import { resolveConfig } from "vite";

afterEach(() => vi.unstubAllEnvs());

it("proxies to the configured backend port and keeps the browser host", async () => {
  vi.stubEnv("DANMAKU_FRONTEND_PORT", "5417");
  vi.stubEnv("DANMAKU_BACKEND_PORT", "8417");
  vi.stubEnv("DANMAKU_API_TARGET", undefined);
  const config = await resolveConfig({}, "serve", "development");
  expect(config.server.port).toBe(5417);
  expect(config.server.strictPort).toBe(true);
  expect(config.server.proxy?.["/api"]).toEqual({ changeOrigin: false, target: "http://127.0.0.1:8417" });
});

it("accepts an explicit loopback target and rejects a remote target", async () => {
  vi.stubEnv("DANMAKU_API_TARGET", "http://localhost:8765");
  const config = await resolveConfig({}, "serve", "development");
  expect(config.server.proxy?.["/api"]).toEqual({ changeOrigin: false, target: "http://localhost:8765" });
  vi.stubEnv("DANMAKU_API_TARGET", "https://example.invalid");
  await expect(resolveConfig({}, "serve", "development")).rejects.toThrow("loopback HTTP origin");
});
