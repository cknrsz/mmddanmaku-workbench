"""Receive Windows logoff and shutdown broadcasts without a visible window."""

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from threading import Event, Thread


@contextmanager
def watch_session_end(ended: Event, finished: Event, *, on_end=None, wait_timeout: float = 12.0):
    """Listen for logoff/shutdown broadcasts and wake the shutdown owners.

    ``on_end`` is invoked once on the listener thread for a real session end so
    a visible window can close without showing its normal close confirmation.
    """

    user = ctypes.WinDLL("user32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    window_proc = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT,
                                     wintypes.WPARAM, wintypes.LPARAM)

    class WindowClass(ctypes.Structure):
        _fields_ = [
            ("style", wintypes.UINT), ("proc", window_proc),
            ("class_extra", ctypes.c_int), ("window_extra", ctypes.c_int),
            ("module", wintypes.HINSTANCE), ("icon", wintypes.HANDLE),
            ("cursor", wintypes.HANDLE), ("background", wintypes.HANDLE),
            ("menu", wintypes.LPCWSTR), ("name", wintypes.LPCWSTR),
        ]

    kernel.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel.GetModuleHandleW.restype = wintypes.HINSTANCE
    user.RegisterClassW.argtypes = [ctypes.POINTER(WindowClass)]
    user.RegisterClassW.restype = wintypes.ATOM
    user.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    user.CreateWindowExW.restype = wintypes.HWND
    user.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user.DefWindowProcW.restype = ctypes.c_ssize_t
    user.PostMessageW.argtypes = user.DefWindowProcW.argtypes
    user.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    user.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user.DispatchMessageW.restype = ctypes.c_ssize_t

    called = Event()

    @window_proc
    def handle(hwnd, message, wparam, lparam):
        if message == 0x0011:  # WM_QUERYENDSESSION
            return 1
        if message == 0x0016:  # WM_ENDSESSION
            if wparam:
                ended.set()
                if not called.is_set():
                    called.set()
                    if on_end is not None:
                        try:
                            on_end()
                        except Exception:
                            pass
                finished.wait(wait_timeout)
            return 0
        if message == 0x0002:  # WM_DESTROY
            user.PostQuitMessage(0)
            return 0
        return user.DefWindowProcW(hwnd, message, wparam, lparam)

    ready = Event()
    hwnd = None

    def listen():
        nonlocal hwnd
        module = kernel.GetModuleHandleW(None)
        name = "DanmakuWorkbenchPortableSession"
        window_class = WindowClass(proc=handle, module=module, name=name)
        if user.RegisterClassW(ctypes.byref(window_class)):
            # A hidden top-level window receives broadcasts. A message-only window does not.
            hwnd = user.CreateWindowExW(0, name, name, 0, 0, 0, 0, 0, None, None, module, None)
        ready.set()
        if hwnd:
            message = wintypes.MSG()
            while user.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
                user.DispatchMessageW(ctypes.byref(message))

    thread = Thread(target=listen, name="windows-session", daemon=True)
    thread.start()
    try:
        if not ready.wait(5) or not hwnd:
            raise RuntimeError("无法注册 Windows 会话结束通知")
        yield
    finally:
        if hwnd:
            user.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
            thread.join(2)
