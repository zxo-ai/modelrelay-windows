"""Start the Windows desktop application from source or the packaged zipapp."""
import ctypes
import mmap
import os
import sys


INSTANCE_NAME = r"Local\ZXO.ModelRelay.Desktop.1.3.0"


def _restore_window(user, pid):
    """An older version can have the same translated title and still hold a draft."""
    from ctypes import wintypes
    user.FindWindowExW.argtypes = (wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR)
    user.FindWindowExW.restype = wintypes.HWND
    user.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
    user.ShowWindow.argtypes = (wintypes.HWND, ctypes.c_int)
    user.SetForegroundWindow.argtypes = (wintypes.HWND,)
    owner = wintypes.DWORD()
    for title in ("ModelRelay · AI Model Router", "ModelRelay · AI 模型路由"):
        window = None
        while window := user.FindWindowExW(None, window, "TkTopLevel", title):
            if user.GetWindowThreadProcessId(window, ctypes.byref(owner)) and owner.value == pid:
                user.ShowWindow(window, 9)  # SW_RESTORE
                user.SetForegroundWindow(window)
                return


def main():
    if os.name != "nt":
        raise SystemExit("ModelRelay requires Windows.")
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    ctypes.set_last_error(0)
    mutex = kernel.CreateMutexW(None, False, INSTANCE_NAME)
    if not mutex:
        raise ctypes.WinError(ctypes.get_last_error())
    exists = ctypes.get_last_error() == 183
    owner = None
    try:
        user = ctypes.windll.user32
        owner = mmap.mmap(-1, 4, tagname=INSTANCE_NAME + ".OwnerPID")
        if exists:
            _restore_window(user, int.from_bytes(owner[:], "little"))
            return
        owner[:] = os.getpid().to_bytes(4, "little")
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
        if owner is not None:
            owner.close()
        kernel.CloseHandle(mutex)


if __name__ == "__main__":
    main()
