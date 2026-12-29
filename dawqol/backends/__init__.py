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
    window_class: str = ""  # as Windows calls it, on a Mac too
    focused: bool = False
    area: int = 0
    embedded: bool = False  # lives inside another window (FL Studio plugins)
    handle: int = 0  # Windows' name for it


def get_shortcut_keys():
    """What presses shortcuts, or None where that isn't possible."""
    if sys.platform == "win32":
        from .keys_windows import ShortcutKeys
    elif sys.platform == "darwin":
        from .keys_macos import ShortcutKeys
    else:
        return None
    return ShortcutKeys()


def get_live():
    """What finds and operates Ableton Live, or None where that isn't possible."""
    if sys.platform == "win32":
        from . import live_windows as live
    elif sys.platform == "darwin":
        from . import live_macos as live
    else:
        return None
    return live


def get_fl():
    """What finds and operates FL Studio's themes, or None where that isn't possible."""
    if sys.platform == "win32":
        from . import fl_windows as fl
    elif sys.platform == "darwin":
        from . import fl_macos as fl
    else:
        return None
    return fl


def get_window_lister() -> Callable[[], List[Window]]:
    """Return a function listing the DAWs' visible, titled windows, front to back. It reads no other program's titles."""
    if sys.platform == "win32":
        from .windows import list_windows
    elif sys.platform == "darwin":
        from .macos import list_windows
    else:
        raise RuntimeError("Only Windows and macOS are supported")
    return list_windows
