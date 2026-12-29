"""Picks a theme in Ableton Live: opens its Settings, chooses from the list there, and closes them again.

Live offers no other way. This takes about half a second and works while you're in another program. It never
touches the mouse or the keyboard, because Live's controls can be used through the interface for screen readers
(UI Automation). That one is made of COM objects, whose functions have numbers instead of names.
"""

from __future__ import annotations

import ctypes
import os
import time
import uuid
from ctypes import wintypes
from pathlib import Path
from typing import Callable, Container, List, Optional, Tuple

from ..skins import DEFAULT
from .windows import _exe, user32

WINDOW_CLASS = "Ableton Live Window Class"  # the main window, Settings and dialogs
SETTINGS_KEYS = "+,"  # how the menu entry ends, in every language: "Settings…\tCtrl+,"
PATIENCE = 6.0
ASKS = False  # nobody has to let us into its folder of themes

user32.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR]
user32.FindWindowExW.restype = wintypes.HWND
user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetWindow.restype = wintypes.HWND
user32.IsWindow.argtypes = user32.IsWindowEnabled.argtypes = user32.IsHungAppWindow.argtypes = [wintypes.HWND]
user32.GetMenu.argtypes = [wintypes.HWND]
user32.GetMenu.restype = wintypes.HMENU
user32.GetSubMenu.argtypes = [wintypes.HMENU, ctypes.c_int]
user32.GetSubMenu.restype = wintypes.HMENU
user32.GetMenuItemCount.argtypes = [wintypes.HMENU]
user32.GetMenuItemID.argtypes = [wintypes.HMENU, ctypes.c_int]
user32.GetMenuItemID.restype = wintypes.UINT
user32.GetMenuStringW.argtypes = [wintypes.HMENU, wintypes.UINT, wintypes.LPWSTR, ctypes.c_int, wintypes.UINT]
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.IsIconic.argtypes = [wintypes.HWND]
WM_CLOSE, WM_COMMAND, GW_OWNER, MF_BYPOSITION, CLOAKED = 0x10, 0x111, 4, 0x400, 14
dwmapi = ctypes.WinDLL("dwmapi")
dwmapi.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]


class Busy(Exception):
    """Not now, but worth another try later."""


class Unable(Exception):
    """This Live doesn't have the controls. Someone has to pick the theme by hand."""


# ---------- COM ----------

ole32 = ctypes.WinDLL("ole32")
oleaut32 = ctypes.WinDLL("oleaut32")
oleaut32.SysAllocString.argtypes = [wintypes.LPCWSTR]
oleaut32.SysAllocString.restype = ctypes.c_void_p
oleaut32.SysFreeString.argtypes = [ctypes.c_void_p]


class _Guid(ctypes.Structure):
    _fields_ = [("bytes", ctypes.c_ubyte * 16)]

    def __init__(self, text: str):
        super().__init__((ctypes.c_ubyte * 16)(*uuid.UUID(text).bytes_le))


class _Variant(ctypes.Structure):
    _fields_ = [("type", ctypes.c_ushort), ("reserved", ctypes.c_ushort * 3), ("value", ctypes.c_void_p), ("rest", ctypes.c_void_p)]


ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
ole32.CoCreateInstance.argtypes = [ctypes.POINTER(_Guid), ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Guid),
                                   ctypes.POINTER(ctypes.c_void_p)]
ole32.CoCreateInstance.restype = ctypes.HRESULT

INVOKE = (10000, _Guid("fb377fbe-8ea6-46d5-9c73-6499642d3059"))
VALUE = (10002, _Guid("a94cd8b1-0844-4cd6-9d2d-640537ab39e9"))
EXPAND = (10005, _Guid("619be086-1f4e-4ee4-bafa-210128738730"))
AUTOMATION_ID, CONTROL_TYPE, MENU_ITEM = 30011, 30003, 50011
DESCENDANTS = ctypes.c_int(4)


class _Object:
    """A COM object, or nothing."""

    def __init__(self, pointer: Optional[int]):
        self._pointer = pointer

    def __bool__(self) -> bool:
        return bool(self._pointer)

    def __del__(self):
        if self._pointer:
            self._function(2, ctypes.c_ulong)()  # Release

    def _function(self, number: int, result, *types):
        table = ctypes.cast(self._pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
        function = ctypes.WINFUNCTYPE(result, ctypes.c_void_p, *types)(table[number])
        return lambda *arguments: function(self._pointer, *arguments)

    def call(self, number: int, *arguments) -> None:
        """Raises OSError when it fails."""
        self._function(number, ctypes.HRESULT, *map(type, arguments))(*arguments)

    def get(self, number: int, *arguments) -> "_Object":
        found = ctypes.c_void_p()
        self.call(number, *arguments, ctypes.pointer(found))
        return _Object(found.value)

    def text(self, number: int) -> str:
        found = ctypes.c_void_p()
        self.call(number, ctypes.pointer(found))
        if not found.value:
            return ""
        try:
            return ctypes.wstring_at(found.value)
        finally:
            oleaut32.SysFreeString(found)

    # Only for elements on the screen:

    def find(self, condition: "_Object") -> "_Object":
        return self.get(5, DESCENDANTS, condition._as_argument())

    def find_all(self, condition: "_Object") -> List["_Object"]:
        found, count = self.get(6, DESCENDANTS, condition._as_argument()), ctypes.c_int()
        if not found:
            return []
        found.call(3, ctypes.pointer(count))
        return [found.get(4, ctypes.c_int(at)) for at in range(count.value)]

    def ability(self, which: Tuple[int, _Guid]) -> "_Object":
        """What can be done with it: INVOKE (press), VALUE (read) or EXPAND (open)."""
        number, guid = which
        return self.get(14, ctypes.c_int(number), ctypes.pointer(guid))

    @property
    def name(self) -> str:
        return self.text(23)

    def _as_argument(self) -> ctypes.c_void_p:
        return ctypes.c_void_p(self._pointer)


class _Screen:
    """The way to everything that's on the screen. Belongs to one thread."""

    def __init__(self):
        ole32.CoInitializeEx(None, 0)
        found = ctypes.c_void_p()
        ole32.CoCreateInstance(_Guid("ff48dba4-60ef-4201-aa87-54103eef594e"), None, 1,
                               _Guid("30cbe57d-d9d0-452a-ab13-7ac5ac4825ee"), ctypes.byref(found))
        self._automation = _Object(found.value)

    def window(self, handle: int) -> _Object:
        return self._automation.get(6, wintypes.HWND(handle))

    def where(self, feature: int, wanted) -> _Object:
        """Matches elements by one of their features."""
        text = oleaut32.SysAllocString(wanted) if isinstance(wanted, str) else None
        try:
            return self._automation.get(23, ctypes.c_int(feature), _Variant(8 if text else 3, value=text or wanted))
        finally:
            oleaut32.SysFreeString(text)


# ---------- Live ----------

def theme_folders() -> List[Path]:
    """Where each installed Live keeps its themes."""
    return sorted(Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData"), "Ableton").glob("Live */Resources/Themes"))


def themes_of(program: str) -> Path:
    return Path(program).parent.parent / "Resources" / "Themes"


def name_of(folder: Path) -> str:
    """Whose themes these are: "Live 12 Suite"."""
    return folder.parents[1].name


def _windows() -> List[int]:
    found, window = [], None
    while len(found) < 100:
        window = user32.FindWindowExW(None, window, WINDOW_CLASS, None)
        if not window:
            break
        found.append(window)
    return found


def running() -> List[Tuple[int, str]]:
    """Every open Live: its main window, the only one with a menu, and its program file."""
    found = []
    for window in _windows():
        if user32.GetMenu(window) and user32.IsWindowVisible(window):
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(window, ctypes.byref(pid))
            found.append((window, _exe(pid.value)))
    return found


def busy(window: int) -> str:
    """Why Live can't change its theme right now, if that's so."""
    elsewhere = wintypes.DWORD()  # it's on another virtual desktop
    dwmapi.DwmGetWindowAttribute(window, CLOAKED, ctypes.byref(elsewhere), ctypes.sizeof(elsewhere))
    if elsewhere or user32.IsIconic(window):
        return "hidden"  # when it changes while it's minimised, it sometimes paints only half of itself afterwards
    return "busy" if user32.IsHungAppWindow(window) or not user32.IsWindowEnabled(window) else ""


def _owned_by(window: int) -> List[int]:
    """The Settings belong to the main window, and an open list is a window that belongs to the Settings."""
    return [each for each in _windows() if user32.GetWindow(each, GW_OWNER) == window and user32.IsWindowVisible(each)]


def _wait(check: Callable, seconds: float = PATIENCE):
    end = time.monotonic() + seconds
    while True:
        result = check()
        if result or time.monotonic() > end:
            return result
        time.sleep(0.02)


def _settings_entry(menu) -> Optional[int]:
    for at in range(user32.GetMenuItemCount(menu)):
        below, text = user32.GetSubMenu(menu, at), ctypes.create_unicode_buffer(200)
        user32.GetMenuStringW(menu, at, text, 200, MF_BYPOSITION)
        entry = _settings_entry(below) if below else user32.GetMenuItemID(menu, at) if text.value.endswith(SETTINGS_KEYS) else None
        if entry:
            return entry
    return None


class Chooser:
    """The list of themes in Live's Settings. Use it in a "with" block, which closes them again if they weren't open.

    When something doesn't happen in time, that's a TimeoutError, which is an OSError like the problems of COM objects.
    """

    def __init__(self, window: int):
        self._main = window
        self._screen = _Screen()
        self._tab = self._screen.where(AUTOMATION_ID, "ThemeColorsTabButton")
        self._list = self._screen.where(AUTOMATION_ID, "ThemeColors.ThemeChooser")
        self._entries = self._screen.where(CONTROL_TYPE, MENU_ITEM)
        self._open = self._leave_open = None
        self._front = None  # the window you're in, unless that's one of Live's
        self._offered: List[str] = []  # what was in the list the last time it was open
        self._stay_behind()

    def __enter__(self) -> "Chooser":
        if busy(self._main):
            raise Busy
        entry = _settings_entry(user32.GetMenu(self._main))
        if not entry:
            raise Unable("no Settings in the menu")
        self._leave_open = self._settings()
        if self._leave_open:  # its list is as old as the window
            self._close(self._leave_open)
        user32.PostMessageW(self._main, WM_COMMAND, entry, 0)
        self._open = _wait(self._settings)
        if not self._open:
            raise TimeoutError("the Settings didn't open")
        try:
            element = self._screen.window(self._open)
            self._chooser = element.find(self._list)
            if not self._chooser:
                element.find(self._tab).ability(INVOKE).call(3)
                self._chooser = _wait(lambda: element.find(self._list))
            if not self._chooser:
                raise Unable("no list of themes in the Settings")
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_error) -> None:
        self._chooser = None
        if not self._leave_open:
            self._close(self._open)

    def _stay_behind(self) -> None:
        """The list takes the focus while it's open. The window you're in gets it back as soon as Live has changed."""
        front, ours = user32.GetForegroundWindow(), _windows()
        if front and front not in ours:
            self._front = front
        elif front != self._main and self._front:
            user32.SetForegroundWindow(self._front)

    def _close(self, window: int) -> None:
        self._stay_behind()
        user32.PostMessageW(window, WM_CLOSE, 0, 0)
        _wait(lambda: not user32.IsWindowVisible(window), 2)

    def _settings(self) -> Optional[int]:
        for window in _owned_by(self._main):
            try:
                if self._screen.window(window).find(self._tab):
                    return window
            except OSError:
                pass  # it closed just now
        return None

    @property
    def current(self) -> str:
        return self._chooser.ability(VALUE).text(4)

    def choose(self, name: str) -> None:
        """Returns once Live has really changed. Closing the Settings before that would undo it."""
        for last in (False, False, True):
            try:
                if self._pick(name):
                    return
            except OSError:
                if last:
                    raise
        raise TimeoutError(f"still {self.current}")

    def _pick(self, name: str) -> bool:
        """Says whether it worked. The list closes by itself when you click into another window right then."""
        if self.current == name:
            return True
        opener = self._chooser.ability(EXPAND)
        opener.call(3)
        entries = _wait(lambda: [each for window in _owned_by(self._open) for each in self._screen.window(window).find_all(self._entries)], 1)
        if not entries:
            return False
        self._offered = [each.name for each in entries]
        at = self._where(name)
        if at is None:
            opener.call(4)
            raise Unable(f"{name} isn't in the list")
        entries[at].ability(INVOKE).call(3)
        found = self._offered[at]
        wanted = name if found == name else found.partition(", ")[0]  # it's Live's default theme, with its name in another language
        return _wait(lambda: self.current == wanted, 1)

    def has(self, name: str) -> bool:
        """Behind the name of the one that Live wore when the list was open, it says ", checked" in Live's language."""
        return self._where(name) is not None or any(each.startswith(f"{name}, ") for each in self._offered)

    def _where(self, name: str) -> Optional[int]:
        """The place of a theme in the list. The first one is Live's default theme, whatever it's called in the language
        that Live speaks now. The files come after it, and one of them can have the same name."""
        places = [at for at, each in enumerate(self._offered) if each == name]
        return places[-1] if places else 0 if name in DEFAULT and self._offered else None


def wear(window: int, name: str, spare: str = "", leave: Container[str] = ()) -> str:
    """Makes Live wear one of the themes in its list, unless it wears one that's to be left alone. Returns the name
    of the one it wore before, or nothing if that isn't in the list any more.

    Live only reads a theme's file when it changes to it. So when it already wears this one, it changes to
    the spare first, a second copy of the same theme.
    """
    with Chooser(window) as chooser:
        before = chooser.current
        if before in leave:
            return before
        if before == name and spare:
            chooser.choose(spare)
        if chooser.current != name:
            chooser.choose(name)
        return before if before == name or chooser.has(before) else ""
