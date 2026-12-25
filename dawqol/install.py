"""Gives the loader its own place on Windows: a folder, the Start menu and "Installed apps".

The download can be opened from anywhere. It copies itself into the folder and starts from there.
An update is the same again, only that the running loader opens the download (see update.py).
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from . import APP_NAME, __version__, autostart
from .config import REGISTRY, TEST_INSTALL, data_dir

log = logging.getLogger(__name__)

UNINSTALL_FLAG = "--uninstall"
FOLDER = Path(
    TEST_INSTALL
    or Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "Programs" / APP_NAME
)
EXE = FOLDER / f"{APP_NAME}.exe"
UPDATE = FOLDER / f"{APP_NAME}-update.exe"  # a newer version, before it took over
_NEW, _OLD, _VERSION = FOLDER / f"{APP_NAME}.new", FOLDER / f"{APP_NAME}.old", FOLDER / "version.txt"
_APPS_KEY = rf"{REGISTRY}\Uninstall\{APP_NAME}"


def is_older(version: str, than: str) -> bool:
    try:
        return [int(part) for part in version.split(".")] < [int(part) for part in than.split(".")]
    except ValueError:
        return False


def available() -> bool:
    return bool(getattr(sys, "frozen", False)) and sys.platform == "win32"


def settled() -> bool:
    """Whether this program runs from its own folder."""
    try:
        return available() and os.path.samefile(sys.executable, EXE)
    except OSError:
        return False


def move_in() -> bool:
    """Copy this program into its folder. If that fails it can still run from where it is."""
    try:
        first = not EXE.exists()
        if not first and is_older(__version__, _VERSION.read_text() if _VERSION.exists() else ""):
            return True  # someone opened an old download
        FOLDER.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(sys.executable, _NEW)
        if not first:
            EXE.replace(_OLD)  # allowed even while it's still closing, unlike overwriting it
        try:
            _NEW.replace(EXE)
        except OSError:
            if not first:
                _OLD.replace(EXE)
            raise
        _VERSION.write_text(__version__)
    except OSError:
        log.exception("Could not install, running from %s", sys.executable)
        return False
    try:
        _register()
        if first:
            _shortcut().parent.mkdir(parents=True, exist_ok=True)
            _make_shortcut()
    except OSError:
        log.exception("Could not add the loader to Windows")
    log.info("Installed %s in %s", __version__, FOLDER)
    return True


def launch(program: Path = EXE, background: bool = True) -> None:
    subprocess.Popen(
        [str(program)] + [autostart.BACKGROUND_FLAG] * background,
        cwd=str(FOLDER),
        env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"},  # it's not a part of this process
    )


def clean_up() -> None:
    """Remove what an update leaves behind. What's still in use goes next time."""
    for leftover in (_NEW, _OLD, UPDATE):
        try:
            leftover.unlink(missing_ok=True)
        except OSError:
            pass


# Windows' own lists


def _shortcut() -> Path:
    if TEST_INSTALL:
        return FOLDER.with_name(f"{APP_NAME}.lnk")
    from PySide6.QtCore import QStandardPaths

    menu = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.ApplicationsLocation)
    return Path(menu) / f"{APP_NAME}.lnk"


def _make_shortcut() -> None:
    from PySide6.QtCore import QFile

    _shortcut().unlink(missing_ok=True)
    if not QFile.link(str(EXE), str(_shortcut())):
        raise OSError("no Start menu shortcut")


def _register() -> None:
    import winreg

    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _APPS_KEY) as key:
        for name, value in {
            "DisplayName": APP_NAME,
            "DisplayVersion": __version__,
            "DisplayIcon": str(EXE),
            "Publisher": APP_NAME,
            "URLInfoAbout": "https://dawqol.com",
            "InstallLocation": str(FOLDER),
            "UninstallString": f'"{EXE}" {UNINSTALL_FLAG}',
            "QuietUninstallString": f'"{EXE}" {UNINSTALL_FLAG}',
        }.items():
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
        for name, value in {"NoModify": 1, "NoRepair": 1, "EstimatedSize": EXE.stat().st_size // 1024}.items():
            winreg.SetValueEx(key, name, 0, winreg.REG_DWORD, value)


# Leaving


def uninstall() -> None:
    """Started by Windows, from "Installed apps". Leaves nothing behind, also not on dawqol.com."""
    import winreg

    _leave_telegram()
    _log_out()
    autostart.set_enabled(False)
    _shortcut().unlink(missing_ok=True)
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, _APPS_KEY)
    except FileNotFoundError:
        pass
    for name in ("login", "login.tmp", "telegram", "telegram.tmp", "telegram-before", "telegram-before.tmp",
                 "telegram-results.json", "telegram-results.tmp", "telegram-tries.json", "telegram-tries.tmp",
                 "telegram-ledger.json", "telegram-ledger.tmp", "telegram-ending.json", "telegram-ending.tmp",
                 "config.json", "config.tmp", "skins.json", "skins.tmp",
                 "fl_skins.json", "fl_skins.tmp", "log.txt", "log.txt.1"):
        _remove(data_dir() / name)
    clean_up()
    _remove(_VERSION)
    if settled():  # a running program can't be deleted, but it can be moved out of the way
        leftover = Path(tempfile.gettempdir()) / f"{APP_NAME}-removed-{os.getpid()}.exe"
        try:
            EXE.replace(leftover)
        except OSError:  # on another drive
            leftover = EXE
        subprocess.Popen(
            'cmd.exe /d /c "ping -n 6 127.0.0.1 >nul & del /f /q "%DAWQOL_LEFTOVER%" & rmdir "%DAWQOL_FOLDER%" 2>nul"',
            cwd=tempfile.gettempdir(),
            env={**os.environ, "DAWQOL_LEFTOVER": str(leftover), "DAWQOL_FOLDER": str(FOLDER)},
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    for folder in (data_dir(), FOLDER):
        try:
            folder.rmdir()  # only when it's empty
        except OSError:
            pass


def _remove(path: Path) -> None:
    for _ in range(20):  # the loader that just quit may still hold it
        try:
            return path.unlink(missing_ok=True)
        except OSError:
            time.sleep(0.25)


LEAVE_SECONDS = 120  # how long uninstalling waits for Telegram: opening its login, taking back, logging out


def _leave_telegram() -> None:
    """Takes back what dawqol put on Telegram's schedule and logs out of Telegram, while the dawqol login still works.
    Telegram is logged out a few seconds before the wait ends, however far taking back got (Telegram.leave). Also
    without a dawqol login, with what this computer noted: one that ended before, or a Log out that was cut short."""
    from .keep import load_login, load_secret
    from .telegram import Telegram

    if not load_secret("telegram"):
        return
    telegram = Telegram()
    telegram.start()
    try:
        telegram.leave(load_login() or "", wait=LEAVE_SECONDS, last=True)
    finally:
        telegram.stop()


def _log_out() -> None:
    from .config import Config
    from .keep import load_login
    from .link import Link

    token = load_login()
    if not token:
        return
    online = threading.Event()
    link = Link(token, Config(), autostart, lambda config: None, lambda state: online.set())
    link.start()
    online.wait(6)
    link.stop(log_out=True)
