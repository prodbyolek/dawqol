"""Gives the loader its own place on Windows: a folder, the Start menu and "Installed apps". On a Mac that's install_macos.py's.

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
from typing import Iterable

from . import APP_NAME, __version__, autostart
from .config import REGISTRY, TEST_INSTALL, data_dir, put_on_disk
from .system import MAC

log = logging.getLogger(__name__)

UNINSTALL_FLAG, QUIET_FLAG, AGAIN_FLAG = "--uninstall", "--quiet", "--again"
FOLDER = Path(
    TEST_INSTALL
    or Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "Programs" / APP_NAME
)
EXE = FOLDER / f"{APP_NAME}.exe"
UPDATE = FOLDER / f"{APP_NAME}-update.exe"  # a newer version, before it took over
_NEW, _OLD, _VERSION = FOLDER / f"{APP_NAME}.new", FOLDER / f"{APP_NAME}.old", FOLDER / "version.txt"
_APPS_KEY = rf"{REGISTRY}\Uninstall\{APP_NAME}"
if MAC:
    from . import install_macos as on_a_mac

    UPDATE = on_a_mac.UPDATE


def is_older(version: str, than: str) -> bool:
    try:
        return [int(part) for part in version.split(".")] < [int(part) for part in than.split(".")]
    except ValueError:
        return False


def available() -> bool:
    return bool(getattr(sys, "frozen", False)) and sys.platform in ("win32", "darwin")


def settled() -> bool:
    """Whether this program runs from its own folder."""
    if MAC:
        return available() and on_a_mac.settled()
    try:
        return available() and os.path.samefile(sys.executable, EXE)
    except OSError:
        return False


def move_in() -> bool:
    """Copy this program into its folder. If that fails it can still run from where it is."""
    if MAC:
        return on_a_mac.move_in()
    try:
        first = not EXE.exists()
        if not first and is_older(__version__, _VERSION.read_text() if _VERSION.exists() else ""):
            return True  # someone opened an old download
        FOLDER.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(sys.executable, _NEW)
        put_on_disk(_NEW)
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
        try:
            _NEW.unlink(missing_ok=True)  # on a full disk it would take the last room, and then a DAW can't save
        except OSError:
            pass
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


def launch(program: Path = EXE, background: bool = True, flags: Iterable[str] = ()) -> None:
    if MAC:
        return on_a_mac.launch(None if program == EXE else program, background, *flags)
    subprocess.Popen(
        [str(program)] + [autostart.BACKGROUND_FLAG] * background + [*flags],
        cwd=str(FOLDER),
        env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"},  # it's not a part of this process
    )


def clean_up(unpacked: bool = True) -> None:
    """Remove what an update leaves behind, and what a loader that was cut off did (unpacked). What's still in use goes next time."""
    if MAC:
        return on_a_mac.clean_up()
    for leftover in (_NEW, _OLD, UPDATE):
        try:
            leftover.unlink(missing_ok=True)
        except OSError:
            pass
    if unpacked:
        threading.Thread(target=clean_up_unpacked, name="clean-up", daemon=True).start()  # it can take a while, and this is called where the window is


_unpacked = []  # the files that hold_unpacked() keeps open


def hold_unpacked() -> None:
    """What the .exe unpacked into %TEMP% has to stay there while it runs: Python gets some of it only when it's needed, like the alphabets
    for Discord and for the login. Windows' Storage Sense and cleaning programs delete every file there that nobody holds open."""
    for path in Path(sys._MEIPASS).rglob("*") if getattr(sys, "_MEIPASS", None) and not MAC else ():  # a Mac's app is a folder of its own, not in there
        try:
            if path.is_file():
                _unpacked.append(open(path, "rb"))  # everybody can still read it, but nobody can delete it
        except OSError:
            pass


UNPACKED_AGE = 24 * 3600  # seconds: before that another dawqol could be unpacking itself, like the next version during an update


def clean_up_unpacked() -> None:
    """The .exe unpacks itself into a folder "_MEI…" of %TEMP% each time. A hard reset or a forced end leaves it there, with 60 MB.
    Other programs are packed the same way, so only folders with our list of plugins in them go. Not right after a loader closed: the
    little starter around it takes its folder away then, and shows a box when that's gone already."""
    if MAC or not getattr(sys, "_MEIPASS", None):
        return  # a Mac's app is a folder of its own, not in there. Or it runs from its source
    mine = Path(sys._MEIPASS)
    for folder in mine.parent.glob("_MEI*"):
        try:
            if folder.name == mine.name or not (folder / "dawqol" / "plugins.json").is_file() or time.time() - folder.stat().st_mtime < UNPACKED_AGE:
                continue
            for library in folder.glob("python*.dll"):
                open(library, "r+b").close()  # Windows refuses that while the program runs, but it would rename its folder
            folder.rename(folder.with_name(APP_NAME + folder.name))  # so that one that's only half gone is still known as ours
        except OSError:
            pass
    for folder in mine.parent.glob(f"{APP_NAME}_MEI*"):
        shutil.rmtree(folder, ignore_errors=True)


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
            "QuietUninstallString": f'"{EXE}" {UNINSTALL_FLAG} {QUIET_FLAG}',
        }.items():
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
        for name, value in {"NoModify": 1, "NoRepair": 1, "EstimatedSize": EXE.stat().st_size // 1024}.items():
            winreg.SetValueEx(key, name, 0, winreg.REG_DWORD, value)


# Leaving


def uninstall(quiet: bool = False) -> None:
    """Started by Windows, from "Installed apps", or on a Mac from the loader's own menu. Leaves nothing behind, also not on dawqol.com.
    quiet: nobody is asked anything."""
    if not MAC:
        _take_out_plugin(quiet)
    _leave_telegram()
    _log_out()
    autostart.set_enabled(False)
    if not MAC:
        import winreg

        _shortcut().unlink(missing_ok=True)
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, _APPS_KEY)
        except FileNotFoundError:
            pass
    for name in ("login", "login.tmp", "telegram", "telegram.tmp", "telegram-before", "telegram-before.tmp",
                 "telegram-results.json", "telegram-results.tmp", "telegram-tries.json", "telegram-tries.tmp",
                 "telegram-ledger.json", "telegram-ledger.tmp", "telegram-ending.json", "telegram-ending.tmp",
                 "config.json", "config.tmp", "folders.json", "folders.tmp", "folders.bad", "sending.json", "sending.tmp", "sending", "songs.json", "songs.tmp", "cleaner.json", "cleaner.tmp", "cleaner.bad", "cleaned", "skins.json", "skins.tmp",
                 "fl_skins.json", "fl_skins.tmp", "fl_settings.xml", "fl_written.json", "helpers", "log.txt", "log.txt.1", "crash.txt", "crash-before.txt", "report.txt", "start.json", "update", "loader", "turn", "running",
                 "monitor.json", "monitor.tmp", "monitor-log.txt", "monitor-log.txt.1", "monitor-crash.txt", "monitor-plugin.json", "monitor-plugin.tmp",
                 "monitor-recents.json", "monitor-recents.tmp", "plugin", "stats.json", "stats.tmp"):
        _remove(data_dir() / name)
    clean_up(unpacked=False)  # that was done before the running loader closed (run_uninstall)
    if MAC:
        on_a_mac.leave()
        try:
            data_dir().rmdir()  # only when it's empty
        except OSError:
            pass
        return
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
            return shutil.rmtree(path) if path.is_dir() else path.unlink(missing_ok=True)
        except OSError:
            time.sleep(0.25)


def _take_out_plugin(quiet: bool) -> None:
    """The plugin in FL Studio and Live. Songs may still have it, so a No leaves it there, and so does whatever goes wrong: the rest goes on."""
    try:
        from .backends import monitor_plugin_windows as plugin
        from .folders import come_forward

        if not plugin.contents(plugin.folder() / plugin.BUNDLE):
            return
        if quiet:
            plugin.take_out(None)
        elif _ask("Take the dawqol plugin out of FL Studio and Live too? Your songs still open without it, and both say each time that it’s missing. It goes for everybody who uses this computer.", 0x10024) == 6:  # Yes and No, in front
            while plugin.take_out(come_forward) == "used" and _ask("FL Studio or Live still has the dawqol plugin open. Close it, then click Retry. With Cancel the plugin stays, and goes on passing the sound.", 0x10035) == 4:  # Retry and Cancel
                pass
    except Exception:
        log.exception("Could not take the plugin out")


def _ask(text: str, kind: int) -> int:
    """A box of Windows' own. Says which button it was."""
    import ctypes

    return ctypes.windll.user32.MessageBoxW(None, text, APP_NAME, kind)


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
