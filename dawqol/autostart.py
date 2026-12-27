"""Start with the computer. Only offered by the packaged app, which has a stable path."""

from __future__ import annotations

import plistlib
import sys
from pathlib import Path

from . import APP_NAME
from .config import REGISTRY

BACKGROUND_FLAG = "--background"
_RUN_KEY = rf"{REGISTRY}\Run"
_NOTE_KEY = rf"{REGISTRY}\Explorer\StartupApproved\Run"  # where Task Manager and Windows' Settings note what somebody switched off there
_AGENT = Path.home() / "Library" / "LaunchAgents" / "com.dawqol.loader.plist"


def available() -> bool:
    return bool(getattr(sys, "frozen", False)) and sys.platform in ("win32", "darwin")


def is_enabled() -> bool:
    if sys.platform == "darwin":
        return _AGENT.exists()
    note = _listed(_NOTE_KEY)
    off = isinstance(note, bytes) and note[:1] and note[0] & 1  # an odd first byte: the entry is still there, but Windows leaves it out
    return _listed(_RUN_KEY) is not None and not off


def _listed(where: str):
    """What Windows has about dawqol in one of its lists."""
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, where) as key:
            return winreg.QueryValueEx(key, APP_NAME)[0]
    except FileNotFoundError:
        return None


def set_enabled(enabled: bool) -> None:
    if sys.platform == "darwin":
        if enabled:
            _AGENT.parent.mkdir(parents=True, exist_ok=True)
            agent = {
                "Label": _AGENT.stem,
                "ProgramArguments": [sys.executable, BACKGROUND_FLAG],
                "RunAtLoad": True,
            }
            _AGENT.write_bytes(plistlib.dumps(agent))
        else:
            _AGENT.unlink(missing_ok=True)
        return

    import winreg

    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as key:
        if enabled:
            command = f'"{sys.executable}" {BACKGROUND_FLAG}'
            winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, command)
        else:
            try:
                winreg.DeleteValue(key, APP_NAME)
            except FileNotFoundError:
                pass
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _NOTE_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, APP_NAME)
    except FileNotFoundError:
        pass


def refresh() -> None:
    """Point an existing entry at the current location in case the app was moved."""
    if available() and is_enabled():
        set_enabled(True)
