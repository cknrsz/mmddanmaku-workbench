import { createLogger, defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import { recordToolFailure } from "./tool-diagnostics.mjs";

export default defineConfig(({ command, mode }) => {
  const plugins = [react(), tailwindcss()];
  if (mode === "test") return { plugins };
  if (command === "serve") {
    throw new Error("请运行 npm.cmd --prefix frontend run build，再双击根目录的 launch-windows.exe。");
  }
  const customLogger = createLogger();
  const logError = customLogger.error;
  customLogger.error = (message, options) => {
    if (!options?.error || !customLogger.hasErrorLogged(options.error)) {
      recordToolFailure("vite_build");
    }
    logError(message, options);
  };
  return {
    customLogger,
    plugins: [...plugins, {
      name: "danmaku-build-diagnostics",
      buildEnd(error) { if (error) recordToolFailure("vite_build"); },
    }],
  };
});
