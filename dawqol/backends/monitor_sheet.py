"""The picture that one of Audio Monitor's windows shows, in memory that Windows shares.

It stands apart from monitor_windows.py because the loader needs that one, and must never load the measuring library."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from typing import Optional, Tuple

from ..dqm import Sheet

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)


class _Header(ctypes.Structure):  # BITMAPINFOHEADER
    _fields_ = [("size", wintypes.DWORD), ("width", wintypes.LONG), ("height", wintypes.LONG), ("planes", wintypes.WORD), ("bits", wintypes.WORD),
                ("compression", wintypes.DWORD), ("bytes", wintypes.DWORD), ("x", wintypes.LONG), ("y", wintypes.LONG), ("used", wintypes.DWORD),
                ("important", wintypes.DWORD)]


_ANY = ctypes.c_void_p
gdi32.CreateDIBSection.argtypes, gdi32.CreateDIBSection.restype = [_ANY, ctypes.POINTER(_Header), wintypes.UINT, ctypes.POINTER(_ANY), _ANY, wintypes.DWORD], _ANY
gdi32.CreateCompatibleDC.argtypes, gdi32.CreateCompatibleDC.restype = [_ANY], _ANY
gdi32.SelectObject.argtypes, gdi32.SelectObject.restype = [_ANY, _ANY], _ANY
gdi32.DeleteDC.argtypes = gdi32.DeleteObject.argtypes = [_ANY]
user32.UpdateLayeredWindow.argtypes = [wintypes.HWND, _ANY, ctypes.POINTER(wintypes.POINT), ctypes.POINTER(wintypes.SIZE), _ANY, ctypes.POINTER(wintypes.POINT), wintypes.DWORD, _ANY, wintypes.DWORD]


class SharedSheet(Sheet):
    """Qt and the library draw into it, and it gets to the screen without another copy."""

    def __init__(self, width: int, height: int) -> None:
        head, at = _Header(size=ctypes.sizeof(_Header), width=width, height=-height, planes=1, bits=32), _ANY()
        self._section = gdi32.CreateDIBSection(None, head, 0, at, None, 0)
        if not self._section:
            raise MemoryError(f"Windows has no picture of {width} x {height}")
        self._ink = gdi32.CreateCompatibleDC(None)
        self._before = gdi32.SelectObject(self._ink, self._section)
        super().__init__(width, height, at.value)

    def show(self, window: int, opacity: int = 255, at: Optional[Tuple[int, int]] = None) -> bool:
        """The picture, the window's size, its place and how much it's faded, in one step. False: Windows didn't take it."""
        blend, corner = (ctypes.c_ubyte * 4)(0, 0, opacity, 1), wintypes.POINT(*at) if at else None
        return bool(user32.UpdateLayeredWindow(window, None, corner, wintypes.SIZE(self.width, self.height), self._ink, wintypes.POINT(0, 0), 0, blend, 2))

    def drop(self) -> None:
        if self._section:
            self.image = self.memory = None
            gdi32.SelectObject(self._ink, self._before)
            gdi32.DeleteDC(self._ink)
            gdi32.DeleteObject(self._section)
            self._section = None
