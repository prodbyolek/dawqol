"""What's different on a Mac when it's about files: which paths are the same one, what Finder keeps out of sight, what's only in
a cloud, how downloads are marked, and what things are called there.

On Windows each of these is what the loader always did.
"""

from __future__ import annotations

import ctypes
import errno
import logging
import os
import shutil
import stat
import sys
import time
import unicodedata
from typing import IO, Optional, Tuple

log = logging.getLogger(__name__)

MAC = sys.platform == "darwin"
SYSTEM = "macOS" if MAC else "Windows"
BIN = "Trash" if MAC else "Recycle Bin"
IN_ITS_FOLDER = "Show in Finder" if MAC else "Open in Explorer"  # what the pages call it

CLOUD = 0x1000 | 0x40000 | 0x400000  # how Windows marks files that are only in OneDrive or another cloud
DATALESS = 0x40000000  # and how a Mac does, for every cloud: SF_DATALESS
DOWNLOADED = "com.apple.quarantine"  # what a Mac's browsers put on their downloads
COPY_ALL = 0b1111  # rights, times, marks and what's in it: COPYFILE_ALL
# Folders that Finder shows as one thing: a song of Logic, a plugin, somebody's photos. Nobody sorts what's in them
BUNDLES = (".app", ".band", ".bundle", ".component", ".vst", ".vst3", ".clap", ".aaxplugin", ".framework", ".plugin", ".kext", ".pkg", ".logicx", ".lso",
           ".fcpbundle", ".imovielibrary", ".photoslibrary", ".musiclibrary", ".tvlibrary", ".aplibrary", ".rtfd", ".key", ".pages", ".numbers")


def not_allowed(error: OSError) -> bool:
    """Whether a Mac kept us out because nobody allowed it yet, in its Privacy & Security. Rights of the usual kind say EACCES instead."""
    return MAC and error.errno == errno.EPERM


class NoProgram(OSError):
    """Nothing on this Mac opens a file like that. Windows says the same with its number 1155."""


def mac_version() -> Tuple[int, ...]:
    """Which macOS this is, like (27, 3, 1). Python itself says 16 to programs that were built for older ones."""
    if not MAC:
        return ()
    try:
        room, size = ctypes.create_string_buffer(64), ctypes.c_size_t(64)
        ctypes.CDLL(None).sysctlbyname(b"kern.osproductversion", room, ctypes.byref(size), None, ctypes.c_size_t(0))
        said = tuple(int(part) for part in room.value.decode().split("."))
    except (OSError, AttributeError, ValueError):
        return ()
    return mac_version_of(said, os.uname().release)


def mac_version_of(said: Tuple[int, ...], darwin: str) -> Tuple[int, ...]:
    """macOS gives a program that was built for an older one the number that that one knows: 16 for 26, 10.16 for 11 and later. The
    number of its core is always right: 22 for 13, 23 for 14, 24 for 15, then 25 for 26 and 27 for 27."""
    try:
        core = int(darwin.split(".")[0])
    except ValueError:
        return said
    if said[:1] == (16,) or said[:2] == (10, 16):
        return (core + 1 if core == 25 else core if core >= 27 else core - 9, *said[1 if said[0] == 16 else 2:])
    return said


# ---------- Paths ----------

def key(path: str) -> str:
    """The same for every way to write a path. Neither system tells big letters from small ones, and on a Mac "é" can be one letter or
    two: a drive, a ZIP and a DAW each have it their own way. Only for comparing, never to open something."""
    return unicodedata.normalize("NFC", path).lower() if MAC else os.path.normcase(path)


def drive_of(path: str) -> str:
    """What a path is on: "D:", or where its drive shows up on a Mac, like "/Volumes/Samples". That's "/" for the Mac's own one."""
    if not MAC:
        return os.path.splitdrive(path)[0]
    parts = path.split("/", 3)
    return "/".join(parts[:3]) if parts[0] == "" and parts[1:2] == ["Volumes"] and len(parts) > 2 and parts[2] else "/"


def is_bundle(name: str) -> bool:
    """Whether a folder with this name is one thing for a Mac."""
    return MAC and name.lower().endswith(BUNDLES)


# ---------- What a file is like ----------

def only_in_cloud(found: os.stat_result) -> bool:
    """Whether it's not on this computer. Whoever reads it anyway waits until all of it is downloaded."""
    return bool(getattr(found, "st_flags", 0) & DATALESS if MAC else getattr(found, "st_file_attributes", 0) & CLOUD)


def is_marked_hidden(found: os.stat_result) -> bool:
    """As in Explorer, which shows what's only marked as the system's: folders with an icon of their own often are. A name with a dot
    in front is another thing."""
    return bool(getattr(found, "st_flags", 0) & stat.UF_HIDDEN if MAC else getattr(found, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_HIDDEN)


# ---------- A Mac's own functions ----------

def _library():
    """What every Mac has, and Python has no names for."""
    library = ctypes.CDLL(None, use_errno=True)
    library.getxattr.restype = ctypes.c_ssize_t
    library.getxattr.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_int]
    library.setxattr.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_int]
    return library


def note_of(path: str, name: str) -> bytes:
    """One of the notes that a Mac keeps beside a file ("extended attributes"). Empty when it has none."""
    if not MAC:
        return b""
    try:
        room = ctypes.create_string_buffer(4096)
        length = _library().getxattr(os.fsencode(path), name.encode(), room, len(room), 0, 0)
        return room.raw[:length] if length > 0 else b""
    except (OSError, AttributeError, ValueError):
        return b""


def note_down(path: str, name: str, what: bytes) -> bool:
    if not MAC:
        return False
    try:
        return _library().setxattr(os.fsencode(path), name.encode(), what, len(what), 0, 0) == 0
    except (OSError, AttributeError, ValueError):
        return False


def download_mark(path: str) -> bytes:
    """What a browser noted about a download, or nothing. Both systems warn before a program that has it starts."""
    if MAC:
        return note_of(path, DOWNLOADED)
    if sys.platform != "win32":
        return b""
    try:
        with open(f"{path}:Zone.Identifier", "rb") as mark:
            return mark.read(4096)
    except OSError:
        return b""  # it has none, or it's on a drive that can't keep that


def mark_download(path: str, mark: bytes = b"") -> None:
    """Marks a file as browsers mark their downloads, or with the mark of another file."""
    if MAC:
        note_down(path, DOWNLOADED, mark or f"0081;{int(time.time()):x};dawqol;".encode())
    elif sys.platform == "win32":
        try:
            with open(f"{path}:Zone.Identifier", "wb") as there:
                there.write(mark or b"[ZoneTransfer]\r\nZoneId=3\r\n")
        except OSError:
            pass  # not every drive can keep that


def copy(old: str, new: str) -> None:
    """A copy with its time and the mark of a download, and on a Mac with its tags and notes too: Python's own one leaves those behind."""
    if MAC:
        try:
            if ctypes.CDLL(None, use_errno=True).copyfile(os.fsencode(old), os.fsencode(new), None, COPY_ALL) == 0:
                return
        except (OSError, AttributeError):
            pass
    shutil.copyfile(old, new)
    mark = download_mark(old)
    if mark:
        mark_download(new, mark)
    shutil.copystat(old, new)  # last, because the mark counts as a change, and one that's read-only takes none


DISK, ACCESS_TIMES, FROM_CLOUD = 0, 2, 3  # what a thread's reading does: IOPOL_TYPE_DISK, _VFS_ATIME_UPDATES, _VFS_MATERIALIZE_DATALESS_FILES
OFF, THROTTLED = 1, 3  # IOPOL_ATIME_UPDATES_OFF and IOPOL_MATERIALIZE_DATALESS_FILES_OFF are both 1


def thread_reads(kind: int, how: int) -> bool:
    """Says how everything that this thread reads from now on is read, on a Mac: only when nobody else needs the drive (DISK, THROTTLED), without
    noting that somebody opened it (ACCESS_TIMES, OFF), or without fetching anything from a cloud (FROM_CLOUD, OFF)."""
    if not MAC:
        return False
    try:
        return ctypes.CDLL(None, use_errno=True).setiopolicy_np(kind, 1, how) == 0  # 1: IOPOL_SCOPE_THREAD
    except (OSError, AttributeError):
        return False


def rename(old: str, new: str) -> None:
    """os.rename that never writes over anything. Windows' own one doesn't, but a Mac's would, and between a look at what's there and the move a
    DAW can write its file. Only the big and small letters of a name may change, although its old name is there then."""
    import errno

    if MAC:
        try:
            if ctypes.CDLL(None, use_errno=True).renamex_np(os.fsencode(old), os.fsencode(new), 4) == 0:  # 4: RENAME_EXCL
                return
            why = ctypes.get_errno()
        except (OSError, AttributeError):
            why = errno.ENOTSUP
        if why not in (errno.ENOTSUP, errno.EOPNOTSUPP, errno.EINVAL, errno.EEXIST):
            raise OSError(why, os.strerror(why), old, None, new)
        # Some drives can't do that (many in a network), and some see somebody else in the same name with other letters. So this has to look itself
        if os.path.lexists(new) and not (key(old) == key(new) and os.path.samestat(os.lstat(old), os.lstat(new))):
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), old, None, new)
    os.rename(old, new)


class _Ids(ctypes.Structure):  # Windows' FILE_PROCESS_IDS_USING_FILE_INFORMATION, with room for 64
    _fields_ = [("count", ctypes.c_ulong), ("ids", ctypes.c_size_t * 64)]


class _Status(ctypes.Structure):  # IO_STATUS_BLOCK
    _fields_ = [("status", ctypes.c_void_p), ("information", ctypes.c_size_t)]


def open_elsewhere(path: str) -> Optional[bool]:
    """Whether another program has that file open now, as Windows says it: a DAW that still writes its render. None where that can't be
    told: on macOS, and on drives that don't say. It asks without opening the file for reading or writing, so nobody is kept from it."""
    if sys.platform != "win32":
        return None
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = ctypes.c_void_p
    kernel.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p]
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    ask = ctypes.WinDLL("ntdll").NtQueryInformationFile
    ask.restype, ask.argtypes = ctypes.c_long, [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int]
    handle = kernel.CreateFileW(path, 0x80, 7, None, 3, 0, None)  # FILE_READ_ATTRIBUTES, shared with everybody, OPEN_EXISTING
    if handle in (None, ctypes.c_void_p(-1).value):
        return None
    try:
        ids, status = _Ids(), _Status()
        if ask(handle, ctypes.byref(status), ctypes.byref(ids), ctypes.sizeof(ids), 47) < 0:  # FileProcessIdsUsingFileInformation
            return None
        return any(ids.ids[number] != os.getpid() for number in range(min(ids.count, len(ids.ids))))
    finally:
        kernel.CloseHandle(handle)


def hold(path: str) -> Optional[IO[str]]:
    """Locks a file for as long as this process runs, or until the file that this returns is closed (macOS and other Unixes). macOS takes
    the lock away when the process ends, however it ends. None when another process holds it, or when it can't be had."""
    import fcntl

    try:
        file = open(path, "a")
    except OSError:
        return None
    try:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        file.close()
        return None
    return file


def held_elsewhere(path: str) -> bool:
    """Whether another process holds that file locked (see hold), so whether it still runs. Also when this one holds it, with another file."""
    import fcntl

    try:
        with open(path, "a") as file:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False  # it can't even be looked at: then nothing can hold it either
    return False


class _LastInput(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint), ("time", ctypes.c_uint)]  # Windows' LASTINPUTINFO


def _since(now: int, then: int) -> float:
    """Seconds between two of Windows' tick counts, which start again at 0 after 49.7 days."""
    return ((now - then) & 0xFFFFFFFF) / 1000


def idle_seconds() -> Optional[float]:
    """How long ago somebody last used the keyboard or the mouse, in seconds: never which keys. The profile counts time in a DAW as
    in use only while this is short. None when it can't be had."""
    try:
        if MAC:
            from .backends import mac

            return float(mac.idle_seconds())
        info = _LastInput(ctypes.sizeof(_LastInput), 0)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
            return None
        return _since(ctypes.windll.kernel32.GetTickCount(), info.time)
    except Exception:
        log.debug("No time since the last input", exc_info=True)
        return None
