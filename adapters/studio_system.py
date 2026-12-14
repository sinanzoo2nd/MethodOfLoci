"""Windows startup registry (`winreg`), zero-dependency Win32 system tray,
single-instance guard, and low-memory working-set trim for Persona Studio.

Pure Python standard library (`ctypes`, `winreg`, `gc`, `threading`) only.
Safely degrades to no-op stubs on non-Windows platforms.
"""

from __future__ import annotations

import ctypes
import gc
import os
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Protocol, Sequence

IS_WINDOWS = sys.platform == "win32"

RUN_REGISTRY_SUBKEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
DEFAULT_STARTUP_VALUE_NAME = "MethodOfLociPersonaStudio"
DEFAULT_TRAY_WINDOW_CLASS = "MethodOfLoci_PersonaStudio_Tray"
DEFAULT_SINGLE_INSTANCE_MUTEX = r"Local\MethodOfLoci_PersonaStudio_SingleInstance"

# Default studio runtime preferences stored under config.json -> "studio"
DEFAULT_STUDIO_SETTINGS: Dict[str, bool] = {
    "minimize_to_tray": True,
    "close_to_tray": True,
    "start_in_tray": True,
    "auto_check_updates": True,
}


# =====================================================================
# 1. Studio Config Helpers
# =====================================================================
def normalize_studio_settings(raw: Optional[Dict[str, Any]]) -> Dict[str, bool]:
    """Normalizes the `studio` section of `personas/config.json`."""
    out = dict(DEFAULT_STUDIO_SETTINGS)
    if isinstance(raw, dict):
        for key, default_val in DEFAULT_STUDIO_SETTINGS.items():
            if key in raw:
                out[key] = bool(raw[key])
            else:
                out[key] = default_val
    return out


# =====================================================================
# 2. Windows Auto-Startup Manager (HKCU\...\Run via winreg)
# =====================================================================
class RegistryBackend(Protocol):
    def read_value(self, subkey: str, name: str) -> Optional[str]: ...
    def write_value(self, subkey: str, name: str, value: str) -> None: ...
    def delete_value(self, subkey: str, name: str) -> bool: ...


class WinRegBackend:
    """Real Windows HKCU registry backend backed by stdlib `winreg`."""

    def read_value(self, subkey: str, name: str) -> Optional[str]:
        if not IS_WINDOWS:
            return None
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ) as key:
                val, _kind = winreg.QueryValueEx(key, name)
                return str(val)
        except FileNotFoundError:
            return None

    def write_value(self, subkey: str, name: str, value: str) -> None:
        if not IS_WINDOWS:
            raise OSError("Windows startup registry is only supported on Windows.")
        import winreg

        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)

    def delete_value(self, subkey: str, name: str) -> bool:
        if not IS_WINDOWS:
            return False
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, name)
            return True
        except FileNotFoundError:
            return False


def resolve_pythonw_executable(python_exe: Optional[str] = None) -> str:
    """Prefers windowless `pythonw.exe` next to the active Python executable on Windows."""
    raw = str(python_exe or sys.executable or "pythonw.exe")
    exe_path = Path(raw)
    if exe_path.name.lower() == "python.exe":
        cand = exe_path.with_name("pythonw.exe")
        if cand.is_file():
            return str(cand)
    return str(exe_path)


def build_startup_command(
    launcher_path: Path | str,
    *,
    python_exe: Optional[str] = None,
    start_in_tray: bool = True,
) -> str:
    """Builds the quoted HKCU Run command line for Persona Studio."""
    py_bin = resolve_pythonw_executable(python_exe)
    launcher = str(Path(launcher_path).resolve())
    args = f'"{py_bin}" "{launcher}"'
    if start_in_tray:
        args += " --tray"
    return args


class StartupManager:
    """Manages Windows login auto-start entry in HKCU\\...\\Run."""

    def __init__(
        self,
        *,
        launcher_path: Path | str,
        value_name: str = DEFAULT_STARTUP_VALUE_NAME,
        subkey: str = RUN_REGISTRY_SUBKEY,
        backend: Optional[RegistryBackend] = None,
        python_exe: Optional[str] = None,
    ) -> None:
        self.launcher_path = Path(launcher_path)
        self.value_name = value_name
        self.subkey = subkey
        self._backend: RegistryBackend = backend if backend is not None else WinRegBackend()
        self._python_exe = python_exe

    @property
    def supported(self) -> bool:
        return IS_WINDOWS or not isinstance(self._backend, WinRegBackend)

    def expected_command(self, *, start_in_tray: bool = True) -> str:
        return build_startup_command(
            self.launcher_path,
            python_exe=self._python_exe,
            start_in_tray=start_in_tray,
        )

    def get_registered_command(self) -> Optional[str]:
        if not self.supported:
            return None
        try:
            val = self._backend.read_value(self.subkey, self.value_name)
            return val.strip() if val and val.strip() else None
        except OSError:
            return None

    def is_enabled(self) -> bool:
        return self.get_registered_command() is not None

    def set_enabled(self, enabled: bool, *, start_in_tray: bool = True) -> Optional[str]:
        if not self.supported:
            raise OSError("Windows 자동실행 설정은 Windows 환경에서만 지원됩니다.")
        if enabled:
            cmd = self.expected_command(start_in_tray=start_in_tray)
            self._backend.write_value(self.subkey, self.value_name, cmd)
            return cmd
        self._backend.delete_value(self.subkey, self.value_name)
        return None


# =====================================================================
# 3. Low-Memory Cleanup & Process Working-Set Trim
# =====================================================================
def trim_process_memory() -> bool:
    """Runs Python GC and asks Windows to release unused pages from the working set."""
    gc.collect()
    if not IS_WINDOWS:
        return False
    try:
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        kernel32.GetCurrentProcess.argtypes = []
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.SetProcessWorkingSetSize.argtypes = [
            wintypes.HANDLE,
            ctypes.c_size_t,
            ctypes.c_size_t,
        ]
        kernel32.SetProcessWorkingSetSize.restype = wintypes.BOOL
        size_t_neg1 = ctypes.c_size_t(-1).value
        handle = kernel32.GetCurrentProcess()
        return bool(kernel32.SetProcessWorkingSetSize(handle, size_t_neg1, size_t_neg1))
    except Exception:
        return False


def get_process_rss_kb() -> Optional[int]:
    """Returns current process WorkingSetSize in KiB on Windows (or None if unavailable)."""
    if not IS_WINDOWS:
        return None
    try:
        from ctypes import wintypes

        class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        kernel32 = ctypes.windll.kernel32
        psapi = ctypes.windll.psapi
        kernel32.GetCurrentProcess.argtypes = []
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi.GetProcessMemoryInfo.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(PROCESS_MEMORY_COUNTERS),
            wintypes.DWORD,
        ]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        counters = PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
        if psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
            return int(counters.WorkingSetSize // 1024)
    except Exception:
        pass
    return None


# =====================================================================
# 4. Single-Instance Guard & Wake Signal (Windows Named Mutex)
# =====================================================================
WM_APP = 0x8000
WM_TRAY_CALLBACK = WM_APP + 1
WM_SHOW_STUDIO = WM_APP + 2
WM_TRAY_UPDATE_TIP = WM_APP + 3
WM_TRAY_BALLOON = WM_APP + 4


class SingleInstanceGuard:
    """Prevents duplicate Persona Studio tray processes and wakes the existing instance."""

    def __init__(
        self,
        *,
        mutex_name: str = DEFAULT_SINGLE_INSTANCE_MUTEX,
        window_class: str = DEFAULT_TRAY_WINDOW_CLASS,
    ) -> None:
        self.mutex_name = mutex_name
        self.window_class = window_class
        self._handle: Optional[int] = None

    def acquire(self) -> bool:
        """Returns True if this process owns the singleton mutex, False if another exists."""
        if not IS_WINDOWS:
            return True
        try:
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
            kernel32.CreateMutexW.restype = wintypes.HANDLE
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL

            handle = kernel32.CreateMutexW(None, False, self.mutex_name)
            if not handle:
                return True
            err = ctypes.get_last_error()
            if err == 183:  # ERROR_ALREADY_EXISTS
                kernel32.CloseHandle(handle)
                return False
            self._handle = int(handle)
            return True
        except Exception:
            return True

    def notify_existing(self) -> bool:
        """Signals an already-running Persona Studio instance to restore its window."""
        if not IS_WINDOWS:
            return False
        try:
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
            user32.FindWindowW.restype = wintypes.HWND
            user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            user32.PostMessageW.restype = wintypes.BOOL

            hwnd = user32.FindWindowW(self.window_class, None)
            if hwnd:
                return bool(user32.PostMessageW(hwnd, WM_SHOW_STUDIO, 0, 0))
        except Exception:
            pass
        return False

    def release(self) -> None:
        if not IS_WINDOWS or not self._handle:
            return
        try:
            from ctypes import wintypes

            kernel32 = ctypes.windll.kernel32
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            kernel32.CloseHandle(self._handle)
        except Exception:
            pass
        self._handle = None


# =====================================================================
# 5. Zero-Dependency Win32 System Tray Controller
# =====================================================================
@dataclass
class TrayMenuItem:
    """Declarative menu item rendered into a native Win32 popup menu."""

    label: str = ""
    callback: Optional[Callable[[], None]] = None
    separator: bool = False
    checked: bool = False
    disabled: bool = False
    default: bool = False
    children: List["TrayMenuItem"] = field(default_factory=list)


def has_windows_shell_tray() -> bool:
    """Returns True when an interactive Windows desktop taskbar (`Shell_TrayWnd`) is reachable."""
    if not IS_WINDOWS:
        return False
    try:
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        user32.FindWindowW.restype = wintypes.HWND
        return bool(user32.FindWindowW("Shell_TrayWnd", None))
    except Exception:
        return False


class Win32TrayController:
    """Native Win32 `Shell_NotifyIconW` tray controller running on a dedicated message thread.

    - Zero external dependencies (no pystray / Pillow required).
    - Uses a normal hidden top-level window so `TaskbarCreated` broadcasts restore the icon
      if Explorer restarts or finishes initializing after Windows login auto-startup.
    - Never touches Tkinter widgets directly: callers pass callbacks that dispatch onto Tk's
      main loop (e.g., via `root.after(0, ...)`).
    """

    def __init__(
        self,
        *,
        tooltip: str = "Method of Loci — Persona Studio",
        icon_path: Optional[Path | str] = None,
        window_class: str = DEFAULT_TRAY_WINDOW_CLASS,
        on_activate: Optional[Callable[[], None]] = None,
        menu_builder: Optional[Callable[[], Sequence[TrayMenuItem]]] = None,
        allow_deferred_taskbar: bool = False,
    ) -> None:
        self._tooltip = tooltip[:127]
        self._icon_path = Path(icon_path) if icon_path else None
        self._window_class = window_class
        self._on_activate = on_activate
        self._menu_builder = menu_builder
        self._allow_deferred_taskbar = bool(allow_deferred_taskbar)

        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._ready_event = threading.Event()
        self._hwnd: int = 0
        self._hicon: int = 0
        self._owns_icon: bool = False
        self._running: bool = False
        self._started_ok: bool = False
        self._icon_registered: bool = False
        self._pending_balloon: Optional[tuple[str, str]] = None
        self._wndproc_ref: Any = None
        self._taskbar_created_msg: int = 0

    @property
    def running(self) -> bool:
        return self._running and self._started_ok

    @property
    def icon_registered(self) -> bool:
        return self._icon_registered

    def start(self, *, timeout: float = 3.0) -> bool:
        if not IS_WINDOWS:
            return False
        with self._lock:
            if self._running and self._thread and self._thread.is_alive():
                return self._started_ok
            self._ready_event.clear()
            self._running = True
            self._started_ok = False
            self._thread = threading.Thread(
                target=self._run_message_loop,
                name="PersonaStudioWin32Tray",
                daemon=True,
            )
            self._thread.start()
        self._ready_event.wait(timeout=timeout)
        return self._started_ok

    def stop(self, *, timeout: float = 2.0) -> None:
        if not IS_WINDOWS:
            return
        with self._lock:
            hwnd = self._hwnd
            thread = self._thread
            self._running = False
        if hwnd:
            try:
                from ctypes import wintypes

                user32 = ctypes.windll.user32
                user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
                user32.PostMessageW.restype = wintypes.BOOL
                WM_CLOSE = 0x0010
                user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            except Exception:
                pass
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)
        with self._lock:
            self._thread = None
            self._hwnd = 0
            self._started_ok = False

    def update_tooltip(self, tooltip: str) -> None:
        clean = str(tooltip or "Method of Loci — Persona Studio")[:127]
        with self._lock:
            self._tooltip = clean
            hwnd = self._hwnd
        if IS_WINDOWS and hwnd:
            try:
                from ctypes import wintypes

                user32 = ctypes.windll.user32
                user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
                user32.PostMessageW.restype = wintypes.BOOL
                user32.PostMessageW(hwnd, WM_TRAY_UPDATE_TIP, 0, 0)
            except Exception:
                pass

    def show_balloon(self, title: str, message: str) -> None:
        with self._lock:
            self._pending_balloon = (str(title or "")[:63], str(message or "")[:255])
            hwnd = self._hwnd
        if IS_WINDOWS and hwnd:
            try:
                from ctypes import wintypes

                user32 = ctypes.windll.user32
                user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
                user32.PostMessageW.restype = wintypes.BOOL
                user32.PostMessageW(hwnd, WM_TRAY_BALLOON, 0, 0)
            except Exception:
                pass

    # ── Win32 Message Thread ──────────────────────────────────────────
    def _run_message_loop(self) -> None:
        from ctypes import wintypes

        LRESULT = ctypes.c_ssize_t
        WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

        class GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        class WNDCLASSEXW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.UINT),
                ("style", wintypes.UINT),
                ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE),
                ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE),
                ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR),
                ("hIconSm", wintypes.HICON),
            ]

        class NOTIFYICONDATAW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("hWnd", wintypes.HWND),
                ("uID", wintypes.UINT),
                ("uFlags", wintypes.UINT),
                ("uCallbackMessage", wintypes.UINT),
                ("hIcon", wintypes.HICON),
                ("szTip", ctypes.c_wchar * 128),
                ("dwState", wintypes.DWORD),
                ("dwStateMask", wintypes.DWORD),
                ("szInfo", ctypes.c_wchar * 256),
                ("uTimeoutOrVersion", wintypes.UINT),
                ("szInfoTitle", ctypes.c_wchar * 64),
                ("dwInfoFlags", wintypes.DWORD),
                ("guidItem", GUID),
                ("hBalloonIcon", wintypes.HICON),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)

        # Explicit 64-bit safe Win32 signatures
        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE

        user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
        user32.RegisterWindowMessageW.restype = wintypes.UINT
        user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
        user32.RegisterClassExW.restype = wintypes.ATOM
        user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
        user32.UnregisterClassW.restype = wintypes.BOOL
        user32.CreateWindowExW.argtypes = [
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
        ]
        user32.CreateWindowExW.restype = wintypes.HWND
        user32.DestroyWindow.argtypes = [wintypes.HWND]
        user32.DestroyWindow.restype = wintypes.BOOL
        user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.DefWindowProcW.restype = LRESULT
        user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        user32.GetMessageW.restype = wintypes.BOOL
        user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
        user32.TranslateMessage.restype = wintypes.BOOL
        user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
        user32.DispatchMessageW.restype = LRESULT
        user32.PostQuitMessage.argtypes = [ctypes.c_int]
        user32.PostQuitMessage.restype = None
        user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.PostMessageW.restype = wintypes.BOOL
        user32.LoadImageW.argtypes = [
            wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
            ctypes.c_int, ctypes.c_int, wintypes.UINT,
        ]
        user32.LoadImageW.restype = wintypes.HANDLE
        user32.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPVOID]
        user32.LoadIconW.restype = wintypes.HICON
        user32.DestroyIcon.argtypes = [wintypes.HICON]
        user32.DestroyIcon.restype = wintypes.BOOL
        user32.CreatePopupMenu.argtypes = []
        user32.CreatePopupMenu.restype = wintypes.HMENU
        user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
        user32.AppendMenuW.restype = wintypes.BOOL
        user32.SetMenuDefaultItem.argtypes = [wintypes.HMENU, wintypes.UINT, wintypes.UINT]
        user32.SetMenuDefaultItem.restype = wintypes.BOOL
        user32.TrackPopupMenuEx.argtypes = [
            wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.HWND, wintypes.LPVOID
        ]
        user32.TrackPopupMenuEx.restype = wintypes.UINT
        user32.GetSystemMetrics.argtypes = [ctypes.c_int]
        user32.GetSystemMetrics.restype = ctypes.c_int
        user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, wintypes.LPVOID]
        user32.SetTimer.restype = ctypes.c_size_t
        user32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
        user32.KillTimer.restype = wintypes.BOOL
        user32.DestroyMenu.argtypes = [wintypes.HMENU]
        user32.DestroyMenu.restype = wintypes.BOOL
        user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
        user32.GetCursorPos.restype = wintypes.BOOL
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.SetForegroundWindow.restype = wintypes.BOOL

        shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
        shell32.Shell_NotifyIconW.restype = wintypes.BOOL

        # Win32 Constants
        NIM_ADD = 0x00000000
        NIM_MODIFY = 0x00000001
        NIM_DELETE = 0x00000002
        NIF_MESSAGE = 0x00000001
        NIF_ICON = 0x00000002
        NIF_TIP = 0x00000004
        NIF_INFO = 0x00000010
        NIIF_INFO = 0x00000001
        NIIF_NOSOUND = 0x00000010

        WM_NULL = 0x0000
        WM_DESTROY = 0x0002
        WM_CLOSE = 0x0010
        WM_TIMER = 0x0113
        WM_LBUTTONUP = 0x0202
        WM_LBUTTONDBLCLK = 0x0203
        WM_RBUTTONUP = 0x0205
        WM_CONTEXTMENU = 0x007B
        RETRY_TIMER_ID = 1

        IMAGE_ICON = 1
        LR_LOADFROMFILE = 0x0010
        LR_DEFAULTSIZE = 0x0040
        IDI_APPLICATION = 32512

        MF_STRING = 0x00000000
        MF_GRAYED = 0x00000001
        MF_CHECKED = 0x00000008
        MF_POPUP = 0x00000010
        MF_SEPARATOR = 0x00000800

        TPM_LEFTALIGN = 0x0000
        TPM_RIGHTBUTTON = 0x0002
        TPM_BOTTOMALIGN = 0x0020
        TPM_NONOTIFY = 0x0080
        TPM_RETURNCMD = 0x0100

        TRAY_UID = 1
        hinstance = kernel32.GetModuleHandleW(None)
        self._taskbar_created_msg = user32.RegisterWindowMessageW("TaskbarCreated")

        def _load_icon() -> int:
            if self._icon_path and self._icon_path.is_file():
                cx = int(user32.GetSystemMetrics(49) or 16)  # SM_CXSMICON
                cy = int(user32.GetSystemMetrics(50) or 16)  # SM_CYSMICON
                ico = user32.LoadImageW(
                    None,
                    str(self._icon_path),
                    IMAGE_ICON,
                    cx,
                    cy,
                    LR_LOADFROMFILE,
                )
                if not ico:
                    ico = user32.LoadImageW(
                        None,
                        str(self._icon_path),
                        IMAGE_ICON,
                        0,
                        0,
                        LR_LOADFROMFILE | LR_DEFAULTSIZE,
                    )
                if ico:
                    self._owns_icon = True
                    return int(ico)
            self._owns_icon = False
            return int(user32.LoadIconW(None, ctypes.c_void_p(IDI_APPLICATION)) or 0)

        def _make_nid(hwnd: int, flags: int) -> NOTIFYICONDATAW:
            nid = NOTIFYICONDATAW()
            nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
            nid.hWnd = hwnd
            nid.uID = TRAY_UID
            nid.uFlags = flags
            nid.uCallbackMessage = WM_TRAY_CALLBACK
            nid.hIcon = self._hicon
            with self._lock:
                nid.szTip = self._tooltip
            return nid

        def _add_icon(hwnd: int) -> bool:
            nid = _make_nid(hwnd, NIF_MESSAGE | NIF_ICON | NIF_TIP)
            ok = bool(shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)))
            if ok:
                self._icon_registered = True
            return ok

        def _remove_icon(hwnd: int) -> None:
            if self._icon_registered:
                nid = _make_nid(hwnd, 0)
                shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
                self._icon_registered = False

        def _show_popup_menu(hwnd: int) -> None:
            if not self._menu_builder:
                return
            try:
                items = list(self._menu_builder())
            except Exception:
                return
            if not items:
                return

            callbacks: Dict[int, Callable[[], None]] = {}
            next_id = [1001]

            def _populate(hmenu: int, menu_items: Sequence[TrayMenuItem]) -> None:
                for item in menu_items:
                    if item.separator:
                        user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
                        continue
                    if item.children:
                        sub = user32.CreatePopupMenu()
                        _populate(sub, item.children)
                        flags = MF_POPUP | MF_STRING
                        if item.disabled:
                            flags |= MF_GRAYED
                        user32.AppendMenuW(hmenu, flags, int(sub), item.label)
                        continue
                    cmd_id = next_id[0]
                    next_id[0] += 1
                    flags = MF_STRING
                    if item.checked:
                        flags |= MF_CHECKED
                    if item.disabled or item.callback is None:
                        flags |= MF_GRAYED
                    user32.AppendMenuW(hmenu, flags, cmd_id, item.label)
                    if item.default:
                        user32.SetMenuDefaultItem(hmenu, cmd_id, 0)
                    if item.callback is not None:
                        callbacks[cmd_id] = item.callback

            hmenu = user32.CreatePopupMenu()
            if not hmenu:
                return
            try:
                _populate(hmenu, items)
                pt = wintypes.POINT()
                user32.GetCursorPos(ctypes.byref(pt))
                user32.SetForegroundWindow(hwnd)
                selected = user32.TrackPopupMenuEx(
                    hmenu,
                    TPM_LEFTALIGN | TPM_BOTTOMALIGN | TPM_RIGHTBUTTON | TPM_RETURNCMD | TPM_NONOTIFY,
                    pt.x,
                    pt.y,
                    hwnd,
                    None,
                )
                user32.PostMessageW(hwnd, WM_NULL, 0, 0)
                if selected and int(selected) in callbacks:
                    try:
                        callbacks[int(selected)]()
                    except Exception:
                        pass
            finally:
                user32.DestroyMenu(hmenu)

        def _wnd_proc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            if msg == WM_TRAY_CALLBACK:
                event = int(lparam) & 0xFFFF
                if event in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                    if self._on_activate:
                        try:
                            self._on_activate()
                        except Exception:
                            pass
                    return 0
                if event in (WM_RBUTTONUP, WM_CONTEXTMENU):
                    _show_popup_menu(hwnd)
                    return 0
                return 0

            if msg == WM_SHOW_STUDIO:
                if self._on_activate:
                    try:
                        self._on_activate()
                    except Exception:
                        pass
                return 0

            if msg == WM_TRAY_UPDATE_TIP:
                if self._icon_registered:
                    nid = _make_nid(hwnd, NIF_TIP)
                    shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))
                return 0

            if msg == WM_TRAY_BALLOON:
                with self._lock:
                    balloon = self._pending_balloon
                    self._pending_balloon = None
                if balloon and self._icon_registered:
                    title, text = balloon
                    nid = _make_nid(hwnd, NIF_INFO)
                    nid.szInfoTitle = title
                    nid.szInfo = text
                    nid.dwInfoFlags = NIIF_INFO | NIIF_NOSOUND
                    shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))
                return 0

            if msg == WM_TIMER and int(wparam) == RETRY_TIMER_ID:
                if _add_icon(hwnd):
                    user32.KillTimer(hwnd, RETRY_TIMER_ID)
                return 0

            if self._taskbar_created_msg and msg == self._taskbar_created_msg:
                if _add_icon(hwnd):
                    user32.KillTimer(hwnd, RETRY_TIMER_ID)
                return 0

            if msg == WM_CLOSE:
                user32.KillTimer(hwnd, RETRY_TIMER_ID)
                user32.DestroyWindow(hwnd)
                return 0

            if msg == WM_DESTROY:
                user32.KillTimer(hwnd, RETRY_TIMER_ID)
                _remove_icon(hwnd)
                user32.PostQuitMessage(0)
                return 0

            return int(user32.DefWindowProcW(hwnd, msg, wparam, lparam))

        wndproc = WNDPROC(_wnd_proc)
        self._wndproc_ref = wndproc

        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = wndproc
        wc.hInstance = hinstance
        wc.lpszClassName = self._window_class

        atom = user32.RegisterClassExW(ctypes.byref(wc))
        if not atom and ctypes.get_last_error() != 1410:  # ERROR_CLASS_ALREADY_EXISTS
            self._running = False
            self._ready_event.set()
            return

        hwnd = user32.CreateWindowExW(
            0,
            self._window_class,
            "MethodOfLociTrayWindow",
            0,
            0,
            0,
            0,
            0,
            None,
            None,
            hinstance,
            None,
        )
        if not hwnd:
            self._running = False
            self._ready_event.set()
            return

        self._hicon = _load_icon()
        with self._lock:
            self._hwnd = int(hwnd)

        added = _add_icon(hwnd)
        if not added and self._allow_deferred_taskbar:
            # Windows login auto-start can race ahead of Explorer's Shell_TrayWnd;
            # keep the hidden message window alive and retry via WM_TIMER / TaskbarCreated.
            user32.SetTimer(hwnd, RETRY_TIMER_ID, 1500, None)
            self._started_ok = True
        else:
            self._started_ok = bool(added)
        self._ready_event.set()

        if not self._started_ok:
            user32.DestroyWindow(hwnd)
            if self._owns_icon and self._hicon:
                user32.DestroyIcon(self._hicon)
                self._hicon = 0
            with self._lock:
                self._hwnd = 0
                self._running = False
            return

        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

        if self._owns_icon and self._hicon:
            user32.DestroyIcon(self._hicon)
            self._hicon = 0
        try:
            user32.UnregisterClassW(self._window_class, hinstance)
        except Exception:
            pass
        with self._lock:
            self._hwnd = 0
            self._running = False
