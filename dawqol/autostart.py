"""Start with the computer. Only offered by the packaged app, which has a stable path.

On a Mac that's one of the apps "Open at Login" in System Settings. The person can take it out there too, and then it stays out.
"""

from __future__ import annotations

import json
import logging
import plistlib
import sys
from pathlib import Path
from typing import Callable, Tuple

from . import APP_NAME, __version__
from .config import REGISTRY, data_dir
from .system import MAC

log = logging.getLogger(__name__)

BACKGROUND_FLAG = "--background"
_RUN_KEY = rf"{REGISTRY}\Run"
_NOTE_KEY = rf"{REGISTRY}\Explorer\StartupApproved\Run"  # where Task Manager and Windows' Settings note what somebody switched off there
_AGENT = Path.home() / "Library" / "LaunchAgents" / "com.dawqol.loader.plist"  # only for a Mac that doesn't take the other way
_ON, _ASKS = 1, 2  # SMAppServiceStatusEnabled, and ...RequiresApproval: switched off in System Settings


def available() -> bool:
    if MAC:  # macOS remembers where the app is, so not before it's in its place
        from .install_macos import settled

        return bool(getattr(sys, "frozen", False)) and settled()
    return bool(getattr(sys, "frozen", False)) and sys.platform == "win32"


def is_enabled() -> bool:
    if MAC:
        return _login_item(lambda item: item.status()) == _ON or _AGENT.exists()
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
    if MAC:
        return _set_on_a_mac(enabled)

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
    if MAC:
        return _refresh_on_a_mac() if available() else None
    if available() and is_enabled():
        set_enabled(True)


# On a Mac


def _login_item(does: Callable):
    """What does(item) says. It's called from several threads, and each needs a place of its own for what macOS hands out."""
    import objc
    from ServiceManagement import SMAppService

    with objc.autorelease_pool():
        return does(SMAppService.mainAppService())


def _put_in(item) -> Tuple[int, str]:
    _, problem = item.registerAndReturnError_(None)
    return item.status(), str(problem)  # it may say no although it worked, so what counts is how it stands now


def _set_on_a_mac(enabled: bool, ask: bool = True) -> None:
    """ask: shows the place in System Settings when it was switched off there, because only there it goes on again."""
    note = data_dir() / "start.json"
    if not enabled:
        _AGENT.unlink(missing_ok=True)
        note.unlink(missing_ok=True)
        _login_item(lambda item: item.unregisterAndReturnError_(None) and None)  # says no when it wasn't there
        return
    stands, problem = _login_item(_put_in)
    if stands == _ASKS:
        if ask:
            _login_item(lambda item: type(item).openSystemSettingsLoginItems())
    elif stands != _ON:
        log.warning("macOS didn't take the login item (%s), using a launch agent", problem)
        agent = plistlib.dumps({
            "Label": _AGENT.stem, "ProgramArguments": [sys.executable, BACKGROUND_FLAG], "RunAtLoad": True, "LimitLoadToSessionType": "Aqua",
            "AbandonProcessGroup": True,  # else a loader that opens its next version takes it along when it quits
            "ProcessType": "Interactive",  # else macOS slows it down, and with it every shortcut
        })
        if not _AGENT.exists() or _AGENT.read_bytes() != agent:  # macOS shows a notice each time that one is written
            _AGENT.parent.mkdir(parents=True, exist_ok=True)
            _AGENT.write_bytes(agent)
    if stands in (_ON, _ASKS):
        _AGENT.unlink(missing_ok=True)
    note.write_text(json.dumps(_here()), encoding="utf-8")


def _here() -> dict:
    return {"version": __version__, "program": sys.executable}


def _refresh_on_a_mac() -> None:
    """An update can cost the login item. That looks just as if the person had taken it out, except that it's another version
    than the one that was put in."""
    note = data_dir() / "start.json"
    try:
        put_in = json.loads(note.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return  # it was never switched on
    if put_in == _here():
        if not is_enabled():
            note.unlink(missing_ok=True)  # taken out in System Settings, and that's how it stays
    elif is_enabled() and not _AGENT.exists():
        note.write_text(json.dumps(_here()), encoding="utf-8")
    else:
        _set_on_a_mac(True, ask=False)
