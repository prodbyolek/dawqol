"""Puts the plugin "dawqol Monitor" where FL Studio and Live look for plugins, and takes it out again.

That folder belongs to Windows, and on most computers only an administrator may write there. So Windows itself copies the files, as it does for
its own Explorer, and asks the person when it has to. Nothing of dawqol ever runs as administrator."""

from __future__ import annotations

import ctypes
import hashlib
import json
import msvcrt
import os
import time
import uuid
import winreg
from contextlib import contextmanager
from ctypes import wintypes
from functools import lru_cache
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional, Tuple

from ..config import TEST_INSTALL

BUNDLE = "dawqol Monitor.vst3"
LIBRARY, ABOUT = f"Contents/x86_64-win/{BUNDLE}", "Contents/Resources/moduleinfo.json"

# How Windows is asked to do it, twice: silently, which is all it takes where the folder is open, and then with its question
QUIET, ASKING = 0x900E14, 0x10840E14
DECLINED = (0x80270000, 0x80270001, 0x800704C7)  # an answer that nobody gives for two minutes is a No as well
IN_USE = (0x80270027, 0x80270028, 0x80070020)
NO_RIGHTS = (0x80270002, 0x80270021, 0x80270022, 0x80070005, 0x800702E4)

ADDS, REMOVES, READS = 0x2 | 0x4, 0x10000, 0x80000000  # rights: files and folders in a folder, the thing itself, what's in a file
SCANNED = 2.0  # s that a scanner may hold a new file

Steps = List[Tuple[str, ...]]  # ("copy", what, the folder it goes into) or ("delete", what)
ole32, shell32, rstrtmgr = ctypes.WinDLL("ole32"), ctypes.WinDLL("shell32"), ctypes.WinDLL("rstrtmgr")
user32, kernel32, advapi32 = (ctypes.WinDLL(name, use_last_error=True) for name in ("user32", "kernel32", "advapi32"))
ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
kernel32.CreateFileW.restype = wintypes.HANDLE
kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.GetCurrentProcess.restype = wintypes.HANDLE
advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
advapi32.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
user32.CreateWindowExW.restype = wintypes.HWND
user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, *[ctypes.c_int] * 4, wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p]
user32.SetLayeredWindowAttributes.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_byte, wintypes.DWORD]
user32.SetForegroundWindow.argtypes = user32.DestroyWindow.argtypes = [wintypes.HWND]
NOBODY = wintypes.HANDLE(-1).value


class _User(ctypes.Structure):  # RM_PROCESS_INFO
    _fields_ = [("pid", wintypes.DWORD), ("started", wintypes.FILETIME), ("name", wintypes.WCHAR * 256), ("service", wintypes.WCHAR * 64), ("kind", ctypes.c_int),
                ("status", wintypes.ULONG), ("session", wintypes.DWORD), ("restarts", wintypes.BOOL)]


# Where it goes, and what's there

@lru_cache(None)
def _common() -> Path:
    """Windows' folder for what all programs share, on this computer."""
    where = ctypes.c_void_p()
    _fine(shell32.SHGetKnownFolderPath(_guid("6365d5a7-0f0d-45e5-87f6-0da56b6a4f7d"), 0, None, ctypes.byref(where)))  # FOLDERID_ProgramFilesCommonX64
    try:
        return Path(ctypes.wstring_at(where.value))
    finally:
        ole32.CoTaskMemFree(where)


def folder() -> Path:
    """Where every DAW looks for VST3 plugins. A test has one of its own, beside its program."""
    return Path(TEST_INSTALL).absolute().with_name("VST3") if TEST_INSTALL else _common() / "VST3"


def contents(bundle: Path) -> Dict[str, str]:
    """Every file in there with its SHA-256, or "" for one that can't be read. {}: there is none."""
    found = {}
    for at, _, names in os.walk(bundle):
        for path in (Path(at, name) for name in names):
            try:
                found[path.relative_to(bundle).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:
                found[path.relative_to(bundle).as_posix()] = ""
    return found


def version_of(bundle: Path) -> str:
    """What it says about itself, "" when it says nothing."""
    try:
        said = json.loads((bundle / ABOUT).read_text(encoding="utf-8"))["Version"]
    except (OSError, ValueError, LookupError, TypeError):
        return ""
    return said if isinstance(said, str) else ""


def users_of(file: Path) -> Optional[List[str]]:
    """What Windows calls the programs that have it open. None: it doesn't say."""
    session, most = wintypes.DWORD(), 32
    if rstrtmgr.RmStartSession(ctypes.byref(session), 0, ctypes.create_unicode_buffer(33)):
        return None
    try:
        if rstrtmgr.RmRegisterResources(session, 1, (wintypes.LPCWSTR * 1)(str(file)), 0, None, 0, None):
            return None
        for _ in range(5):
            need, have, why, found = wintypes.UINT(), wintypes.UINT(most), wintypes.DWORD(), (_User * most)()
            said = rstrtmgr.RmGetList(session, ctypes.byref(need), ctypes.byref(have), found, ctypes.byref(why))
            if said == 0:
                return [user.name for user in found[:have.value]]
            if said != 234:  # that there are more of them
                return None
            most = need.value + 8
        return None
    finally:
        rstrtmgr.RmEndSession(session)


# What somebody may do here

def asks(where: Path) -> str:
    """Whether Windows asks before anybody writes there: "", "yes", or "password" when this account isn't an administrator's. Nothing is written for this."""
    there = where / BUNDLE
    if _opens(where if where.is_dir() else where.parent, ADDS) and (not there.is_dir() or _opens(there, ADDS | REMOVES)):
        return ""
    return "yes" if _administrator() else "password"


def _opens(path: Path, rights: int) -> bool:
    handle = kernel32.CreateFileW(str(path), rights, 7, None, 3, 0x02000000, None)  # shared with everybody, only if it's there, a folder too
    if handle == NOBODY:
        return False
    kernel32.CloseHandle(handle)
    return True


def _administrator() -> bool:
    """Whether a click is enough. An administrator's programs run with half of the rights until then."""
    token, kind, size = wintypes.HANDLE(), wintypes.DWORD(), wintypes.DWORD()
    if advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 8, ctypes.byref(token)):  # TOKEN_QUERY
        try:
            advapi32.GetTokenInformation(token, 18, ctypes.byref(kind), ctypes.sizeof(kind), ctypes.byref(size))  # TokenElevationType
        finally:
            kernel32.CloseHandle(token)
    return kind.value == 3 or bool(shell32.IsUserAnAdmin())


def blocked(signed: str) -> bool:
    """Whether Windows' Smart App Control would stop every DAW from loading it: it takes nothing that nobody has signed."""
    if signed:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\CI\Policy") as key:
            return winreg.QueryValueEx(key, "VerifiedAndReputablePolicyState")[0] == 1  # 2: it only watches
    except OSError:
        return False


# In and out. Both say "done", "no" (somebody declined, or didn't answer), "used" (a program has it open), "rights", or Windows' own number

def put_in(stage: Path, files: Dict[str, str], ask: Optional[Callable[[], None]]) -> str:
    """stage: a folder of the person's own with VST3/dawqol Monitor.vst3 in it, and nothing else. files: what has to be in there; "broken" when it isn't.
    ask: called right before Windows asks, so that its question comes in front. None: it never asks."""
    there, new = folder() / BUNDLE, stage / "VST3" / BUNDLE
    if contents(there) == files:
        return "done"
    if users_of(there / LIBRARY):
        return "used"  # before the question, never after it
    with _held(new, files) as right:
        if not right or os.listdir(stage / "VST3") != [BUNDLE]:
            return "broken"
        steps: Steps = [("copy", str(new), str(folder()))] if folder().is_dir() else [("copy", str(stage / "VST3"), str(folder().parent))]
        if set(contents(there)) - set(files):
            steps.insert(0, ("delete", str(there)))  # Windows adds to what's there, so a file of an older version would stay
        return _settled(steps, ask, lambda: contents(there) == files)


def take_out(ask: Optional[Callable[[], None]]) -> str:
    there = folder() / BUNDLE
    if not os.path.lexists(there):
        return "done"
    if users_of(there / LIBRARY):
        return "used"
    return _settled([("delete", str(there))], ask, lambda: not os.path.lexists(there))


@contextmanager
def _held(bundle: Path, files: Dict[str, str]) -> Iterator[bool]:
    """Whether these are its files. Until this ends nobody can change or remove them, only read them: between a look at them and Windows' copy there's
    a question that may stand for minutes."""
    held = []
    try:
        for name in files:
            handle = kernel32.CreateFileW(str(bundle / name), READS, 1, None, 3, 0, None)  # others may only read
            if handle == NOBODY:
                break
            held.append(open(msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY), "rb"))
        yield len(held) == len(files) and contents(bundle) == files
    finally:
        for file in held:
            file.close()


def _settled(steps: Steps, ask: Optional[Callable[[], None]], done: Callable[[], bool]) -> str:
    started = ole32.CoInitializeEx(None, 2 | 4)  # COINIT_APARTMENTTHREADED, COINIT_DISABLE_OLE1DDE
    try:
        said = _perform(steps, QUIET)
        if said in NO_RIGHTS and ask:
            said = _asked(steps, ask)
    finally:
        if started >= 0:
            ole32.CoUninitialize()
    known = "no" if said in DECLINED else "used" if said in IN_USE else "rights" if said in NO_RIGHTS else ""
    if known == "no" and users_of(folder() / BUNDLE / LIBRARY):
        known = "used"  # a DAW has opened it since, and then no Yes helps
    until = time.monotonic() + SCANNED
    while not done():  # what lies there counts, whatever Windows says
        if known or time.monotonic() > until:
            return known or f"0x{said:08X}"
        time.sleep(.1)
    return "done"


def _asked(steps: Steps, ask: Callable[[], None]) -> int:
    """With Windows' question. That comes in front only for a program that has a window in front, so there's one that nobody sees."""
    window = user32.CreateWindowExW(0x80088, "Static", "dawqol", 0x90000000, 0, 0, 1, 1, None, None, None, None)  # no button in the taskbar, on top, see-through
    user32.SetLayeredWindowAttributes(window, 0, 0, 2)
    ask()
    user32.SetForegroundWindow(window)
    try:
        return _perform(steps, ASKING, window)
    finally:
        user32.DestroyWindow(window)


# How Windows is told to do it: its IFileOperation

def _guid(text: str) -> ctypes.Array:
    return (ctypes.c_ubyte * 16).from_buffer_copy(uuid.UUID(text).bytes_le)


def _fine(result: int) -> None:
    if result < 0:
        raise OSError(f"Windows says 0x{result & 0xFFFFFFFF:08X}")


def _call(thing: ctypes.c_void_p, method: int, kinds: tuple = (), *given) -> int:
    methods = ctypes.cast(thing, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    return ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *kinds)(methods[method])(thing, *given)


def _perform(steps: Steps, flags: int, window: Optional[int] = None) -> int:
    """All of them as one, so that there's at most one question. 0, or what Windows says went wrong."""
    if TEST_INSTALL and any(_common() in (Path(path), *Path(path).parents) for _, *paths in steps for path in paths):
        raise RuntimeError("a test never gets near the real folder")
    operation, things = ctypes.c_void_p(), []

    def item(path: str) -> ctypes.c_void_p:
        thing = ctypes.c_void_p()
        _fine(shell32.SHCreateItemFromParsingName(wintypes.LPCWSTR(path), None, _guid("43826d1e-e718-42ee-bc55-a1e261c37bfe"), ctypes.byref(thing)))  # IShellItem
        things.append(thing)
        return thing

    _fine(ole32.CoCreateInstance(_guid("3ad05575-8857-4850-9277-11b85bdb8e09"), None, 0x17, _guid("947aab5f-0a5c-4c13-b4d6-4bf7836fc9f8"), ctypes.byref(operation)))
    try:
        pointer, stopped = ctypes.c_void_p, wintypes.BOOL()
        _fine(_call(operation, 5, (wintypes.DWORD,), flags))  # SetOperationFlags
        if window:
            _fine(_call(operation, 9, (wintypes.HWND,), window))  # SetOwnerWindow
        for do, what, *into in steps:
            if do == "copy":
                _fine(_call(operation, 16, (pointer, pointer, wintypes.LPCWSTR, pointer), item(what), item(into[0]), None, None))  # CopyItem
            else:
                _fine(_call(operation, 18, (pointer, pointer), item(what), None))  # DeleteItem
        result = _call(operation, 21)  # PerformOperations
        _call(operation, 22, (ctypes.POINTER(wintypes.BOOL),), ctypes.byref(stopped))  # GetAnyOperationsAborted: it can say that all is fine and have left something out
        return result & 0xFFFFFFFF if result < 0 else DECLINED[1] if stopped.value else 0
    finally:
        for thing in (*things, operation):
            _call(thing, 2)  # Release
