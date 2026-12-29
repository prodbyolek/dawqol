"""The Recycle Bin, or the Trash on a Mac: what still fits into it, moving a file there, and getting it back.

Windows has one for each drive and person, of a fixed size, and doesn't say when that's not enough. The oldest things in it
are then deleted for good to make room, and a file that's bigger than the whole bin is deleted at once, while Qt says that all
went well (measured on Windows 11 on 2026-12-22). So bin_of() has to be asked first, and what doesn't fit isn't even tried.

A Mac's Trash takes everything and never throws out one thing to make room for another, but not every drive has one. It's a folder that macOS
guards: a program can't list what's in there, only get at a file whose name in there it knows. That's why bin_it() says where a file went. And
things keep their names in there, so somebody else's can be in the same place later (is_another).
"""

from __future__ import annotations

import ctypes
import errno
import logging
import math
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, NamedTuple, Optional, Set, Tuple

from . import system
from .system import MAC, drive_of

log = logging.getLogger(__name__)

SETTINGS = r"Software\Microsoft\Windows\CurrentVersion\Explorer\BitBucket\Volume"
FIXED = 3  # what Windows calls a drive that stays in. USB sticks, cards and network drives have no Recycle Bin
MB, GB = 1024 ** 2, 1024 ** 3
# Asks Finder to move something into a folder. When there's something with its name already, Finder leaves both where they are. The thing itself is
# only a path: as an "alias" it would be looked up in here, and macOS may not let dawqol do that in the Trash
ASK_FINDER = """on run {theItem, theFolder}
    set theItem to POSIX file theItem
    set theFolder to (POSIX file theFolder) as alias
    with timeout of 100 seconds
        tell application "Finder" to move theItem to theFolder
    end timeout
end run"""
FINDER_WAIT = 120  # seconds. The first time macOS asks the person whether dawqol may do that
NOT_NOW = ("(-1743)", "(-1712)")  # the person doesn't let dawqol ask it (errAEEventNotPermitted), or nobody answered in time (errAETimeout)
FINDER_REST = 20  # seconds in which nobody asks it again after that. An undo of fifty files would wait two minutes for each of them otherwise


class StaysInBin(PermissionError):
    """Something couldn't be taken out of a Mac's Trash. It's still in there."""


class Bin(NamedTuple):
    drive: str  # "D:", or as drive_of() says it
    most: float  # bytes that it may hold. 0: there's none, or somebody switched it off
    free: float  # bytes that still fit in before the oldest things go


def bin_of(path: str) -> Bin:
    """The Recycle Bin that a file would go to. Takes about a millisecond."""
    if sys.platform != "win32":
        room = math.inf if has_trash(path) else 0
        return Bin(drive_of(path), room, room)
    import winreg
    from ctypes import wintypes

    class Info(ctypes.Structure):
        _fields_ = [("length", wintypes.DWORD), ("size", ctypes.c_int64), ("items", ctypes.c_int64)]

    kernel, shell = ctypes.WinDLL("kernel32"), ctypes.WinDLL("shell32")
    drive, volume, info = os.path.splitdrive(path)[0], ctypes.create_unicode_buffer(60), Info(ctypes.sizeof(Info))
    root = drive + os.sep
    if (kernel.GetDriveTypeW(root) != FIXED or not kernel.GetVolumeNameForVolumeMountPointW(root, volume, 60)
            or shell.SHQueryRecycleBinW(root, ctypes.byref(info))):
        return Bin(drive, 0, 0)
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, SETTINGS + "\\" + volume.value[volume.value.index("{"):-1]) as key:
            if winreg.QueryValueEx(key, "NukeOnDelete")[0]:  # "Don't move files to the Recycle Bin"
                return Bin(drive, 0, 0)
            most = winreg.QueryValueEx(key, "MaxCapacity")[0] * MB
    except OSError:  # nobody used it yet. This is what Windows gives it then
        whole = shutil.disk_usage(root).total
        most = min(whole, 40 * GB) // 10 + max(0, whole - 40 * GB) // 20
    return Bin(drive, most, max(0, most - info.size))


def has_trash(path: str) -> bool:
    """Whether a Mac has a Trash for what's on a file's drive. Most drives in a network have none, and neither do those that can only be read. macOS
    says where that folder is, and makes it on a drive that's new."""
    try:
        import objc
        from Foundation import NSURL, NSFileManager, NSTrashDirectory, NSUserDomainMask

        with objc.autorelease_pool():
            find, url = NSFileManager.defaultManager().URLForDirectory_inDomain_appropriateForURL_create_error_, NSURL.fileURLWithPath_(path)
            return any(find(NSTrashDirectory, NSUserDomainMask, url, make, None)[0] is not None for make in (False, True))
    except Exception as error:
        say_once("This Mac doesn't say where its Trash is, so nothing goes there", error)
        return False


noted: Set[str] = set()


def say_once(what: str, error: Exception) -> None:
    """For the log. What a Mac can't do for one file it can't do for thousands of others either."""
    if what not in noted:
        noted.add(what)
        log.warning("%s (%s: %s)", what, type(error).__name__, error)


ours: Dict[Tuple[str, str], Tuple[int, int, int]] = {}  # what a Mac's Trash got from here: its path in there and the one before, and what it was like
resting: Dict[str, float] = {}  # "Finder" -> until when nobody asks it again


def like(path: str) -> Optional[Tuple[int, int, int]]:
    """A thing's number on its drive, its size and its time. They stay when it only gets another place."""
    try:
        found = os.lstat(path)
        return found.st_ino, found.st_size, found.st_mtime_ns
    except OSError:
        return None


def is_another(there: str, was: Optional[Tuple[int, int, int]]) -> bool:
    """Whether something else is there than what was put there. Once somebody emptied a Mac's Trash, the next "Kick.wav" is right where the last one
    was. Not every drive has numbers that stay, but a file with the same size and time is as good."""
    now = like(there)
    return bool(was and now) and now[0] != was[0] and now[1:] != was[1:]


def is_mistaken(path: str) -> bool:
    """Whether Windows' shell would take another file for this one. It leaves out spaces and dots at the end of names, so for what's in
    "Kit " it goes to "Kit", which can have a file of the same name."""
    return sys.platform == "win32" and any(part[-1:] in (" ", ".") for part in path.split(os.sep))


def bin_it(path: str) -> Optional[str]:
    """Moves a file to the Recycle Bin and says where it is in there. None: it's still where it was. "": it's gone, and not to
    be found in the bin either. That can't happen to what fits in, so whoever gets it should stop. (A Mac may only not have said where it is.)"""
    was = like(path) if MAC else None
    went, there = (False, "") if is_mistaken(path) else move_over(path)
    if not went:
        return None
    there = os.path.normpath(there) if there else ""
    if system.key(there) == system.key(os.path.normpath(path)):
        return ""
    if was and there:
        ours[there, system.key(path)] = was
    return there


class Text(ctypes.Structure):
    """How Qt 6 keeps a text."""
    _fields_ = [("data", ctypes.c_void_p), ("letters", ctypes.c_void_p), ("count", ctypes.c_ssize_t)]


def move_over(path: str) -> Tuple[bool, str]:
    """Qt's moveToTrash(): whether it went, and its path in there. Called through PySide it lets no other thread go on until Windows is
    done, which can take half a second for a file. One of those answers Windows about every key that somebody presses (keys_windows.py)."""
    if MAC:
        return to_trash(path)
    from PySide6.QtCore import QFile

    try:
        qt = ctypes.CDLL("Qt6Core")  # it's there already
        move, free = qt["?moveToTrash@QFile@@SA_NAEBVQString@@PEAV2@@Z"], qt["??1QString@@QEAA@XZ"]
    except (OSError, AttributeError):  # another Qt calls it something else
        file = QFile(path)
        return file.moveToTrash(), file.fileName()
    move.restype, move.argtypes, free.argtypes = ctypes.c_bool, [ctypes.POINTER(Text)] * 2, [ctypes.POINTER(Text)]
    letters, there = ctypes.create_unicode_buffer(path), Text()
    went = move(Text(None, ctypes.addressof(letters), len(letters) - 1), there)
    said = ctypes.wstring_at(there.letters, there.count) if there.count else ""
    free(there)
    return went, said


def to_trash(path: str) -> Tuple[bool, str]:
    """The same on a Mac, through PyObjC, which lets the other threads go on. When macOS can't move a file there, it leaves it where it is
    (NSFileManager.h), and that's what happens on a drive without a Trash too."""
    try:
        import objc
        from Foundation import NSURL, NSFileManager

        with objc.autorelease_pool():
            went, where, why = NSFileManager.defaultManager().trashItemAtURL_resultingItemURL_error_(NSURL.fileURLWithPath_(path), None, None)
            if went:
                return True, str(where.path()) if where is not None else ""
            log.warning("macOS didn't take something into the Trash (%s)", why)
    except Exception as error:
        say_once("This Mac's Trash can't be used", error)
    try:
        os.lstat(path)
    except FileNotFoundError:  # and nothing else: a Mac can also refuse to say anything about a file
        return True, ""
    except OSError:
        pass
    return False, ""


def put_back(there: str, path: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if MAC:
        return out_of_trash(there, path)
    os.rename(there, path)
    share_again(path)
    folder, name = os.path.split(there)
    if name.startswith("$R"):  # what Windows noted about it
        try:
            os.remove(os.path.join(folder, "$I" + name[2:]))
        except OSError:
            pass


def out_of_trash(there: str, path: str) -> None:
    """macOS lets a program move something out of the Trash when it knows its name there, as far as anybody tried (issue 294 of mac-cleaner). In case
    it doesn't on some Mac, Finder may: macOS asks the person once whether dawqol can ask it."""
    was = ours.get((there, system.key(path)))
    if is_another(there, was):
        raise FileNotFoundError(errno.ENOENT, "something else has its name in the Trash now", there)
    try:
        return system.rename(there, path)
    except OSError as error:
        if error.errno not in (errno.EPERM, errno.EACCES, errno.EXDEV):
            raise
        log.info("macOS doesn't let dawqol take something out of the Trash (%s), so Finder has to", error)
    folder, name = os.path.dirname(path), os.path.basename(there)
    landed = os.path.join(folder, name)  # Finder keeps the name that it has in the Trash. That's another one when there was one like it already
    if os.path.lexists(landed) or time.monotonic() < resting.get("Finder", 0):
        raise StaysInBin(errno.EPERM, "it's still in the Trash", there, None, path)
    try:
        asked = subprocess.run(["/usr/bin/osascript", "-e", ASK_FINDER, there, folder], stdin=subprocess.DEVNULL, capture_output=True, timeout=FINDER_WAIT)
        said = asked.stderr.decode("utf-8", "replace").strip() if asked.returncode else ""
        silent = any(each in said for each in NOT_NOW)
    except (OSError, subprocess.SubprocessError) as error:
        said, silent = str(error), True
    if said:
        log.warning("Finder didn't take it out of the Trash either (%s)", said)
    if silent:
        resting["Finder"] = time.monotonic() + FINDER_REST
    if not os.path.lexists(landed):
        raise StaysInBin(errno.EPERM, "it's still in the Trash", there, None, path)
    if is_another(landed, was):  # macOS hadn't said anything about it in there
        to_trash(landed)
        raise FileNotFoundError(errno.ENOENT, "something else has its name in the Trash now", there)
    if name != os.path.basename(path):
        try:
            system.rename(landed, path)
        except OSError as error:  # it's back in its folder, and that's what counts
            log.warning("It keeps the name that it had in the Trash (%s)", error)


def share_again(path: str) -> None:
    """In the Recycle Bin only its owner may open a file. Back in its folder it's for whoever the folder is for, as Explorer does it. A few
    folders pass nothing on, and then nobody could open it at all, so it keeps the rights that it has."""
    if sys.platform != "win32":
        return
    system, none, held = ctypes.WinDLL("advapi32"), ctypes.create_string_buffer(8), ctypes.c_void_p()
    system.SetNamedSecurityInfoW.argtypes = [ctypes.c_wchar_p, ctypes.c_int, ctypes.c_ulong, *[ctypes.c_void_p] * 4]
    system.GetNamedSecurityInfoW.argtypes = [ctypes.c_wchar_p, ctypes.c_int, ctypes.c_ulong, *[ctypes.c_void_p] * 5]
    system.SetFileSecurityW.argtypes = [ctypes.c_wchar_p, ctypes.c_ulong, ctypes.c_void_p]
    if system.GetNamedSecurityInfoW(path, 1, 0x4, None, None, None, None, ctypes.byref(held)):
        return
    if system.InitializeAcl(none, 8, 2):  # no rights of its own. The folder's come by themselves: DACL_SECURITY_INFORMATION, not protected from them
        system.SetNamedSecurityInfoW(path, 1, 0x4 | 0x20000000, None, None, none, None)
        try:
            open(path, "rb").close()
        except PermissionError:
            system.SetFileSecurityW(path, 0x4, held)  # the other one leaves out what came from the folder that the file was in at first
    ctypes.windll.kernel32.LocalFree(held)


def show_bin() -> None:
    from .folders import come_forward, mac_open  # in here, because folders.py needs this file

    come_forward()
    if sys.platform == "win32":
        subprocess.Popen(["explorer", "shell:RecycleBinFolder"])
    else:
        mac_open(str(Path.home() / ".Trash"))
