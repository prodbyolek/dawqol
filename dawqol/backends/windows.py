from __future__ import annotations

import ctypes
import re
from ctypes import wintypes
from typing import Dict, List, Optional, Tuple

import psutil

from ..daws import recognise
from . import Window

user32 = ctypes.WinDLL("user32", use_last_error=True)
EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

# Explicit signatures: handles are 64-bit and would otherwise be truncated.
user32.EnumWindows.argtypes = [EnumProc, wintypes.LPARAM]
user32.EnumChildWindows.argtypes = [wintypes.HWND, EnumProc, wintypes.LPARAM]
user32.GetForegroundWindow.restype = wintypes.HWND
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetParent.argtypes = [wintypes.HWND]
user32.GetParent.restype = wintypes.HWND

FL_MAIN_CLASS = "TFruityLoopsMainForm"
FL_BROWSER_CLASS = "TSampleListForm"
FL_PLUGIN_CLASS = "TPluginForm"
_ICONS = re.compile("[\ue000-\uf8ff]")  # FL puts characters of its icon font in titles


class _ThreadInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hwndActive", wintypes.HWND),
        ("hwndFocus", wintypes.HWND),
        ("hwndCapture", wintypes.HWND),
        ("hwndMenuOwner", wintypes.HWND),
        ("hwndMoveSize", wintypes.HWND),
        ("hwndCaret", wintypes.HWND),
        ("rcCaret", wintypes.RECT),
    ]


user32.GetGUIThreadInfo.argtypes = [wintypes.DWORD, ctypes.POINTER(_ThreadInfo)]


def _title(hwnd) -> str:
    # GetWindowTextW reads the cached caption of other processes' windows, so a
    # DAW that is frozen while loading cannot hang us.
    buf = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, buf, 512)
    return _ICONS.sub("", buf.value).strip()


def _class(hwnd) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def _fl_class(hwnd) -> str:
    """FL opens plugins, its own devices and samples in the same kind of window.

    Only a hosted plugin has a wrapper panel inside, also while another tab shows.
    """
    name = _class(hwnd)
    if name == FL_PLUGIN_CLASS and any(
        _class(child) == "TWrapperSynthPanel" for child in _enumerate(user32.EnumChildWindows, hwnd)
    ):
        return "TWrapperPluginForm"
    return name


def _area(hwnd) -> int:
    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return max(0, rect.right - rect.left) * max(0, rect.bottom - rect.top)


def _exe(pid: int) -> str:
    try:
        process = psutil.Process(pid)
        try:
            return process.exe()
        except psutil.AccessDenied:
            return process.name()
    except psutil.Error:
        return ""


def _enumerate(enum, *args) -> List[int]:
    handles: List[int] = []

    @EnumProc
    def callback(hwnd, _):
        handles.append(hwnd)
        return True

    enum(*args, callback, 0)
    return handles


def list_windows() -> List[Window]:
    foreground = user32.GetForegroundWindow()
    exes: Dict[int, str] = {}
    result: List[Window] = []

    for hwnd in _enumerate(user32.EnumWindows):
        if not user32.IsWindowVisible(hwnd):
            continue
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value not in exes:
            exes[pid.value] = _exe(pid.value)
        exe = exes[pid.value]
        if not recognise(exe):  # what's open in other programs is none of our business
            continue
        title = _title(hwnd)
        if not title:
            continue
        window_class = _fl_class(hwnd)
        focused = hwnd == foreground
        result.append(Window(pid.value, title, exe, window_class, focused, _area(hwnd), handle=hwnd))

        if window_class == FL_MAIN_CLASS:
            result.extend(_fl_children(hwnd, pid.value, exe, focused))
    return result


def _focus(hwnd) -> Tuple[Optional[int], Optional[int]]:
    """The controls with the keyboard focus and with the text cursor in this window's thread."""
    info = _ThreadInfo(cbSize=ctypes.sizeof(_ThreadInfo))
    user32.GetGUIThreadInfo(user32.GetWindowThreadProcessId(hwnd, None), ctypes.byref(info))
    return info.hwndFocus, info.hwndCaret


def _parents(control: Optional[int]) -> List[int]:
    """This control, then everything it's in."""
    path: List[int] = []
    while control and len(path) < 50:
        path.append(control)
        control = user32.GetParent(control)
    return path


def _fl_children(main, pid: int, exe: str, main_focused: bool) -> List[Window]:
    """FL's plugins, mixer, piano roll etc. are child forms of its main window.

    They are never the foreground window, so the one in use is the one holding
    the keyboard focus. Plugins running in their own process keep that focus to
    themselves. Then it is the front-most form: children enumerate front to back,
    except that the Browser always comes first.
    """
    forms: List[Tuple[int, str, str]] = []
    for hwnd in _enumerate(user32.EnumChildWindows, main):
        window_class = _fl_class(hwnd)
        if not (window_class.startswith("T") and window_class.endswith("Form")):
            continue
        title = _title(hwnd)
        if title and user32.IsWindowVisible(hwnd):
            forms.append((hwnd, title, window_class))

    used = None
    if main_focused:
        handles = {hwnd for hwnd, _, _ in forms}
        front = [hwnd for hwnd, _, window_class in forms if window_class != FL_BROWSER_CLASS]
        used = next((h for h in _parents(_focus(main)[0]) if h in handles), front[0] if front else None)
    return [
        Window(pid, title, exe, window_class, hwnd == used, _area(hwnd), True)
        for hwnd, title, window_class in forms
    ]
