import { createLogger, defineConfig, loadEnv } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import { recordToolFailure } from "./tool-diagnostics.mjs";

function readPort(value: string, name: string): number {
  const port = Number(value);
  if (!/^\d+$/.test(value) || !Number.isInteger(port) || port < 1 || port > 65535) {
    throw new Error(`${name} must be an integer from 1 to 65535`);
  }
  return port;
}

export default defineConfig(({ command, mode }) => {
  const plugins = [react(), tailwindcss()];
  if (mode === "test") return { plugins };
  const customLogger = createLogger();
  const logError = customLogger.error;
  customLogger.error = (message, options) => {
    if (!options?.error || !customLogger.hasErrorLogged(options.error)) {
      recordToolFailure(command === "build" ? "vite_build" : message.includes("http proxy error") ? "vite_proxy" : "vite_dev");
    }
    logError(message, options);
  };
  if (command !== "serve") {
    return { customLogger, plugins: [...plugins, {
      name: "danmaku-build-diagnostics",
      buildEnd(error) { if (error) recordToolFailure("vite_build"); },
    }] };
  }

  try {
    const env = loadEnv(mode, ".", "DANMAKU_");
    const port = readPort(env.DANMAKU_FRONTEND_PORT ?? "5173", "DANMAKU_FRONTEND_PORT");
    const backend = env.DANMAKU_API_TARGET ?? `http://127.0.0.1:${readPort(env.DANMAKU_BACKEND_PORT ?? "8000", "DANMAKU_BACKEND_PORT")}`;
    const target = new URL(backend);
    if (target.protocol !== "http:" || !["127.0.0.1", "localhost"].includes(target.hostname) || target.href !== `${target.origin}/`) {
      throw new Error("DANMAKU_API_TARGET must be a loopback HTTP origin");
    }
    return {
      plugins,
      customLogger,
      server: {
        host: "127.0.0.1",
        port,
        strictPort: true,
        proxy: { "/api": { target: target.origin, changeOrigin: false } },
      },
    };
  } catch (error) {
    recordToolFailure("vite_configuration");
    throw error;
  }
});
