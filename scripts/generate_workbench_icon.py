"""Generate the native Windows icon from the shared project SVG."""

from pathlib import Path
import shutil
import subprocess


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "frontend/public/danmaku-workbench.svg"
OUTPUT = ROOT / "backend/src/danmaku/assets/workbench.ico"
SIZES = "256,128,64,48,32,24,16"


def main() -> None:
    if not SOURCE.is_file():
        raise FileNotFoundError(f"Missing icon source: {SOURCE}")
    magick = shutil.which("magick")
    if not magick:
        raise RuntimeError("ImageMagick (magick) is required to generate the Windows icon.")
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([
        magick, "-background", "none", str(SOURCE),
        "-define", f"icon:auto-resize={SIZES}", str(OUTPUT),
    ], check=True)
    print(OUTPUT)


if __name__ == "__main__":
    main()
