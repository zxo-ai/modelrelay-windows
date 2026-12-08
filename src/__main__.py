"""Start the Windows desktop application from source or the packaged zipapp."""
import ctypes
import os
import sys
from pathlib import Path


def main():
    if os.name != "nt":
        raise SystemExit("ModelRelay requires Windows.")
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    mutex = kernel.CreateMutexW(None, False, r"Local\ZXO.ModelRelay.Desktop")
    if not mutex:
        raise ctypes.WinError(ctypes.get_last_error())
    exists = ctypes.get_last_error() == 183
    try:
        user = ctypes.windll.user32
        if exists:
            user.FindWindowW.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR)
            user.FindWindowW.restype = wintypes.HWND
            window = user.FindWindowW(None, "ModelRelay · AI 模型路由")
            if window:
                user.ShowWindow(wintypes.HWND(window), 9)
                user.SetForegroundWindow(wintypes.HWND(window))
            return
        try:
            user.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # Per-monitor DPI aware
        except AttributeError:
            user.SetProcessDPIAware()
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("ZXO.ModelRelay")
            from ui import run_app
            run_app()
        except Exception as error:
            if sys.stderr is not None:
                raise
            user.MessageBoxW(None, str(error), "ModelRelay · 无法启动", 0x10)
            raise SystemExit(1)
    finally:
        kernel.CloseHandle(mutex)


if __name__ == "__main__":
    main()
