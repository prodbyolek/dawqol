"""Finds FL Studio and picks a theme in it: opens its settings (F10), goes to Theme, finds the theme's picture and clicks it.

FL draws its controls itself, so there's nothing for screen readers to use. Instead, fl_skins.py gives the theme's picture in
FL's list a colour that nothing else has for a moment, and this finds that colour in a picture of the settings window
(PrintWindow). Everything happens through window messages, so it never touches the mouse or the keyboard and works while
FL is behind other windows. It takes one or two seconds.

FL keeps its settings in the registry, one key for each version, and its user data in Documents\\Image-Line\\FL Studio,
unless "Shared data" in the registry points elsewhere.
"""

from __future__ import annotations

import ctypes
import time
import winreg
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional, Sequence, Tuple

from .windows import FL_MAIN_CLASS, user32

CAN_PICK = True
ASKS = False
HTML_WALLPAPER = True  # FL shows a web page behind its windows (BackMode 1), so a theme's wallpaper can move there (work-in-progress/s1.1/fl-test/results.md)
ROOT = r"Software\Image-Line"
WRITE = winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE  # Windows says when a key was last written only with the second
FIRST = 21  # themes are there since FL Studio 21
SETTINGS_CLASS = "TMIDIForm"  # FL's settings window, all of its pages
GRID_CLASS = "TQuickStringGrid"  # a list, like the one of themes: scrolling it changes nothing
TABS_CLASS = "TQuickSheetSelector"
WIDTH = 668  # of the settings window at 100 %
THEME_TAB = (257, 48)  # where the Theme tab is in English, at 100 %
WM_CLOSE, WM_KEYDOWN, WM_KEYUP, WM_MOUSEMOVE, WM_LBUTTONDOWN, WM_LBUTTONUP, WM_MOUSEWHEEL = 0x10, 0x100, 0x101, 0x200, 0x201, 0x202, 0x20A
VK_F10, GW_HWNDNEXT, GW_CHILD, CLOAKED = 0x79, 2, 5, 14

user32.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR]
user32.FindWindowExW.restype = wintypes.HWND
user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetWindow.restype = wintypes.HWND
user32.IsWindowEnabled.argtypes = user32.IsHungAppWindow.argtypes = user32.IsIconic.argtypes = [wintypes.HWND]
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
user32.GetDC.argtypes = [wintypes.HWND]
user32.GetDC.restype = wintypes.HDC
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
gdi32 = ctypes.WinDLL("gdi32")
gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
gdi32.CreateCompatibleDC.restype = wintypes.HDC
gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
gdi32.SelectObject.restype = wintypes.HGDIOBJ
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteDC.argtypes = [wintypes.HDC]
gdi32.GetDIBits.argtypes = [wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT, ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT]
dwmapi = ctypes.WinDLL("dwmapi")
dwmapi.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
try:  # Windows 10 1607 and newer: work in the window's own pixels, whether FL is sharp or scaled by Windows
    user32.GetWindowDpiAwarenessContext.argtypes = [wintypes.HWND]
    user32.GetWindowDpiAwarenessContext.restype = ctypes.c_void_p
    user32.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
    user32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
except AttributeError:
    pass


class Busy(Exception):
    """Not now, but worth another try later."""


class Unable(Exception):
    """This FL can't be operated like that. Someone has to pick the theme by hand."""


# ---------- Where FL is ----------

def _versions() -> List[Tuple[int, str]]:
    """FL's versions with themes that ran on this computer, and their keys in the registry."""
    found = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, ROOT) as root:
            for at in range(winreg.QueryInfoKey(root)[0]):
                name = winreg.EnumKey(root, at)
                if name.startswith("FL Studio ") and name[10:].isdigit() and int(name[10:]) >= FIRST:
                    try:
                        winreg.OpenKey(root, name + r"\General").Close()
                        found.append((int(name[10:]), rf"{ROOT}\{name}\General"))
                    except OSError:
                        pass
    except OSError:
        pass
    return sorted(found)


def installed() -> List[str]:
    """Names of FL's versions with themes: "FL Studio 21", "FL Studio 2024" and so on."""
    return [f"FL Studio {number if number < 24 else 2000 + number}" for number, _ in _versions()]


def _documents() -> Path:
    path = ctypes.c_wchar_p()
    documents = (ctypes.c_ubyte * 16)(*bytes.fromhex("d0 9a d3 fd 8f 23 af 46 ad b4 6c 85 48 03 69 c7".replace(" ", "")))
    shell32, ole32 = ctypes.WinDLL("shell32"), ctypes.WinDLL("ole32")
    if shell32.SHGetKnownFolderPath(documents, 0, None, ctypes.byref(path)) == 0:
        try:
            return Path(path.value)
        finally:
            ole32.CoTaskMemFree(path)
    return Path.home() / "Documents"


def data_folder() -> Optional[Path]:
    """Where FL keeps what belongs to this person, when it has that here."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, ROOT + r"\Shared\Paths") as key:
            shared = Path(winreg.QueryValueEx(key, "Shared data")[0])
    except OSError:
        shared = _documents() / "Image-Line"
    data = shared / "FL Studio"
    return data if (data / "Settings").is_dir() else None


def themes_folder() -> Optional[Path]:
    data = data_folder()
    return data and data / "Settings" / "Themes"


def remember(names: Sequence[str]) -> Dict[str, Dict[str, Optional[str]]]:
    """These settings of every version, None where they aren't there."""
    found: Dict[str, Dict[str, Optional[str]]] = {}
    for _, path in _versions():
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
            found[path] = {}
            for name in names:
                try:
                    value = winreg.QueryValueEx(key, name)[0]
                    found[path][name] = value if isinstance(value, str) else str(value)
                except OSError:
                    found[path][name] = None
    return found


@contextmanager
def _noted(key, path: str) -> Iterator[None]:
    """Windows says that a key was written when dawqol writes into it. So Your DAWs hears when it was written before, and FL doesn't
    look opened then (installs.wrote())."""
    from ..installs import wrote
    before = winreg.QueryInfoKey(key)[2]
    try:
        yield
    finally:
        wrote(path, before, winreg.QueryInfoKey(key)[2])


def dress(settings: Dict[str, str]) -> None:
    """The same settings for every version: FL writes them all as text."""
    for _, path in _versions():
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path, 0, WRITE) as key, _noted(key, path):
            for name, value in settings.items():
                winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)


def restore(remembered: Dict[str, Dict[str, Optional[str]]]) -> None:
    """Puts back what remember() found."""
    for path, settings in remembered.items():
        try:
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, path, 0, WRITE)
        except OSError:
            continue  # that version is gone
        with key, _noted(key, path):
            for name, value in settings.items():
                if value is not None:
                    winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
                else:
                    try:
                        winreg.DeleteValue(key, name)
                    except OSError:
                        pass


# ---------- FL's windows ----------

def _windows(window_class: str) -> List[int]:
    found, window = [], None
    while len(found) < 100:
        window = user32.FindWindowExW(None, window, window_class, None)
        if not window:
            break
        found.append(window)
    return found


def _process(window: int) -> int:
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(window, ctypes.byref(pid))
    return pid.value


def running() -> List[int]:
    """The main window of every open FL."""
    return [window for window in _windows(FL_MAIN_CLASS) if user32.IsWindowVisible(window)]


def busy(window: int) -> str:
    """Why FL can't change its theme right now, if that's so."""
    elsewhere = wintypes.DWORD()  # it's on another virtual desktop
    dwmapi.DwmGetWindowAttribute(window, CLOAKED, ctypes.byref(elsewhere), ctypes.sizeof(elsewhere))
    if elsewhere or user32.IsIconic(window):
        return "hidden"  # a minimised FL can't show its settings
    return "busy" if user32.IsHungAppWindow(window) or not user32.IsWindowEnabled(window) else ""


def _text(window: int) -> str:
    text = ctypes.create_unicode_buffer(300)
    user32.GetWindowTextW(window, text, 300)
    return text.value


def _class(window: int) -> str:
    text = ctypes.create_unicode_buffer(100)
    user32.GetClassNameW(window, text, 100)
    return text.value


def _rect(window: int) -> Tuple[int, int, int, int]:
    rect = wintypes.RECT()
    user32.GetWindowRect(window, ctypes.byref(rect))
    return rect.left, rect.top, rect.right, rect.bottom


def _children(window: int, window_class: str) -> List[int]:
    found, child = [], None
    while len(found) < 500:
        child = user32.FindWindowExW(window, child, None, None)
        if not child:
            break
        if user32.IsWindowVisible(child):
            if _class(child) == window_class:
                found.append(child)
            found += _children(child, window_class)
    return found


def _wait(check: Callable, seconds: float):
    end = time.monotonic() + seconds
    while True:
        result = check()
        if result or time.monotonic() > end:
            return result
        time.sleep(0.05)


@contextmanager
def _pixels_of(window: int) -> Iterator[None]:
    """Sizes and places in the pixels FL itself works with."""
    try:
        before = user32.SetThreadDpiAwarenessContext(user32.GetWindowDpiAwarenessContext(window))
    except AttributeError:
        before = None
    try:
        yield
    finally:
        if before:
            user32.SetThreadDpiAwarenessContext(before)


class _BitmapInfo(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("width", wintypes.LONG), ("height", wintypes.LONG), ("planes", wintypes.WORD),
                ("bits", wintypes.WORD), ("compression", wintypes.DWORD), ("image_size", wintypes.DWORD),
                ("x_resolution", wintypes.LONG), ("y_resolution", wintypes.LONG), ("used", wintypes.DWORD), ("important", wintypes.DWORD)]


def _capture(window: int) -> Tuple[bytes, int, int, int]:
    """The whole window as rows of blue, green, red: (pixels, width, height, bytes per row)."""
    left, top, right, bottom = _rect(window)
    width, height = right - left, bottom - top
    if width <= 0 or height <= 0:
        raise Busy
    screen = user32.GetDC(None)
    memory = gdi32.CreateCompatibleDC(screen)
    bitmap = gdi32.CreateCompatibleBitmap(screen, width, height)
    old = gdi32.SelectObject(memory, bitmap)
    try:
        if not user32.PrintWindow(window, memory, 2):  # 2: also what's drawn by the graphics card
            raise Busy
        stride = (width * 3 + 3) // 4 * 4
        pixels = ctypes.create_string_buffer(stride * height)
        info = _BitmapInfo(ctypes.sizeof(_BitmapInfo), width, -height, 1, 24, 0, 0, 0, 0, 0, 0)
        gdi32.SelectObject(memory, old)
        gdi32.GetDIBits(memory, bitmap, 0, height, pixels, ctypes.byref(info), 0)
        return pixels.raw, width, height, stride
    finally:
        gdi32.SelectObject(memory, old)
        gdi32.DeleteObject(bitmap)
        gdi32.DeleteDC(memory)
        user32.ReleaseDC(None, screen)


def _find_mark(picture: Tuple[bytes, int, int, int], mark: Tuple[int, int, int]) -> Optional[Tuple[int, int]]:
    """The middle of the part of the picture in this colour that can be seen, in the window's pixels."""
    pixels, width, height, stride = picture
    one = bytes((mark[2], mark[1], mark[0]))
    start = 0
    while True:
        found = pixels.find(one * 12, start)
        if found < 0:
            return None
        row, column = divmod(found, stride)
        if column % 3 == 0:
            break
        start = found + 1
    column //= 3
    right = column
    while right < width and pixels[row * stride + right * 3: row * stride + right * 3 + 3] == one:
        right += 1
    middle, bottom = (column + right) // 2, row
    while bottom < height and pixels[bottom * stride + middle * 3: bottom * stride + middle * 3 + 3] == one:
        bottom += 1
    if right - column < 24 or bottom - row < 12:
        return None
    return middle, (row + bottom) // 2


def _deepest(window: int, x: int, y: int) -> Tuple[int, int, int]:
    """The window that gets a click at this place of the top window, and the place in it."""
    left, top, _, _ = _rect(window)
    screen_x, screen_y, found = left + x, top + y, window
    child = user32.GetWindow(window, GW_CHILD)
    while child:
        a, b, c, d = _rect(child)
        if user32.IsWindowVisible(child) and a <= screen_x < c and b <= screen_y < d:
            found, child = child, user32.GetWindow(child, GW_CHILD)
        else:
            child = user32.GetWindow(child, GW_HWNDNEXT)
    origin = wintypes.POINT(0, 0)
    user32.ClientToScreen(found, ctypes.byref(origin))
    return found, screen_x - origin.x, screen_y - origin.y


def _click(window: int, x: int, y: int) -> None:
    target, a, b = _deepest(window, x, y)
    where = (b & 0xFFFF) << 16 | (a & 0xFFFF)
    user32.PostMessageW(target, WM_MOUSEMOVE, 0, where)
    time.sleep(0.03)
    user32.PostMessageW(target, WM_LBUTTONDOWN, 1, where)
    time.sleep(0.06)
    user32.PostMessageW(target, WM_LBUTTONUP, 0, where)


def _scroll(grid: int, notches: int) -> None:
    """The wheel over a list. Its message wants the place on the screen."""
    left, top, right, bottom = _rect(grid)
    where = (((top + bottom) // 2) & 0xFFFF) << 16 | (((left + right) // 2) & 0xFFFF)
    for _ in range(abs(notches)):
        user32.PostMessageW(grid, WM_MOUSEWHEEL, ((120 if notches > 0 else -120) & 0xFFFF) << 16, where)
        time.sleep(0.01)


def _settings(window: int) -> Optional[int]:
    """FL's settings window, when it's open."""
    pid = _process(window)
    return next((each for each in _windows(SETTINGS_CLASS) if _process(each) == pid and user32.IsWindowVisible(each)), None)


def _seek(settings: int, mark: Tuple[int, int, int]) -> Optional[Tuple[int, int]]:
    """Looks through the list of themes, when this page has one, from the top down."""
    grids = _children(settings, GRID_CLASS)
    if not grids:
        return None
    grid = max(grids, key=lambda each: (lambda a, b, c, d: (c - a) * (d - b))(*_rect(each)))
    _scroll(grid, 100)  # it opens where the theme being worn is. Ours are near the top: themes in folders come first
    time.sleep(0.4)
    seen = None
    for _ in range(80):
        picture = _capture(settings)
        found = _find_mark(picture, mark)
        if found or picture[0] == seen:  # or the end of the list
            return found
        seen = picture[0]
        _scroll(grid, -1)
        time.sleep(0.15)
    return None


def _theme_page(settings: int, mark: Tuple[int, int, int]) -> Optional[Tuple[int, int]]:
    """Goes to the Theme page and finds the picture there. Tries where that tab is in English first, then every tab."""
    found = _seek(settings, mark)
    if found:
        return found
    left, top, right, _ = _rect(settings)
    scale = (right - left) / WIDTH
    _click(settings, round(THEME_TAB[0] * scale), round(THEME_TAB[1] * scale))
    time.sleep(0.5)
    found = _seek(settings, mark)
    if found:
        return found
    tabs = _children(settings, TABS_CLASS)
    if not tabs:
        return None
    a, b, c, d = _rect(tabs[0])
    seen = {_text(settings)}
    for x in range(a + round(8 * scale), c, max(4, round(12 * scale))):
        _click(settings, x - left, (b + d) // 2 - top)
        time.sleep(0.3)
        title = _text(settings)
        if title not in seen:  # another page
            seen.add(title)
            found = _seek(settings, mark)
            if found:
                return found
    return None


def pick(window: int, mark: Tuple[int, int, int], done: Callable[[], bool]) -> None:
    """Clicks the theme whose picture has this colour, and waits until done() says that FL wears it."""
    if busy(window):
        raise Busy
    with _pixels_of(window):
        settings, opened = _settings(window), False
        if not settings:
            scan = user32.MapVirtualKeyW(VK_F10, 0)
            user32.PostMessageW(window, WM_KEYDOWN, VK_F10, 1 | scan << 16)
            time.sleep(0.05)
            user32.PostMessageW(window, WM_KEYUP, VK_F10, 1 | scan << 16 | 0xC0000000)
            settings, opened = _wait(lambda: _settings(window), 3), True
            if not settings:
                raise TimeoutError("FL's settings didn't open")
            time.sleep(0.5)
        try:
            found = _theme_page(settings, mark)
            if not found:
                raise Unable("the theme isn't in FL's list")
            _click(settings, *found)
            if not _wait(done, 5):
                raise TimeoutError("FL didn't put on the theme")
        finally:
            if opened and user32.IsWindowVisible(settings):
                user32.PostMessageW(settings, WM_CLOSE, 0, 0)
