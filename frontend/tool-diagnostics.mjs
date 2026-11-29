import { spawn, spawnSync } from "node:child_process";
import { existsSync } from "node:fs";
import { resolve } from "node:path";

const recent = new Map();

export function recordToolFailure(stage) {
  if (process.env.VITEST) return;
  const now = Date.now();
  if (now - (recent.get(stage) ?? 0) < 60_000) return;
  recent.set(stage, now);
  const interpreter = resolve(process.cwd(), process.platform === "win32"
    ? "../.venv/Scripts/python.exe" : "../.venv/bin/python");
  if (!existsSync(interpreter)) return;
  const script = resolve(process.cwd(), "../scripts/tool_diagnostics.py");
  if (!existsSync(script)) return;
  const options = { windowsHide: true, stdio: ["ignore", "ignore", "inherit"] };
  const unavailable = () => console.error("Danmaku diagnostics unavailable. Check the development environment.");
  try {
    if (stage === "vite_configuration" || stage === "vite_build") {
      const result = spawnSync(interpreter, [script, stage], { ...options, timeout: 3000 });
      if (result.error || result.status !== 0) unavailable();
    } else {
      const recorder = spawn(interpreter, [script, stage], options);
      recorder.on("error", unavailable);
    }
  } catch {
    unavailable();
  }
}
