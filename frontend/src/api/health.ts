import { diagnosticFetch, diagnosticJson, report } from "./diagnostics";

export type Health = { status: "ok"; api_version: "v1" };

export async function readHealth(signal?: AbortSignal): Promise<Health> {
  const response = await diagnosticFetch("health", "/api/v1/health", { signal, cache: "no-store" });
  if (!response.ok) {
    const error = new Error("后端健康检查失败");
    report("http", "health", error, response);
    throw error;
  }
  const value = await diagnosticJson("health", response);
  if (value?.status !== "ok" || value?.api_version !== "v1") {
    const error = new Error("健康检查响应格式不兼容");
    report("decode", "health", error, response);
    throw error;
  }
  return { status: "ok", api_version: "v1" };
}
