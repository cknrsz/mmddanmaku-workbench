"""Export user-owned PSDs using the frozen version of the existing layer exporter."""

import argparse
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory

from danmaku.adapters.instance_lock import DataDirectoryBusy, data_directory_lock


def convert(root: Path) -> None:
    # The packager extracts this module from the synchronized CMD script.
    from danmaku.yukkuri_export import CHARACTERS, export_character

    input_dir = root / "PSD"
    output = root / "png"
    previous = root / ".png-previous"
    input_dir.mkdir(parents=True, exist_ok=True)
    with data_directory_lock(root):
        for path in (output, previous):
            if path.is_symlink() or path.is_junction() or (path.exists() and not path.is_dir()):
                raise ValueError(f"输出路径必须是普通目录：{path}")
        if previous.exists():
            if output.exists():
                shutil.rmtree(previous)
            else:
                previous.rename(output)
        for name in CHARACTERS:
            if not (input_dir / f"{name}.psd").is_file():
                raise ValueError(f"请将 {name}.psd 放入 {input_dir}")

        with TemporaryDirectory(prefix=".png-export-", dir=root) as temporary:
            staging = Path(temporary) / "png"
            for name in CHARACTERS:
                export_character(input_dir / f"{name}.psd", staging / name)
            if output.exists():
                output.rename(previous)
            try:
                staging.rename(output)
            except OSError:
                if previous.exists():
                    previous.rename(output)
                raise
        if previous.exists():
            shutil.rmtree(previous)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--batch", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        convert(Path(sys.executable).resolve().parents[2] / "data/yukkuri")
        print("转换完成。刷新工作台页面后即可使用。", flush=True)
        return 0
    except DataDirectoryBusy:
        print("已有素材转换器在运行。", file=sys.stderr, flush=True)
        return 1
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"转换未完成：{exc}", file=sys.stderr, flush=True)
        return 1
    finally:
        if not args.batch and sys.stdin is not None and sys.stdin.isatty():
            input("按 Enter 关闭窗口。")


if __name__ == "__main__":
    raise SystemExit(main())
