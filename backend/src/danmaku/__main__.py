"""Compatibility wrapper for the single desktop entry point."""

from danmaku.portable_launcher import run_entrypoint


if __name__ == "__main__":
    raise SystemExit(run_entrypoint())
