"""OS-specific window listing. Everything above this package is platform neutral."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Callable, List


@dataclass(frozen=True)
class Window:
    pid: int
    title: str
    exe: str  # full path when readable, otherwise the process name
    window_class: str = ""  # Windows only
    focused: bool = False
    area: int = 0
    embedded: bool = False  # lives inside another window (FL Studio plugins)


def get_shortcut_keys():
    """What presses shortcuts, or None where that isn't possible yet."""
    if sys.platform != "win32":
        return None
    from .keys_windows import ShortcutKeys

    return ShortcutKeys()


def get_live():
    """What finds and operates Ableton Live, or None where that isn't possible yet."""
    if sys.platform != "win32":
        return None
    from . import live_windows

    return live_windows


def get_fl():
    """What finds and operates FL Studio's themes, or None where that isn't possible yet."""
    if sys.platform != "win32":
        return None
    from . import fl_windows

    return fl_windows


def get_window_lister() -> Callable[[], List[Window]]:
    """Return a function listing the DAWs' visible, titled windows, front to back. It reads no other program's titles."""
    if sys.platform == "win32":
        from .windows import list_windows
    elif sys.platform == "darwin":
        from .macos import list_windows
    else:
        raise RuntimeError("Only Windows and macOS are supported")
    return list_windows
