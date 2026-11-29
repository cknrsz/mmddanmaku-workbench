import os
import logging
import sys
from argparse import ArgumentParser, ArgumentTypeError, SUPPRESS
from pathlib import Path

from danmaku.diagnostics import context, event, open_log, redact, uvicorn_logging


def port_number(value: str) -> int:
    try:
        port = int(value)
    except ValueError as error:
        raise ArgumentTypeError("port must be an integer from 1 to 65535") from error
    if not 1 <= port <= 65535:
        raise ArgumentTypeError("port must be an integer from 1 to 65535")
    return port


def _data_root() -> Path:
    path = os.environ.get("DANMAKU_DATA_DIR", "data")
    for index, arg in enumerate(sys.argv[1:], 1):
        if arg == "--":
            break
        if arg.startswith("--data-dir="):
            path = arg.partition("=")[2]
        elif arg == "--data-dir" and len(sys.argv) > index + 1 and not sys.argv[index + 1].startswith("-"):
            path = sys.argv[index + 1]
    return Path(path)


class LaunchArguments(ArgumentParser):
    def error(self, message: str) -> None:
        event("launcher", "invalid_arguments", logging.ERROR, stage="arguments", exit_code=2)
        if message == "argument --port: port must be an integer from 1 to 65535":
            super().error(message)
        super().error("Invalid launch arguments. Run with --help for supported options.")


def _run(sink) -> None:
    parser = LaunchArguments(description="Run the local danmaku workbench")
    parser.add_argument("--ui-dir", type=Path, default=Path("frontend/dist"))
    parser.add_argument("--data-dir", type=Path, default=os.environ.get("DANMAKU_DATA_DIR", "data"))
    parser.add_argument("--port", type=port_number, default=os.environ.get("DANMAKU_BACKEND_PORT", "8000"))
    parser.add_argument("--no-browser", action="store_true", help="do not open a browser from the Windows launcher")
    parser.add_argument("--api-only", action="store_true", help="run the API for a separate development frontend")
    parser.add_argument("--windows-launch", action="store_true", help=SUPPRESS)
    options = parser.parse_args()
    ui_dir = options.ui_dir.resolve()
    data_dir = options.data_dir.resolve()
    if options.api_only and options.windows_launch:
        parser.error("--api-only cannot be combined with --windows-launch")
    local_ports = (options.port,)
    if options.api_only:
        try:
            frontend_port = port_number(os.environ.get("DANMAKU_FRONTEND_PORT", "5173"))
        except ArgumentTypeError:
            ArgumentParser.error(parser, "DANMAKU_FRONTEND_PORT must be an integer from 1 to 65535")
        local_ports += (frontend_port,)
    if not options.api_only and not (ui_dir / "index.html").is_file():
        event("launcher", "ui_missing", logging.ERROR, stage="verify_ui", exit_code=2)
        ArgumentParser.error(parser, f"Built UI missing from {redact(str(ui_dir))}. Run npm run build in frontend.")
    event("launcher", "starting", port=options.port)
    if options.windows_launch:
        from danmaku.windows_launch import launch

        raise SystemExit(launch(Path.cwd(), ui_dir, data_dir, options.port, open_browser=not options.no_browser))
    import uvicorn
    from danmaku.main import create_app

    uvicorn.run(
        create_app(data_dir=data_dir, static_dir=None if options.api_only else ui_dir,
                   local_ports=local_ports, diagnostic_log=sink),
        host="127.0.0.1", port=options.port, workers=1, proxy_headers=False, access_log=False,
        log_config=None,
    )


def main() -> None:
    sink = open_log(_data_root())
    try:
        with context(sink), uvicorn_logging(sink):
            try:
                _run(sink)
            except SystemExit as exc:
                if exc.code:
                    event("launcher", "nonzero_exit", logging.ERROR, exit_code=exc.code if type(exc.code) is int else 1)
                raise
            except Exception as exc:
                event("launcher", "startup_failed", logging.ERROR, error=exc)
                raise
    finally:
        sink.close()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.stderr.write("Workbench could not start. See data/logs/workbench.jsonl in the selected data directory.\n")
        raise SystemExit(1) from None
