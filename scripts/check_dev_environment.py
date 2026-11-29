"""Check that the active Python environment belongs to this development checkout."""

import argparse
import json
import subprocess
import sys
from importlib.metadata import PackageNotFoundError, distribution
from importlib.util import find_spec
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname


ROOT = Path(__file__).resolve().parents[1]


def check(root: Path, *, tests: bool) -> None:
    if sys.version_info < (3, 12):
        raise ValueError(f"Python 3.12 or newer is required, got {sys.version.split()[0]}")
    prefix = Path(sys.prefix).resolve()
    expected_prefix = (root / ".venv").absolute()
    if prefix != expected_prefix or sys.prefix == sys.base_prefix:
        raise ValueError(f"Python environment is {prefix}; expected {expected_prefix}")

    spec = find_spec("danmaku")
    origin = Path(spec.origin).resolve() if spec and spec.origin else None
    expected_module = root / "backend" / "src" / "danmaku" / "__init__.py"
    if origin != expected_module:
        raise ValueError(f"danmaku resolves to {origin}; expected {expected_module}")

    metadata = distribution("danmaku-migration").read_text("direct_url.json")
    direct_url = json.loads(metadata) if metadata else {}
    location = urlsplit(direct_url.get("url", ""))
    if (direct_url.get("dir_info", {}).get("editable") is not True
            or location.scheme != "file" or location.netloc not in ("", "localhost")
            or Path(url2pathname(location.path)).resolve() != root / "backend"):
        raise ValueError(f"danmaku-migration needs an editable installation from {root / 'backend'}")

    truststore_spec = find_spec("truststore")
    if not truststore_spec or not truststore_spec.origin or not Path(truststore_spec.origin).resolve().is_relative_to(prefix):
        raise ValueError(f"truststore is missing from {prefix}; reinstall the backend dependencies")
    from danmaku.adapters.https import system_tls_context

    try:
        system_tls_context()
    except RuntimeError as error:
        raise ValueError(str(error)) from None

    if tests:
        pytest_spec = find_spec("pytest")
        if not pytest_spec or not pytest_spec.origin or not Path(pytest_spec.origin).resolve().is_relative_to(prefix):
            raise ValueError(f"pytest is missing from {prefix}; install the test extra")
    if subprocess.run([sys.executable, "-m", "pip", "check"]).returncode:
        raise ValueError("pip check found an inconsistent environment")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--test", action="store_true", help="also require pytest in this environment")
    args = parser.parse_args()
    try:
        check(ROOT, tests=args.test)
    except (OSError, ValueError, PackageNotFoundError) as error:
        if __package__:
            from .tool_diagnostics import failure
        else:
            from tool_diagnostics import failure
        failure("check_dev_environment", error)
        print(f"Environment check failed: {error}", file=sys.stderr)
        print(r'From this checkout, prepare its own .venv and run .\.venv\Scripts\python.exe -m pip install -e "./backend[test]"',
              file=sys.stderr)
        return 1
    print(f"Development environment verified: {ROOT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
