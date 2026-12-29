"""What Audio Monitor asks Windows for: a strip of the screen for a docked bar, a window that leaves the keyboard alone and lets clicks through,
and what other programs do meanwhile.

Everything here is in real pixels, and a place is (left, top, right, bottom)."""

from __future__ import annotations

import ctypes
import os
import sys
from ctypes import wintypes
from functools import lru_cache
from typing import Callable, NamedTuple, Optional, Tuple

import psutil

from ..monitor_shared import NAME, SLOT, SLOTS, slot_at

Place = Tuple[int, int, int, int]
MEMORY = NAME if getattr(sys, "frozen", False) else os.environ.get("DAWQOL_SHARED", NAME)  # a test has one of its own, so it never sees what's in a real DAW

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
user32 = ctypes.WinDLL("user32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)


class AppBar(ctypes.Structure):  # APPBARDATA
    _fields_ = [("size", wintypes.DWORD), ("window", wintypes.HWND), ("message", wintypes.UINT), ("edge", wintypes.UINT), ("place", wintypes.RECT),
                ("more", wintypes.LPARAM)]


class _Monitor(ctypes.Structure):  # MONITORINFO
    _fields_ = [("size", wintypes.DWORD), ("whole", wintypes.RECT), ("free", wintypes.RECT), ("flags", wintypes.DWORD)]


_ANY, _INT, _WINDOW = ctypes.c_void_p, ctypes.c_int, wintypes.HWND
for _library, _calls in ((user32, {
        "IsWindow": (wintypes.BOOL, _WINDOW), "IsWindowVisible": (wintypes.BOOL, _WINDOW), "IsIconic": (wintypes.BOOL, _WINDOW), "IsHungAppWindow": (wintypes.BOOL, _WINDOW),
        "GetWindowThreadProcessId": (wintypes.DWORD, _WINDOW, ctypes.POINTER(wintypes.DWORD)), "GetWindowRect": (wintypes.BOOL, _WINDOW, ctypes.POINTER(wintypes.RECT)),
        "GetForegroundWindow": (_WINDOW,), "GetShellWindow": (_WINDOW,), "GetAsyncKeyState": (ctypes.c_short, _INT), "GetCursorPos": (wintypes.BOOL, ctypes.POINTER(wintypes.POINT)),
        "GetWindowLongPtrW": (ctypes.c_ssize_t, _WINDOW, _INT), "SetWindowLongPtrW": (ctypes.c_ssize_t, _WINDOW, _INT, ctypes.c_ssize_t),
        "SetWindowPos": (wintypes.BOOL, _WINDOW, _WINDOW, _INT, _INT, _INT, _INT, wintypes.UINT), "RegisterWindowMessageW": (wintypes.UINT, wintypes.LPCWSTR),
        "MonitorFromPoint": (wintypes.HMONITOR, wintypes.POINT, wintypes.DWORD), "WindowFromPoint": (_WINDOW, wintypes.POINT), "GetAncestor": (_WINDOW, _WINDOW, wintypes.UINT),
        "GetMonitorInfoW": (wintypes.BOOL, wintypes.HMONITOR, ctypes.POINTER(_Monitor))}),
    (kernel32, {"SetErrorMode": (wintypes.UINT, wintypes.UINT), "CloseHandle": (wintypes.BOOL, wintypes.HANDLE), "QueryPerformanceCounter": (wintypes.BOOL, _ANY),
                "QueryPerformanceFrequency": (wintypes.BOOL, _ANY), "OpenFileMappingW": (wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR),
                "MapViewOfFile": (_ANY, wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_size_t), "UnmapViewOfFile": (wintypes.BOOL, _ANY),
                "OpenProcess": (wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD), "WaitForSingleObject": (wintypes.DWORD, wintypes.HANDLE, wintypes.DWORD),
                "GetProcessTimes": (wintypes.BOOL, wintypes.HANDLE, _ANY, _ANY, _ANY, _ANY)}),
    (shell32, {"SHAppBarMessage": (ctypes.c_size_t, wintypes.DWORD, ctypes.POINTER(AppBar))}),
    (dwmapi, {"DwmGetWindowAttribute": (ctypes.c_long, _WINDOW, wintypes.DWORD, _ANY, wintypes.DWORD)})):
    for _name, (_back, *_takes) in _calls.items():
        getattr(_library, _name).restype, getattr(_library, _name).argtypes = _back, _takes

# From the still copy that Windows shows of a window that hangs to the window itself. None for any other. Microsoft's documentation doesn't have it.
_original = getattr(user32, "HungWindowFromGhostWindow", None) or (lambda window: None)
_original.restype, _original.argtypes = _WINDOW, [_WINDOW]

ABM_NEW, ABM_REMOVE, ABM_QUERYPOS, ABM_SETPOS, ABM_ACTIVATE, ABM_WINDOWPOSCHANGED = 0, 1, 2, 3, 6, 9
ABN_POSCHANGED, ABN_FULLSCREENAPP = 1, 2
EDGES = {"top": 1, "bottom": 3}
WM_ACTIVATE, WM_ENDSESSION, WM_SETTINGCHANGE, WM_WINDOWPOSCHANGED, WM_DISPLAYCHANGE, WM_DPICHANGED = 0x06, 0x16, 0x1A, 0x47, 0x7E, 0x2E0
FREE_PART = 0x2F  # SPI_SETWORKAREA
STYLE, EX_STYLE = -16, -20
WS_CAPTION = 0xC00000
WS_EX_TOPMOST, WS_EX_TRANSPARENT, WS_EX_TOOLWINDOW, WS_EX_LAYERED, WS_EX_NOACTIVATE = 0x8, 0x20, 0x80, 0x80000, 0x8000000
ON_TOP, USUAL = wintypes.HWND(-1), wintypes.HWND(-2)
ONLY_ORDER = 0x13  # SWP_NOACTIVATE, SWP_NOSIZE and SWP_NOMOVE
SHIFT, LEFT_CONTROL, RIGHT_CONTROL, LEFT_ALT, RIGHT_ALT = 0x10, 0xA2, 0xA3, 0xA4, 0xA5
OTHER_DESKTOP = 2  # DWM_CLOAKED_SHELL
NOWHERE = -100000


# The bar's space

def release(window: int) -> None:
    """Gives back the space of a bar, also when its window is gone."""
    shell32.SHAppBarMessage(ABM_REMOVE, AppBar(size=ctypes.sizeof(AppBar), window=window))


class Dock:
    """The space of a bar at a screen's edge, where the windows of other programs don't go."""

    def __init__(self, window: int, send: Callable[[int, AppBar], int] = shell32.SHAppBarMessage) -> None:
        self.window, self.taken, self._send = window, False, send
        self.message = user32.RegisterWindowMessageW("dawqol-monitor-appbar")
        self._born = user32.RegisterWindowMessageW("TaskbarCreated")

    def take(self, screen: Place, edge: str, height: int) -> Place:
        """Where the bar goes. Ask again whenever something about the screen, the edge or the height is new."""
        left, top, right, bottom = screen
        bar = self._bar(edge=EDGES[edge], place=wintypes.RECT(left, top if edge == "top" else bottom - height, right, top + height if edge == "top" else bottom))
        if not self.taken:
            self.taken = bool(self._send(ABM_NEW, self._bar()))
        if self.taken:
            self._send(ABM_QUERYPOS, bar)  # the taskbar and other bars stay where they are, and ours gets out of their way
            if edge == "top":
                bar.place.bottom = bar.place.top + height
            else:
                bar.place.top = bar.place.bottom - height
            self._send(ABM_SETPOS, bar)
        return bar.place.left, bar.place.top, bar.place.right, bar.place.bottom

    def give_back(self) -> None:
        if self.taken:
            self.taken = False
            self._send(ABM_REMOVE, self._bar())

    def heard(self, message: int, wparam: int, lparam: int) -> str:
        """For every message that the bar's window gets. "again": take the space again. "full": a program fills the screen now, or no longer does."""
        if message == self.message:
            return {ABN_POSCHANGED: "again", ABN_FULLSCREENAPP: "full"}.get(wparam, "")
        if message in (WM_DISPLAYCHANGE, WM_DPICHANGED):
            return "again"
        if not self.taken:
            return "again" if message == WM_SETTINGCHANGE and wparam == FREE_PART else ""
        if message == self._born:  # Explorer started again, and knows none of the bars any more. Or the main screen has another scaling, and it takes none in twice
            self.give_back()
            return "again"
        if message == WM_ENDSESSION and wparam:
            self.give_back()
        elif message in (WM_ACTIVATE, WM_WINDOWPOSCHANGED):
            self._send(ABM_ACTIVATE if message == WM_ACTIVATE else ABM_WINDOWPOSCHANGED, self._bar())
        return ""

    def _bar(self, **more) -> AppBar:
        return AppBar(size=ctypes.sizeof(AppBar), window=self.window, message=self.message, **more)


# Our window

def no_boxes() -> None:
    """When this program falls over, it's simply gone. A box of Windows' about that would keep the dead bar on the screen until somebody clicks."""
    kernel32.SetErrorMode(3)  # SEM_FAILCRITICALERRORS and SEM_NOGPFAULTERRORBOX


def harden(window: int) -> None:
    """It never gets the keyboard, has no button in the taskbar, is made of see-through pixels, and stays on top."""
    style = user32.GetWindowLongPtrW(window, EX_STYLE)
    user32.SetWindowLongPtrW(window, EX_STYLE, style | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_LAYERED)
    lift(window)


def lift(window: int) -> None:
    """On top of all the others. For a program that nobody works in, Windows says yes and may do nothing, however often it's asked, until the
    window has been put among the usual ones once."""
    for _ in range(10):
        user32.SetWindowPos(window, ON_TOP, 0, 0, 0, 0, ONLY_ORDER)
        if user32.GetWindowLongPtrW(window, EX_STYLE) & WS_EX_TOPMOST:
            return
        user32.SetWindowPos(window, USUAL, 0, 0, 0, 0, ONLY_ORDER)


def let_through(window: int, on: bool) -> None:
    """Clicks go to whatever is below it."""
    style = user32.GetWindowLongPtrW(window, EX_STYLE)
    user32.SetWindowLongPtrW(window, EX_STYLE, style | WS_EX_TRANSPARENT if on else style & ~WS_EX_TRANSPARENT)


# The mouse and the keys

def pointer() -> Tuple[int, int]:
    at = wintypes.POINT()
    return (at.x, at.y) if user32.GetCursorPos(at) else (NOWHERE, NOWHERE)  # none while Windows asks for a password


def held(choice: int) -> bool:
    """Whether these keys are down: 0 Ctrl+Alt, 1 Ctrl+Shift, 2 Alt+Shift. AltGr presses the left Ctrl too, and is neither: somebody types."""
    left, right = _down(LEFT_CONTROL), _down(RIGHT_ALT)
    control = _down(RIGHT_CONTROL) or left and not right
    alt = _down(LEFT_ALT) or right and not left
    return (control and alt, control and _down(SHIFT), alt and _down(SHIFT))[choice]


def _down(key: int) -> bool:
    return user32.GetAsyncKeyState(key) < 0


# The others

def exists(window: int, pid: int) -> bool:
    """Whether this window is still there, however hidden. Windows gives its number to another one some day, so it's asked whose it is."""
    return bool(user32.IsWindow(window)) and _owner(window) == pid


def shows(window: int) -> bool:
    """Whether somebody can see this window: it's there, not minimized, and not on another of Windows' desktops. One that hangs counts as before."""
    if user32.IsIconic(window):
        return False
    if user32.IsHungAppWindow(window):
        return True
    away = wintypes.DWORD()
    dwmapi.DwmGetWindowAttribute(window, 14, ctypes.byref(away), ctypes.sizeof(away))
    return bool(user32.IsWindowVisible(window)) and not away.value & OTHER_DESKTOP


def in_front(pid: int) -> bool:
    """Whether somebody works in this program right now."""
    return _is_of(_owner(_front()), pid)


def covered(x: int, y: int, pid: int) -> bool:
    """Whether a game or a film fills the whole screen that this pixel is on. It goes on there while somebody works on another screen, so it's either
    what's in front or what lies in the middle of that screen. Where somebody works in the DAW, nothing covers it."""
    screen, front = whole(x, y), _front()
    place = _place(front)
    if place and in_front(pid) and whole(*_middle(place)) == screen:
        return False
    return any(_fills(window, screen, pid) for window in (front, _at(*_middle(screen))))


def fills(window: int, x: int, y: int) -> bool:
    """Whether this window fills the whole screen that this pixel is on, as Live's does after F11. A maximized one has a title bar, or it leaves the strip of
    a docked bar free."""
    place = _place(window)
    return bool(place) and not _has_caption(window) and _holds(place, whole(x, y))


def whole(x: int, y: int) -> Place:
    """The screen that this pixel is on."""
    return _screen(user32.MonitorFromPoint(wintypes.POINT(x, y), 2)).whole


def free(x: int, y: int) -> Place:
    """The same without the taskbar and all docked bars."""
    return _screen(user32.MonitorFromPoint(wintypes.POINT(x, y), 2)).free


class _Screen(NamedTuple):
    whole: Place
    free: Place


def _screen(monitor) -> _Screen:
    found = _Monitor(size=ctypes.sizeof(_Monitor))
    user32.GetMonitorInfoW(monitor, found)
    return _Screen(*((part.left, part.top, part.right, part.bottom) for part in (found.whole, found.free)))


def _is_of(owner: int, pid: int) -> bool:
    """Whether it's this program, or one that it started, as FL and Live do for some plugins."""
    return owner == pid or bool(owner) and pid in _started_by(owner)


def _fills(window: int, screen: Place, pid: int) -> bool:
    """The desktop fills it too, a maximized window has a title bar, and neither the DAW nor one of our own windows is meant."""
    owner, place = _owner(window), _place(window)
    if not owner or not place or owner in (_shell(), os.getpid()) or _has_caption(window) or _is_of(owner, pid):
        return False
    return _holds(place, screen)


def _holds(place: Place, screen: Place) -> bool:
    return place[0] <= screen[0] and place[1] <= screen[1] and place[2] >= screen[2] and place[3] >= screen[3]


def _middle(place: Place) -> Tuple[int, int]:
    return (place[0] + place[2]) // 2, (place[1] + place[3]) // 2


def _place(window: int) -> Optional[Place]:
    found = wintypes.RECT()
    return (found.left, found.top, found.right, found.bottom) if user32.GetWindowRect(window, found) else None


def _has_caption(window: int) -> bool:
    return user32.GetWindowLongPtrW(window, STYLE) & WS_CAPTION == WS_CAPTION


def _front() -> int:
    return user32.GetForegroundWindow() or 0


def _at(x: int, y: int) -> int:
    """The window that a click there would reach. It goes through one that nobody sees, as the overlays of graphics cards are that lie over everything all day."""
    return user32.GetAncestor(user32.WindowFromPoint(wintypes.POINT(x, y)), 2) or 0


def _shell() -> int:
    return _owner(user32.GetShellWindow() or 0)


def _owner(window: int) -> int:
    """Whose window it is. While a program hangs, Windows shows a still copy of its window that belongs to Windows itself, and FL's fills the whole screen
    as a film would. It counts as the program's."""
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(_original(window) or window, pid)
    return pid.value


def _started_by(pid: int) -> Tuple[int, ...]:
    """The program that started this one, the one that started that, and so on."""
    try:
        return _parents(pid, psutil.Process(pid).create_time())
    except psutil.Error:
        return ()


@lru_cache(maxsize=64)
def _parents(pid: int, since: float) -> Tuple[int, ...]:
    return tuple(each.pid for each in psutil.Process(pid).parents())


# The plugin's memory

READING = 4  # FILE_MAP_READ
ASK_AND_WAIT = 0x101000  # PROCESS_QUERY_LIMITED_INFORMATION and SYNCHRONIZE
SINCE_1970 = 116444736000000000  # Windows counts from 1601, in ten millionths of a second
MOMENT = 20  # of these: as exact as psutil's number is


def shared(name: str = MEMORY) -> Optional[bytes]:
    """All that the copies of the plugin say, without their sound. None when no DAW has one. It's opened, copied and closed again each time, so nothing
    of it stays alive because of us."""
    mapping = kernel32.OpenFileMappingW(READING, False, name)
    if not mapping:
        return None
    view = kernel32.MapViewOfFile(mapping, READING, 0, 0, slot_at(SLOTS))
    kernel32.CloseHandle(mapping)
    if not view:
        return None
    try:
        return _copied(view, 0, slot_at(0)) + b"".join(_whole(view, number) for number in range(SLOTS))
    finally:
        kernel32.UnmapViewOfFile(view)


def _whole(view: int, number: int) -> bytes:
    """One slot, with what the DAW says about its channel as the plugin meant it: that part's number is odd while it's written, and another one afterwards."""
    at = SLOT["names"][0]
    now = ctypes.c_uint32.from_address(view + slot_at(number) + at)
    for _ in range(3):
        before = now.value
        copy = _copied(view, slot_at(number), slot_at(1) - slot_at(0))
        if before == now.value:
            return copy  # if it's odd, whoever reads this sees it
    return copy[:at] + bytes([copy[at] | 1]) + copy[at + 1:]


def _copied(view: int, start: int, size: int) -> bytes:
    return ctypes.string_at(view + start, size)


def ticks() -> Tuple[int, int]:
    """The clock that the plugin has too, and how often it ticks in a second."""
    now, second = ctypes.c_int64(), ctypes.c_int64()
    kernel32.QueryPerformanceCounter(ctypes.byref(now))
    kernel32.QueryPerformanceFrequency(ctypes.byref(second))
    return now.value, second.value


def is_the_daws(pid: int, started: int, daw: int) -> bool:
    """Whether a copy of the plugin is in this DAW: in the DAW itself, or in an ilbridge.exe that it started, where FL runs plugins on the side. It also has
    to be the program from then: Windows gives the number of one that's gone to another."""
    return bool(started) and abs(born(pid) - started) <= MOMENT and (pid == daw or _bridge_of(pid, started) == daw)


def born(pid: int) -> int:
    """When this program was started, as Windows counts. 0 when it doesn't run."""
    process = kernel32.OpenProcess(ASK_AND_WAIT, False, pid)
    if not process:
        if ctypes.get_last_error() != 5:
            return 0
        try:  # it runs as administrator
            return round(psutil.Process(pid).create_time() * 1e7) + SINCE_1970
        except psutil.Error:
            return 0
    times = (wintypes.FILETIME * 4)()
    known = kernel32.GetProcessTimes(process, *(ctypes.byref(times, number * ctypes.sizeof(wintypes.FILETIME)) for number in range(4)))
    runs = kernel32.WaitForSingleObject(process, 0) != 0
    kernel32.CloseHandle(process)
    return times[0].dwHighDateTime << 32 | times[0].dwLowDateTime if known and runs else 0


@lru_cache(maxsize=64)
def _bridge_of(pid: int, started: int) -> int:
    """The program that started this ilbridge.exe. 0 for any other program."""
    try:
        program = psutil.Process(pid)
        above = program.parent() if program.name().lower() == "ilbridge.exe" else None
        return above.pid if above else 0
    except psutil.Error:
        return 0
