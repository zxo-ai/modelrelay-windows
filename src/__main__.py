"""Start the Windows desktop application from source or the packaged zipapp."""
import ctypes
import os
import sys


def main():
    if os.name != "nt":
        raise SystemExit("ModelRelay requires Windows.")
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    # An older window may still hold a user's in-memory draft during an upgrade.
    mutex = kernel.CreateMutexW(None, False, r"Local\ZXO.ModelRelay.Desktop.1.1")
    if not mutex:
        raise ctypes.WinError(ctypes.get_last_error())
    exists = ctypes.get_last_error() == 183
    try:
        user = ctypes.windll.user32
        if exists:
            user.FindWindowW.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR)
            user.FindWindowW.restype = wintypes.HWND
            window = (user.FindWindowW("TkTopLevel", "ModelRelay · AI Model Router")
                      or user.FindWindowW("TkTopLevel", "ModelRelay · AI 模型路由"))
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
            caption = "ModelRelay · Startup error"
            try:
                from router import Router
                if Router().language == "zh":
                    caption = "ModelRelay · 无法启动"
            except Exception:
                pass  # Settings may be the reason startup failed.
            user.MessageBoxW(None, str(error), caption, 0x10)
            raise SystemExit(1)
    finally:
        kernel.CloseHandle(mutex)


if __name__ == "__main__":
    main()
