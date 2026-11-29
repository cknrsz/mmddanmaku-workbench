import asyncio
import ctypes
import os
import sys
from base64 import b64decode, b64encode
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from ctypes import wintypes
from pathlib import Path
from time import monotonic

from danmaku.domain.workbench import WorkbenchError


def _unavailable() -> WorkbenchError:
    return WorkbenchError(503, "chatgpt_storage", "ChatGPT 凭据存储暂不可用", True)


class _Blob(ctypes.Structure):
    _fields_ = [("length", wintypes.DWORD), ("data", ctypes.c_void_p)]


class WindowsTokenProtection:
    def _transform(self, value: bytes, *, encrypt: bool) -> bytes:
        if sys.platform != "win32":
            raise _unavailable()
        crypt = ctypes.WinDLL("Crypt32.dll", use_last_error=True)
        kernel = ctypes.WinDLL("Kernel32.dll", use_last_error=True)
        kernel.LocalFree.argtypes = [ctypes.c_void_p]
        kernel.LocalFree.restype = ctypes.c_void_p
        operation = crypt.CryptProtectData if encrypt else crypt.CryptUnprotectData
        operation.argtypes = [
            ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.POINTER(_Blob), ctypes.c_void_p,
            ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob),
        ]
        operation.restype = wintypes.BOOL
        buffer = ctypes.create_string_buffer(value)
        source = _Blob(len(value), ctypes.addressof(buffer))
        result = _Blob()
        try:
            if not operation(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
                raise _unavailable()
            return ctypes.string_at(result.data, result.length)
        finally:
            ctypes.memset(buffer, 0, len(buffer))
            if result.data:
                ctypes.memset(result.data, 0, result.length)
                kernel.LocalFree(result.data)

    def seal(self, value: bytes) -> str:
        return b64encode(self._transform(value, encrypt=True)).decode("ascii")

    def open(self, value: str) -> bytes:
        try:
            return self._transform(b64decode(value, validate=True), encrypt=False)
        except ValueError:
            raise _unavailable() from None


@asynccontextmanager
async def session_lock(path: Path) -> AsyncIterator[None]:
    """Serialize credential mutations across backend processes using the same data directory."""
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        raise _unavailable() from None
    try:
        deadline = monotonic() + 25
        while True:
            try:
                if sys.platform == "win32":
                    import msvcrt
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if monotonic() >= deadline:
                    raise _unavailable() from None
                await asyncio.sleep(0.05)
        yield
    finally:
        os.close(fd)
