"""Start the Windows workbench without stopping another checkout's backend."""

import hashlib
import json
import logging
import os
import subprocess
import sys
import webbrowser
from pathlib import Path
from contextvars import copy_context
from threading import Event, Thread
from urllib.error import URLError
from urllib.request import urlopen

import uvicorn

from danmaku.main import create_app
from danmaku.diagnostics import current_log, event


CHECK_LISTENER = r"""
$ErrorActionPreference = 'Stop'
$port = [int]$env:DANMAKU_LAUNCH_PORT
$marker = $env:DANMAKU_LAUNCH_ID
$data = $env:DANMAKU_LAUNCH_DATA
function Get-Listener {
    $connections = netstat.exe -ano -p tcp
    if ($LASTEXITCODE -ne 0) { throw 'Could not inspect TCP listeners.' }
    foreach ($line in $connections) {
        if ($line -match ('^\s*TCP\s+(?:127\.0\.0\.1|0\.0\.0\.0|\[::\]|\[::ffff:127\.0\.0\.1\]):' + $port + '\s+\S+:0\s+\S+\s+(\d+)\s*$')) {
            [int]$Matches[1]
        }
    }
}
function Get-OwnerPath($processId) {
    return [IO.Path]::Combine($data, '.workbench-' + $marker + '-' + $processId + '.pid')
}
function Get-Identity($process) {
    return $process.StartTime.ToUniversalTime().ToFileTimeUtc().ToString([Globalization.CultureInfo]::InvariantCulture)
}
$listeners = @(Get-Listener | Sort-Object -Unique)
if ($listeners.Count -gt 0) {
    if ($listeners.Count -ne 1) { throw ('Multiple listeners on port ' + $port + '.') }
    $listener = $listeners[0]
    $process = Get-Process -Id $listener
    $started = Get-Identity $process
    $owner = Get-OwnerPath $listener
    if ($process.ProcessName -notmatch '^python(?:w|\d+(?:\.\d+)?)?$' -or
        -not [IO.File]::Exists($owner) -or [IO.File]::ReadAllText($owner) -cne $started) {
        throw ('Port ' + $port + ' is occupied by another or unverified instance, PID ' + $listener + '.')
    }
    $current = Get-Process -Id $listener
    $listeners = @(Get-Listener | Sort-Object -Unique)
    if ((Get-Identity $current) -cne $started -or $listeners.Count -ne 1 -or $listeners[0] -ne $listener) {
        throw ('Listener changed on port ' + $port + '. Retry the launch.')
    }
    Write-Host ('Restarting this workbench instance, PID ' + $listener + '.')
    Stop-Process -InputObject $current
    $deadline = (Get-Date).AddSeconds(8)
    while (@(Get-Listener).Count -gt 0) {
        if ((Get-Date) -ge $deadline) { throw ('Port ' + $port + ' did not become available.') }
        Start-Sleep -Milliseconds 200
    }
    [IO.File]::Delete($owner)
}
$launcher = Get-Process -Id ([int]$env:DANMAKU_LAUNCH_PID)
[void][IO.Directory]::CreateDirectory($data)
[IO.File]::WriteAllText((Get-OwnerPath $launcher.Id), (Get-Identity $launcher))
"""


def instance_id(root: Path, data_dir: Path, port: int) -> str:
    paths = [os.path.normcase(str(path.resolve())) for path in (root, data_dir)]
    return hashlib.sha256(json.dumps([*paths, port]).encode()).hexdigest()


def open_when_ready(server: uvicorn.Server, done: Event, port: int, index: Path) -> None:
    expected = index.read_bytes()
    version = hashlib.sha256(expected).hexdigest()[:12]
    origin = f"http://127.0.0.1:{port}"
    url = f"{origin}/?build={version}"
    for _ in range(60):
        if done.wait(0.5):
            return
        if server.started:
            try:
                with urlopen(f"{origin}/api/v1/health", timeout=1) as health, urlopen(url, timeout=1) as page:
                    if health.status == 200 and page.read() == expected and not done.is_set():
                        if not webbrowser.open(url):
                            event("launcher", "browser_open_failed", logging.WARNING, stage="browser", port=port)
                        return
            except (OSError, URLError) as exc:
                event("launcher", "readiness_check_failed", logging.WARNING, error=exc, repeat=True, port=port)
    event("launcher", "readiness_timed_out", logging.WARNING, port=port)


def launch(root: Path, ui_dir: Path, data_dir: Path, port: int, *, open_browser: bool) -> int:
    marker = instance_id(root, data_dir, port)
    check = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", CHECK_LISTENER],
        env={**os.environ, "DANMAKU_LAUNCH_PORT": str(port), "DANMAKU_LAUNCH_ID": marker,
             "DANMAKU_LAUNCH_DATA": str(data_dir), "DANMAKU_LAUNCH_PID": str(os.getpid())},
    )
    if check.returncode:
        event("launcher", "listener_check_failed", logging.ERROR, port=port, exit_code=check.returncode)
        return check.returncode
    record = data_dir / f".workbench-{marker}-{os.getpid()}.pid"
    done = Event()
    try:
        server = uvicorn.Server(uvicorn.Config(
            create_app(data_dir=data_dir, static_dir=ui_dir, local_ports=(port,), diagnostic_log=current_log()),
            host="127.0.0.1", port=port,
            workers=1, proxy_headers=False, access_log=False, log_config=None,
        ))
        if open_browser:
            def open_browser_window():
                try:
                    open_when_ready(server, done, port, ui_dir / "index.html")
                except Exception as exc:
                    event("launcher", "browser_thread_failed", logging.ERROR, error=exc, port=port)
                    sys.stderr.write("Could not open the browser. See the workbench diagnostics.\n")

            Thread(target=copy_context().run, args=(open_browser_window,), daemon=True).start()
        server.run()
        return 0 if server.started else 1
    finally:
        done.set()
        try:
            record.unlink(missing_ok=True)
        except OSError as exc:
            event("launcher", "cleanup_failed", logging.ERROR, error=exc, stage="owner_record", port=port)
            raise
