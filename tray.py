"""System-tray supervisor for the Vaillant local monitor.

Runs hidden (pythonw), hosts a Windows tray icon, and keeps app.py alive.
No third-party dependencies: only ctypes / standard library.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent
DATA_DIR = BASE / "data"
LOG_PATH = DATA_DIR / "tray.log"
DB_PATH = DATA_DIR / "monitor.db"
APP_PATH = BASE / "app.py"
URL = "http://127.0.0.1:8765/"
HEALTH_URL = URL + "api/health"

try:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    pass


_log_table_ready = False


def ensure_log_table() -> None:
    global _log_table_ready
    if _log_table_ready:
        return
    try:
        with sqlite3.connect(DB_PATH, timeout=10) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS collector_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    level TEXT NOT NULL,
                    event TEXT NOT NULL,
                    message TEXT NOT NULL,
                    detail TEXT,
                    source TEXT NOT NULL DEFAULT 'collector'
                )
                """
            )
            columns = {
                row[1] for row in conn.execute("PRAGMA table_info(collector_logs)")
            }
            if "source" not in columns:
                conn.execute(
                    "ALTER TABLE collector_logs ADD COLUMN source TEXT NOT NULL DEFAULT 'collector'"
                )
            _log_table_ready = True
    except Exception:
        pass


def log(message: str) -> None:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{stamp}] {message}"
    try:
        with LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass
    upper = message.upper()
    if any(word in upper for word in ("FAILED", "ERROR", "FATAL", "EXCEPTION")):
        level = "ERROR"
    elif any(word in upper for word in ("WARN", "EXITED RC", "ANOTHER TRAY")):
        level = "WARN"
    else:
        level = "INFO"
    ensure_log_table()
    try:
        with sqlite3.connect(DB_PATH, timeout=10) as conn:
            conn.execute(
                """
                INSERT INTO collector_logs (ts, level, event, message, detail, source)
                VALUES (?,?,?,?,?,?)
                """,
                (time.time(), level, "tray", message, None, "tray"),
            )
    except Exception:
        pass
    print(line, flush=True)


def http_ok() -> bool:
    try:
        with urllib.request.urlopen(HEALTH_URL, timeout=1.5) as response:
            return response.status == 200
    except Exception:
        return False


def pythonw_path() -> str:
    """Return pythonw.exe next to the running interpreter, without hardcoded paths."""
    executable = Path(sys.executable)
    if executable.name.lower() == "pythonw.exe":
        return str(executable)
    sibling = executable.with_name("pythonw.exe")
    if sibling.exists():
        return str(sibling)
    found = shutil.which("pythonw.exe") or shutil.which("pythonw")
    return found or str(executable)


# ---------------------------------------------------------------------------
# Windows API declarations
# ---------------------------------------------------------------------------
user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)

WM_USER = 0x0400
WM_TRAYICON = WM_USER + 1
WM_COMMAND = 0x0111
WM_DESTROY = 0x0002
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002
NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004
NIF_INFO = 0x00000010

IDI_APPLICATION = 32512
MF_STRING = 0x00000000
MF_SEPARATOR = 0x00000800
TPM_LEFTALIGN = 0x0000
TPM_RIGHTBUTTON = 0x0002

MENU_OPEN = 1
MENU_RESTART = 2
MENU_EXIT = 3

CREATE_NO_WINDOW = 0x08000000
ERROR_ALREADY_EXISTS = 183

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(
    LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
)


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_byte * 8),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uTimeout", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", GUID),
        ("hBalloonIcon", wintypes.HICON),
    ]


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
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
    ]


class MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", wintypes.WPARAM),
        ("lParam", wintypes.LPARAM),
        ("time", wintypes.DWORD),
        ("pt", wintypes.POINT),
        ("lPrivate", wintypes.DWORD),
    ]


user32.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
user32.LoadIconW.restype = wintypes.HICON
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
]
user32.CreateWindowExW.restype = wintypes.HWND
user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
user32.RegisterClassW.restype = wintypes.ATOM
user32.CreatePopupMenu.restype = wintypes.HMENU
user32.AppendMenuW.argtypes = [
    wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR
]
user32.TrackPopupMenu.argtypes = [
    wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, wintypes.HWND, ctypes.c_void_p,
]
user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.DefWindowProcW.argtypes = [
    wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
]
user32.DefWindowProcW.restype = LRESULT
user32.GetMessageW.argtypes = [
    ctypes.POINTER(MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT
]
user32.GetMessageW.restype = ctypes.c_ssize_t
user32.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
user32.DestroyMenu.argtypes = [wintypes.HMENU]
user32.PostQuitMessage.argtypes = [ctypes.c_int]
shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
shell32.Shell_NotifyIconW.restype = wintypes.BOOL
kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateMutexW.restype = wintypes.HANDLE
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE


# ---------------------------------------------------------------------------
# Supervisor state
# ---------------------------------------------------------------------------
state = {
    "stop": threading.Event(),
    "child": None,
    "hwnd": None,
    "nid": None,
    "mutex": None,
    "lock": threading.Lock(),
    "app_log": None,
    "restarting": False,
}


def start_child() -> None:
    with state["lock"]:
        if state["stop"].is_set():
            return
        child = state["child"]
        if child is not None and child.poll() is None:
            return
        if http_ok():
            log("service already reachable, skip launching child")
            return
        try:
            if state["app_log"] is None or state["app_log"].closed:
                state["app_log"] = (DATA_DIR / "app.log").open("a", encoding="utf-8")
            state["child"] = subprocess.Popen(
                [pythonw_path(), str(APP_PATH)],
                cwd=str(BASE),
                stdin=subprocess.DEVNULL,
                stdout=state["app_log"],
                stderr=subprocess.STDOUT,
                creationflags=CREATE_NO_WINDOW,
            )
            log(f"child started pid={state['child'].pid}")
            notify("威能监控", "采集服务已启动")
        except Exception as error:
            log(f"child start failed: {error}")


def stop_child() -> None:
    with state["lock"]:
        child = state["child"]
        state["child"] = None
    if child is not None and child.poll() is None:
        try:
            child.terminate()
            child.wait(timeout=5)
            log(f"child terminated pid={child.pid}")
        except Exception as error:
            log(f"child terminate failed: {error}")


def supervisor() -> None:
    log("supervisor thread started")
    while not state["stop"].is_set():
        try:
            child = state["child"]
            if child is not None and child.poll() is not None:
                log(f"child exited rc={child.returncode}, restarting in 2s")
                state["child"] = None
                time.sleep(2)
                start_child()
            elif child is None and not http_ok():
                start_child()
        except Exception as error:
            log(f"supervisor error: {error}")
        state["stop"].wait(2)
    log("supervisor thread stopped")


def open_dashboard() -> None:
    try:
        os.startfile(URL)
        log("dashboard opened")
    except Exception as error:
        log(f"open dashboard failed: {error}")


def restart_service() -> None:
    log("manual restart requested")
    stop_child()
    time.sleep(1)
    start_child()


def notify(title: str, message: str) -> None:
    nid = state["nid"]
    if nid is None or state["hwnd"] is None:
        return
    try:
        nid.uFlags = NIF_INFO
        nid.szInfo = message
        nid.szInfoTitle = title
        shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
    except Exception:
        pass


def show_menu(hwnd: wintypes.HWND) -> None:
    menu = user32.CreatePopupMenu()
    if not menu:
        return
    user32.AppendMenuW(menu, MF_STRING, MENU_OPEN, "打开看板")
    user32.AppendMenuW(menu, MF_STRING, MENU_RESTART, "重启采集服务")
    user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
    user32.AppendMenuW(menu, MF_STRING, MENU_EXIT, "退出守护")
    point = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(point))
    try:
        user32.SetForegroundWindow(hwnd)
        user32.TrackPopupMenu(
            menu, TPM_LEFTALIGN | TPM_RIGHTBUTTON,
            point.x, point.y, 0, hwnd, None,
        )
    finally:
        user32.DestroyMenu(menu)


def quit_tray() -> None:
    log("tray exit requested")
    state["stop"].set()
    stop_child()
    nid = state["nid"]
    if nid is not None:
        try:
            shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
        except Exception:
            pass
    try:
        if state["app_log"] is not None and not state["app_log"].closed:
            state["app_log"].close()
    except Exception:
        pass
    user32.PostQuitMessage(0)


@WNDPROC
def wnd_proc(hwnd, message, wparam, lparam):
    if message == WM_TRAYICON:
        mouse = lparam & 0xFFFF
        if mouse in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
            open_dashboard()
        elif mouse == WM_RBUTTONUP:
            show_menu(hwnd)
        return 0
    if message == WM_COMMAND:
        command = wparam & 0xFFFF
        if command == MENU_OPEN:
            open_dashboard()
        elif command == MENU_RESTART:
            restart_service()
        elif command == MENU_EXIT:
            quit_tray()
        return 0
    if message == WM_DESTROY:
        user32.PostQuitMessage(0)
        return 0
    return user32.DefWindowProcW(hwnd, message, wparam, lparam)


def run() -> int:
    ctypes.set_last_error(0)
    mutex = kernel32.CreateMutexW(None, True, "VaillantMonitorTray")
    state["mutex"] = mutex
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        log("another tray supervisor already running, exit")
        return 0

    hinst = kernel32.GetModuleHandleW(None)
    wc = WNDCLASSW()
    wc.style = 0
    wc.lpfnWndProc = wnd_proc
    wc.cbClsExtra = 0
    wc.cbWndExtra = 0
    wc.hInstance = hinst
    wc.hIcon = None
    wc.hCursor = wintypes.HANDLE()
    wc.hbrBackground = None
    wc.lpszMenuName = None
    wc.lpszClassName = "VaillantMonitorTrayClass"
    if not user32.RegisterClassW(ctypes.byref(wc)):
        if ctypes.get_last_error() != 1410:
            log(f"RegisterClassW failed: {ctypes.get_last_error()}")

    hwnd = user32.CreateWindowExW(
        0, "VaillantMonitorTrayClass", "Vaillant Monitor Tray",
        0, 0, 0, 0, 0,
        wintypes.HWND(-3), None, hinst, None,
    )
    if not hwnd:
        log(f"CreateWindowExW failed: {ctypes.get_last_error()}")
        return 1
    state["hwnd"] = hwnd

    icon = user32.LoadIconW(
        None, ctypes.cast(ctypes.c_void_p(IDI_APPLICATION), wintypes.LPCWSTR)
    )
    nid = NOTIFYICONDATAW()
    nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
    nid.hWnd = hwnd
    nid.uID = 1
    nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
    nid.uCallbackMessage = WM_TRAYICON
    nid.hIcon = icon
    nid.szTip = "威能地暖监控"
    if not shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)):
        log("Shell_NotifyIconW NIM_ADD failed")
        return 1
    state["nid"] = nid
    log("tray icon added")

    thread = threading.Thread(target=supervisor, daemon=True)
    thread.start()
    start_child()

    msg = MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))

    log("message loop ended")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(run())
    except Exception as error:
        log(f"fatal error: {error}")
        sys.exit(1)
