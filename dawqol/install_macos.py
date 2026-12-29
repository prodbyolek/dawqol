"""Gives the loader its own place on a Mac, the Applications folder. install.py does that on Windows, and asks this here on a Mac.

The download can be opened from anywhere. It copies itself to Applications and starts from there. An update is the same again, only
that the running loader unpacks the download and opens it (see update.py). So a new version that can't even start never replaces one
that works.
"""

from __future__ import annotations

import ctypes
import logging
import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

from . import APP_NAME, __version__
from .config import TEST_INSTALL, data_dir
from .system import DOWNLOADED, note_of

log = logging.getLogger(__name__)

BUNDLE_ID = "com.dawqol.app"  # macOS remembers permissions, the login item and the icon's place under this name. Never change it
APP = f"{APP_NAME}.app"
FOLDERS = [Path(TEST_INSTALL)] if TEST_INSTALL else [Path("/Applications"), Path.home() / "Applications"]
UPDATE = data_dir() / "update" / f"{APP_NAME}.zip"  # a newer version, before it took over
_PLACE = UPDATE.with_name("place.txt")  # where that one belongs
_WAITS = 120  # seconds for copying and unpacking, which take one or two


def about(app: Path) -> dict:
    """What an app says about itself. Nothing when there's none, or when it isn't ours."""
    try:
        with open(app / "Contents" / "Info.plist", "rb") as file:
            said = plistlib.load(file)
    except (OSError, ValueError, plistlib.InvalidFileException):  # damaged ones end as ValueErrors of several kinds
        return {}
    return said if said.get("CFBundleIdentifier") == BUNDLE_ID else {}


def running() -> Optional[Path]:
    """The app that this program is in."""
    above = Path(sys.executable).parents
    return above[2] if len(above) > 2 and above[2].suffix == ".app" else None


def opened() -> Optional[Path]:
    """The app that somebody opened. macOS shows a downloaded one a read-only copy of itself, under a path that's another each time and
    gone when it quits. It runs from there until it was moved."""
    app = running()
    if app and "AppTranslocation" in app.parts:
        return _original(app) or app
    return app


def _original(app: Path) -> Optional[Path]:
    try:
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        security = ctypes.CDLL("/System/Library/Frameworks/Security.framework/Security")
        cf.CFURLCreateFromFileSystemRepresentation.restype = ctypes.c_void_p
        cf.CFURLCreateFromFileSystemRepresentation.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_bool]
        cf.CFURLGetFileSystemRepresentation.restype = ctypes.c_bool
        cf.CFURLGetFileSystemRepresentation.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_char_p, ctypes.c_long]
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        security.SecTranslocateCreateOriginalPathForURL.restype = ctypes.c_void_p
        security.SecTranslocateCreateOriginalPathForURL.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        raw = os.fsencode(app)
        url = cf.CFURLCreateFromFileSystemRepresentation(None, raw, len(raw), True)
        if not url:
            return None
        found = security.SecTranslocateCreateOriginalPathForURL(url, None)
        cf.CFRelease(url)
        if not found:
            return None
        room = ctypes.create_string_buffer(4096)
        good = cf.CFURLGetFileSystemRepresentation(found, True, room, len(room))
        cf.CFRelease(found)
        return Path(os.fsdecode(room.value)) if good and room.value else None
    except (OSError, AttributeError):  # Apple doesn't promise this one
        return None


def _is_a_place(app: Path) -> bool:
    """Whether an app there is where apps are: in Applications or a folder in it, also on another drive."""
    return app.parent in FOLDERS or (not TEST_INSTALL and "Applications" in app.parts[:-1])


def settled() -> bool:
    """Whether this program runs from where apps are."""
    app = running()
    return bool(app and "AppTranslocation" not in app.parts and _is_a_place(app) and about(app))


def place() -> Path:
    """Where the app belongs: where it is already, or was before the update, because people may have a folder for such things in
    Applications. Else in Applications, or in the person's own ones when only an administrator may change those."""
    app = opened()
    try:
        noted = Path(_PLACE.read_text(encoding="utf-8")) if app and app.parent == UPDATE.parent else None
    except (OSError, ValueError):
        noted = None
    for known in filter(None, (noted, app)):
        if _is_a_place(known) and _is_free(known):
            return known
    usual = [folder / APP for folder in FOLDERS]
    return next((each for each in usual if about(each) and _is_free(each)), None) or next((each for each in usual if _is_free(each)), usual[-1])


def _is_free(app: Path) -> bool:
    """Whether we may put the app there: nothing else is in the way, nor somebody else's copy on a Mac that several people use."""
    try:
        taken = app.lstat()
    except OSError:
        return os.access(app.parent, os.W_OK)
    return os.access(app.parent, os.W_OK) and taken.st_uid == os.getuid() and bool(about(app))


def move_in() -> bool:
    """Copies this app to its place. If that fails it can still run from where it is."""
    from .install import is_older

    app, there = running(), place()
    if not app:
        return False
    if is_older(__version__, str(about(there).get("CFBundleShortVersionString", ""))):
        return True  # someone opened an old download
    new, old = _beside(there)
    try:
        there.parent.mkdir(parents=True, exist_ok=True)
        _remove(new, old)
        _run("/usr/bin/ditto", "--noqtn", str(app), str(new))
        _unmark(new)
        if about(new).get("CFBundleShortVersionString") != __version__:
            raise OSError("the copy isn't complete")
        replaces = there.exists()
        if replaces:
            there.rename(old)
        try:
            new.rename(there)
        except OSError:
            if replaces:
                old.rename(there)
            raise
    except OSError:
        log.exception("Could not install, running from %s", opened())
        _remove(new)
        return False
    log.info("Installed %s in %s", __version__, there)
    return True


def launch(app: Optional[Path] = None, background: bool = True, *flags: str) -> None:
    """Opens the app at its place, or another one: an update as it came. As if somebody had opened it in Finder: what this one here
    started itself would share its permissions, and end with it."""
    from .autostart import BACKGROUND_FLAG

    if not app:
        app = place()
        if not about(app):  # this account can't change the app that runs, like somebody else's, or the app couldn't move in
            app = opened() or app
    elif app.suffix == ".zip":
        app = _unpacked(app)
    hidden = ["-g"] * background  # else whatever somebody is typing into loses the keyboard for a moment
    _run("/usr/bin/open", "-n", *hidden, str(app), "--args", *[BACKGROUND_FLAG] * background, *flags)


def _unpacked(packed: Path) -> Path:
    app = packed.with_name(APP)
    _remove(app)
    try:
        _run("/usr/bin/ditto", "-x", "-k", str(packed), str(packed.parent))
        _unmark(app)
        _PLACE.write_text(str(running()), encoding="utf-8")
        drive = next(each for each in place().parents if each.exists())
        if shutil.disk_usage(drive).free < sum(each.lstat().st_size + 4096 for each in app.rglob("*")):  # at most that much more, in whole blocks
            raise OSError("no room for the copy in Applications")  # it copies itself once this one has quit, and would stay here without
    except OSError:
        _remove(UPDATE.parent)  # on a full disk it would take the last room, and then a DAW can't save
        raise
    return app


def clean_up() -> None:
    """Removes what installing and an update leave behind."""
    _remove(*_beside(place()), UPDATE.parent)


def may_go() -> bool:
    """Whether uninstalling puts the app that runs in the Trash. Not somebody else's, nor one that only an administrator may take away."""
    app = running()
    return bool(app and settled() and _is_free(app))


def leave() -> None:
    """The last step of uninstalling. The app goes to the Trash, like the ones that people remove themselves."""
    app = running()
    for command in (["/usr/bin/tccutil", "reset", "All", BUNDLE_ID], ["/usr/bin/defaults", "delete", BUNDLE_ID]):  # works only while the app is there
        try:
            _run(*command)
        except OSError:
            pass  # macOS had nothing to forget
    library = Path.home() / "Library"
    if not TEST_INSTALL:
        _remove(library / "Caches" / BUNDLE_ID, library / "HTTPStorages" / BUNDLE_ID, library / "Saved Application State" / f"{BUNDLE_ID}.savedState")
    if may_go():
        from Foundation import NSURL, NSFileManager

        done, _, problem = NSFileManager.defaultManager().trashItemAtURL_resultingItemURL_error_(NSURL.fileURLWithPath_(str(app)), None, None)
        if not done:
            log.warning("The app didn't go to the Trash (%s)", problem)


# Small things


def _beside(app: Path) -> List[Path]:
    return [app.with_name(f".{app.name}.new"), app.with_name(f".{app.name}.old")]


def _run(*command: str) -> None:
    try:
        done = subprocess.run(command, timeout=_WAITS, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    except subprocess.TimeoutExpired:
        raise OSError(f"{command[0]} didn't finish") from None
    if done.returncode:
        raise OSError(f"{command[0]} ended with {done.returncode}: {done.stderr.decode('utf-8', 'replace').strip()[:300]}")


def _unmark(app: Path) -> None:
    """Without the mark of a download, macOS neither asks about the app again nor runs it from somewhere else."""
    try:
        _run("/usr/bin/xattr", "-d", "-r", DOWNLOADED, str(app))
    except OSError:
        pass  # it has none, or only some of its files do
    if note_of(str(app), DOWNLOADED):
        raise OSError("macOS doesn't let go of the download's mark")  # it would copy itself again at every start


def _remove(*paths: Path) -> None:
    for path in paths:
        try:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
        except OSError:
            pass  # not there, or it goes next time
