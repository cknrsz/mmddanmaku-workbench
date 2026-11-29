"""Write diagnostics for local developer commands using the application's sink."""

from importlib.util import module_from_spec, spec_from_file_location
import logging
import os
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]


def failure(stage, error=None):
    try:
        spec = spec_from_file_location("tool_logging", ROOT / "backend/src/danmaku/diagnostics.py")
        diagnostics = module_from_spec(spec)
        spec.loader.exec_module(diagnostics)
        root = Path(os.environ.get("DANMAKU_DATA_DIR", "data"))
        sink = diagnostics.open_log(root if root.is_absolute() else ROOT / root, "tools.jsonl")
        try:
            diagnostics.event("developer_tool", "command_failed", logging.ERROR, stage=stage,
                              error=error, private=error is not None, sink=sink)
        finally:
            sink.close()
    except Exception:
        print("Danmaku diagnostics unavailable. Check the log directory.", file=sys.stderr)


if __name__ == "__main__" and len(sys.argv) == 2 and sys.argv[1] in {
    "vite_configuration", "vite_proxy", "vite_dev", "vite_build",
}:
    failure(sys.argv[1])
