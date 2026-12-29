"""What the Cleaner reads in files: whether one is broken, and which samples a project uses.

Everything here only reads. When there's any doubt a file counts as fine: a good file in the list of broken ones is worse than
a broken one that's missing there.
"""

from __future__ import annotations

import binascii
import errno
import html
import io
import logging
import os
import re
import struct
import sys
import time
import unicodedata
import zipfile
import zlib
from functools import lru_cache
from typing import BinaryIO, Callable, Container, Dict, Iterator, List, Optional, Set, Tuple

from . import system

log = logging.getLogger(__name__)

PIECE = 1024 ** 2
NOT_HERE = 0x1000 | 0x40000 | 0x400000  # Windows: offline, or fetched from a cloud as soon as somebody reads it. A Mac says it in its own way, see marks_of() in search.py
MOST_PROJECT = 200 * 1024 ** 2  # of a project's file, and four times that once it's unpacked
MOST_UNPACKED = 20 * 1024 ** 3  # of an archive. Bigger ones only get a look at their list

# "broken": nothing in it can be used. "damaged": a part of it is gone or unfinished, the rest may still be good
Verdict = Optional[Tuple[str, str]]


class Stopped(Exception):
    """Somebody pressed Stop."""


def go_on() -> None:
    """Called between pieces. The Cleaner's own one raises Stopped."""


_said: Set[str] = set()


def say_once(what: str) -> None:
    """Into the log, when a Mac can't do something. It's asked the same about thousands of files."""
    if what not in _said:
        _said.add(what)
        log.warning(what)


# ---------- Opening ----------

def _kernel():
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.GetFileTime.argtypes = kernel.SetFileTime.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    return kernel


READ, READ_TIMES, WRITE_TIMES, OTHERS_READ, OTHERS_WRITE, OTHERS_DELETE = 0x80000000, 0x80, 0x100, 1, 2, 4
EXISTING, NO_RECALL = 3, 0x00100000  # a file that's only in a cloud isn't fetched
NOBODY = -1 & (1 << 8 * struct.calcsize("P")) - 1  # what CreateFileW gives when it didn't work


def _open(kernel, path: str, others: int) -> int:
    """Opens a file to read it as if nobody did: otherwise nothing would look unused after the first search. Windows can be told
    not to note it. But Windows Defender looks at many files itself as soon as anybody opens them, on some drives at most of
    them, and that's noted. So the time from before is put back then."""
    import ctypes

    before, now, never = ctypes.c_ulonglong(), ctypes.c_ulonglong(), ctypes.c_ulonglong(2 ** 64 - 1)
    asking = kernel.CreateFileW(path, READ_TIMES, OTHERS_READ | OTHERS_WRITE | OTHERS_DELETE, None, EXISTING, NO_RECALL, None)  # which isn't noted
    if asking != NOBODY:
        kernel.GetFileTime(asking, None, ctypes.byref(before), None)
        kernel.CloseHandle(asking)
    handle = kernel.CreateFileW(path, READ | WRITE_TIMES, others, None, EXISTING, NO_RECALL, None)
    if handle == NOBODY:  # it may not be changed, not even its times
        return kernel.CreateFileW(path, READ, others, None, EXISTING, NO_RECALL, None)
    kernel.GetFileTime(handle, None, ctypes.byref(now), None)
    if before.value and now.value != before.value:
        kernel.SetFileTime(handle, None, ctypes.byref(before), None)
    kernel.SetFileTime(handle, None, ctypes.byref(never), None)  # "don't note it"
    return handle


def read_last() -> None:
    """What this thread reads waits for what other programs want from the drive: beside a DAW that loads its samples from a hard
    disk, a search would hold it up for a tenth of a second each time otherwise. Only the reading gets a lower priority. With
    one for the processor too, this thread would hold up all of the loader: Python lets only one of them go at a time.

    On a Mac a thread can say two more things about all that it reads, which Windows wants to hear for each file (_open): that it's no
    use of a file, and that nothing may be fetched from a cloud for it. Reading what's only there fails then."""
    if system.MAC:
        if not all([system.thread_reads(*how) for how in ((system.DISK, system.THROTTLED), (system.ACCESS_TIMES, system.OFF), (system.FROM_CLOUD, system.OFF))]):
            say_once("This Mac doesn't let the Cleaner say how it reads. What's only in a cloud is left out by its mark then")
        return
    if sys.platform != "win32":
        return
    import ctypes

    kernel, inner = ctypes.WinDLL("kernel32"), ctypes.WinDLL("ntdll")
    kernel.GetCurrentThread.restype = ctypes.c_void_p
    inner.NtSetInformationThread.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong]
    inner.NtSetInformationThread(kernel.GetCurrentThread(), 22, ctypes.byref(ctypes.c_ulong(0)), 4)  # ThreadIoPriority: very low


class Plain(io.FileIO):
    """Says what Windows said when a file can't be read. Python itself only says "permission denied" then, or "invalid argument",
    also when the drive is dying."""

    def readinto(self, buffer):
        try:
            return super().readinto(buffer)
        except OSError as error:
            import ctypes

            kernel = ctypes.WinDLL("kernel32")
            kernel.GetModuleHandleW.restype = ctypes.c_void_p
            # Windows' C library, which Python reads with. The packed loader has another one too, and that knows nothing of this
            windows = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "ucrtbase.dll")
            library = ctypes.CDLL("", handle=kernel.GetModuleHandleW(windows))
            said = getattr(library, "__doserrno")  # written the usual way, Python looks for "_Plain__doserrno"
            said.restype = ctypes.POINTER(ctypes.c_ulong)
            error.winerror = said()[0]
            raise


def open_quietly(path: str) -> BinaryIO:
    """Opens a file without its time of the last use changing. It also lets every other program go on renaming, writing and
    deleting it."""
    if sys.platform != "win32":
        return open(path, "rb")
    import ctypes
    import msvcrt

    kernel = _kernel()
    handle = _open(kernel, path, OTHERS_READ | OTHERS_WRITE | OTHERS_DELETE)
    if handle == NOBODY:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return io.BufferedReader(Plain(msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY), "rb"))
    except OSError:
        kernel.CloseHandle(handle)
        raise


def is_written(path: str) -> bool:
    """Whether a program has a file open to write it: a recording that goes on, say. Its size and time can be old until it's done."""
    if system.MAC:
        return bool(_how_open(path))
    if sys.platform != "win32":
        return False
    import ctypes

    kernel = _kernel()
    handle = _open(kernel, path, OTHERS_READ | OTHERS_DELETE)
    if handle == NOBODY:
        return ctypes.get_last_error() == 32  # somebody writes, and we asked for nobody to
    kernel.CloseHandle(handle)
    return False


# ---------- What only a Mac says ----------

OF_THIS_PERSON, ITS_FILES, A_FILE, ABOUT_IT, TO_WRITE = 4, 1, 1, 1, 2  # PROC_UID_ONLY, PROC_PIDLISTFDS, PROX_FDTYPE_VNODE, PROC_PIDFDVNODEINFO, and the kernel's FWRITE
ABOUT = 176  # bytes that it says about an open file (struct vnode_fdinfo): how it's open comes first, its drive is at 24 and its number at 32
_open_ones: Tuple[float, Dict[Tuple[int, int], bool]] = (0.0, {})  # until when an answer counts, and that


def is_open(path: str) -> bool:
    """Whether another program on a Mac has a file open, like a DAW that plays it. Windows doesn't move such a file at all, but a Mac does: the program
    goes on with it in the Trash, and finds it no more the next time."""
    return system.MAC and _how_open(path) is not None


def _how_open(path: str) -> Optional[bool]:
    """None: no other program has it open. True: one of them writes to it."""
    try:
        seen = os.stat(path)
    except OSError:
        return None
    return open_now().get((seen.st_dev & 0xFFFFFFFF, seen.st_ino))


def open_now() -> Dict[Tuple[int, int], bool]:
    """The files that somebody's programs have open on a Mac, each by its drive and its number there, and whether one of them writes to it. A Mac only
    says what a program has open. So all of them are asked at once, and that counts for a second: before a cleaning it's wanted for every song.
    When it doesn't say so nobody knows, and all that's left is that a search leaves new files alone (STILL_BUSY in search.py)."""
    global _open_ones
    if time.monotonic() > _open_ones[0]:
        began, found = time.monotonic(), {}
        try:
            found = _ask_for_open_ones()
        except Exception as error:  # nobody promised that these functions stay
            say_once(f"This Mac doesn't say which files are open ({type(error).__name__})")
        now = time.monotonic()
        _open_ones = now + max(1.0, 10 * (now - began)), found  # a tenth of the time at most
    return _open_ones[1]


def _ask_for_open_ones() -> Dict[Tuple[int, int], bool]:
    import ctypes

    library, found = ctypes.CDLL(None, use_errno=True), {}
    library.proc_listpids.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int]
    library.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    library.proc_pidfdinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
    programs, about, this = (ctypes.c_int32 * 20_000)(), ctypes.create_string_buffer(ABOUT), os.getpid()
    count = library.proc_listpids(OF_THIS_PERSON, os.getuid(), programs, ctypes.sizeof(programs)) // 4
    if count <= 0:  # that's how it says that it didn't work: this program at least is there
        raise OSError(ctypes.get_errno(), "no programs")
    for program in programs[:count]:
        room = ctypes.create_string_buffer(library.proc_pidinfo(program, ITS_FILES, 0, None, 0) + 512)  # it may open some more meanwhile
        length = library.proc_pidinfo(program, ITS_FILES, 0, room, len(room))  # 0: it ended, or it's nobody else's business
        for number, kind in struct.iter_unpack("=iI", room.raw[:length // 8 * 8]):
            if kind == A_FILE and library.proc_pidfdinfo(program, number, ABOUT_IT, about, ABOUT) == ABOUT:
                writes, file = bool(struct.unpack_from("=I", about)[0] & TO_WRITE), (struct.unpack_from("=I", about, 24)[0], struct.unpack_from("=Q", about, 32)[0])
                if writes or program != this:  # what dawqol only reads, to send it, say, can go all the same
                    found[file] = writes or found.get(file, False)
    return found


def known_as(folder: str) -> Tuple[str, int]:
    """What tells a folder from all others. A Mac's drive can have both "Kicks" and "kicks", with songs in both of them. Their numbers say that
    they're two."""
    try:
        return system.key(folder), os.stat(folder).st_ino if system.MAC else 0
    except OSError:
        return system.key(folder), 0


NOTHING_THERE = (errno.ENOENT, errno.ENOTDIR, errno.ENAMETOOLONG, errno.ELOOP)


def is_shut(path: str) -> bool:
    """Whether a Mac doesn't say what's there, or whether anything is: nobody allowed it, the folder that it's in is only in a cloud, or the drive
    doesn't answer. That's another thing than nothing being there."""
    if system.MAC:
        try:
            os.stat(path)
        except OSError as error:
            return error.errno not in NOTHING_THERE
        except ValueError:  # no path at all
            pass
    return False


ITS_NAME, CAME_HERE, ITS_DRIVE = (0x1, 0), (0x10000000, 0), (0, 0x80040000)  # ATTR_CMN_NAME, ATTR_CMN_ADDEDTIME, and ATTR_VOL_UUID with the ATTR_VOL_INFO that has to come with it
ITSELF = 1  # FSOPT_NOFOLLOW: a link, and not what it leads to


@lru_cache(maxsize=None)
def _library():
    """Two functions that every Mac has, and Python has no names for. They're asked about each file that looks old, and there can be 400,000 of those:
    looking for them anew each time would take longer than all the answers."""
    import ctypes

    library = ctypes.CDLL(None, use_errno=True)
    library.getattrlist.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_ulong]
    library.getxattr.restype = ctypes.c_ssize_t
    library.getxattr.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_int]
    return library


def note_of(path: str, name: str) -> bytes:
    """The same as system.note_of(), for thousands of files."""
    if not system.MAC:
        return b""
    import ctypes

    try:
        room = ctypes.create_string_buffer(4096)
        length = _library().getxattr(os.fsencode(path), name.encode(), room, len(room), 0, 0)
        return room.raw[:max(0, length)]
    except (OSError, AttributeError, ValueError) as error:
        say_once(f"This Mac doesn't show the notes beside its files ({type(error).__name__})")
        return b""


def told(path: str, what: Tuple[int, int]) -> bytes:
    """What a Mac's drive knows about a file or about itself beside what everybody asks for (getattrlist). Nothing when it doesn't know it."""
    if not system.MAC:
        return b""
    import ctypes

    try:
        asked, answer = struct.pack("=HHIIIII", 5, 0, *what, 0, 0, 0), ctypes.create_string_buffer(2048)  # struct attrlist, for five groups of these
        if _library().getattrlist(os.fsencode(path), asked, answer, len(answer), ITSELF):
            return b""
        return answer.raw[4:struct.unpack_from("=I", answer)[0]]  # its length comes first, and counts itself
    except (OSError, AttributeError, ValueError, struct.error) as error:
        say_once(f"This Mac doesn't say more about its files ({type(error).__name__})")
        return b""


# ---------- Reading ----------

def read_at(file: BinaryIO, at: int, length: int) -> bytes:
    file.seek(at)
    return file.read(length)


def nothing_in(file: BinaryIO, size: int, on: Callable[[], None]) -> bool:
    """What's left of a file after a crash, on a dying drive or on a card that was erased: the right size, and one and the same
    byte all along."""
    filler = read_at(file, 0, 1)
    if filler not in (b"\0", b"\xff") or any(read_at(file, at, 4096).strip(filler) for at in (0, size // 2, max(0, size - 4096))):
        return False
    file.seek(0)
    while True:
        piece = file.read(PIECE)
        if not piece:
            return True
        if piece.count(filler) != len(piece):
            return False
        on()


# ---------- Is it broken? ----------

def share(missing: int, whole: int) -> str:
    part = 100 * missing / whole if whole > 0 else 0
    return f"{min(99, round(part))}%" if part >= 1 else "less than 1%"


def cut(missing: int, whole: int) -> Verdict:
    return ("damaged", f"It ends too early: {share(missing, whole)} of it is missing.")


# Only what surely holds nothing for anybody is "broken": those are picked by themselves. Everything else is "damaged" at most
SILENT = ("broken", "There’s no sound in it.")
HARD_TO_FIND = ("damaged", "A part of its beginning is damaged, so most programs can’t find its sound.")
UNREADABLE = ("damaged", "Its beginning is damaged, or it’s another kind of file than its name says.")
A_TEXT = ("broken", "It’s only a text, or the page of a website that didn’t give out the file.")


def looks_like(head: bytes) -> bool:
    """Whether it's a good beginning of any kind. An MP3 that's called .wav plays in most programs, so it isn't broken."""
    return (head[:4] in (b"RIFF", b"RIFX", b"RF64", b"BW64", b"riff", b"FORM", b"fLaC", b"OggS", b"MThd", b"FLhd", b"PK\3\4", b"Rar!", b"wvPk", b"MAC ", b"%PDF", b"caff", b".snd",
                         b"\x1aE\xdf\xa3", b"\x30\x26\xb2\x75", b"\xab\x1eVx")  # the last one is a set of Live before 8.2
            or head[:3] == b"ID3" or head[4:8] == b"ftyp" or mp3_frame(head[:4]) > 0 or is_aac(head) or head[:2] in (b"\xff\xd8", b"\x1f\x8b", b"BM")
            or head[:6] in (b"GIF87a", b"GIF89a", b"\x89PNG\r\n", b"7z\xbc\xaf\x27\x1c"))


def is_aac(head: bytes) -> bool:
    return len(head) > 1 and head[0] == 0xFF and head[1] & 0xF6 == 0xF0


def endless(length: int) -> bool:
    """What programs write as a length that can't know it yet and can't go back to the beginning later."""
    return length >= 2 ** 32 - 4096 or min(abs(length - 2 ** 31), abs(length - 0x7F000000)) <= 4096


def check_wave(file: BinaryIO, size: int, on: Callable[[], None]) -> Verdict:
    head = read_at(file, 0, 12)
    if not head.strip(b"\0"):  # recorders fill that in when somebody presses stop
        return ("damaged", "Its beginning is missing, probably because a recording broke off. The sound is still there, and an audio editor can import it as raw data.")
    if head[:4] not in (b"RIFF", b"RIFX", b"RF64", b"BW64") or head[8:12] != b"WAVE":
        return UNREADABLE
    order, at, form, big = ">" if head[:4] == b"RIFX" else "<", 12, False, None
    for _ in range(10_000):
        part = read_at(file, at, 8)
        if len(part) < 8:  # nothing said where the sound is. A program may still find it
            return HARD_TO_FIND if b"data" in read_at(file, 12, PIECE) else SILENT
        name, length = part[:4], struct.unpack(order + "I", part[4:])[0]
        if name == b"ds64":
            more = read_at(file, at + 8, 16)
            big = struct.unpack("<Q", more[8:16])[0] if len(more) == 16 else None
        elif name == b"fmt ":
            form = True
        elif name == b"data":
            there = size - at - 8
            if endless(length):  # or longer than 4 GB
                length = big if big is not None and length == 0xFFFFFFFF else there
            if there <= 0 or length == 0 and there < 4096:
                return SILENT
            if not form:
                return ("damaged", "It doesn’t say what kind of sound it holds.")
            if length == 0:
                return ("damaged", "The recording was never finished, probably a crash. Its sound is still there, and an audio editor may save it.")
            if length - there > max(4096, length // 100):
                return cut(length - there, length)
            return None
        at = after(file, at, length)
    return None


PART = re.compile(rb"[A-Za-z0-9 ]{4}")


def after(file: BinaryIO, at: int, length: int) -> int:
    """Where the next part of a WAV or an AIFF begins. After an odd length there's one more byte, but some programs forget it."""
    end = at + 8 + length
    return end + (length % 2 and not (PART.fullmatch(read_at(file, end, 4)) and not PART.fullmatch(read_at(file, end + 1, 4))))


def check_aiff(file: BinaryIO, size: int, on: Callable[[], None]) -> Verdict:
    head = read_at(file, 0, 12)
    if head[:4] != b"FORM" or head[8:12] not in (b"AIFF", b"AIFC"):
        return UNREADABLE
    at = 12
    for _ in range(10_000):
        part = read_at(file, at, 8)
        if len(part) < 8:
            return HARD_TO_FIND if b"SSND" in read_at(file, 12, PIECE) else SILENT
        length = struct.unpack(">I", part[4:])[0]
        if part[:4] == b"SSND":
            there = size - at - 8
            if there <= 8:
                return SILENT
            return cut(length - there, length) if not endless(length) and length - there > max(4096, length // 100) else None
        at = after(file, at, length)
    return None


BITRATES = {(1, 1): (32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448), (1, 2): (32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384),
            (1, 3): (32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320), (2, 1): (32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256),
            (2, 2): (8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)}
BITRATES[2, 3] = BITRATES[2, 2]


def mp3_frame(head: bytes) -> int:
    """How long the piece of an MP3 is that begins here. 0: none does."""
    if len(head) < 4 or head[0] != 0xFF or head[1] & 0xE0 != 0xE0:
        return 0
    version, layer, rate, speed = head[1] >> 3 & 3, 4 - (head[1] >> 1 & 3), head[2] >> 4, head[2] >> 2 & 3
    if version == 1 or layer == 4 or rate in (0, 15) or speed == 3:
        return 0
    bits = BITRATES[1 if version == 3 else 2, layer][rate - 1] * 1000
    hertz = (44100, 48000, 32000)[speed] // {3: 1, 2: 2, 0: 4}[version]
    padding = head[2] >> 1 & 1
    if layer == 1:
        return (12 * bits // hertz + padding) * 4
    return (72 if layer == 3 and version != 3 else 144) * bits // hertz + padding


SYNC = re.compile(rb"\xff[\xe2-\xe7\xf2-\xf7\xfa-\xff][^\xf0-\xff]", re.S)


def starts(piece: bytes, begin: int, at: int, size: int) -> bool:
    """Whether the sound begins here: one piece of it follows the other. Those without a bitrate don't say how long they are."""
    head = piece[begin:begin + 4]
    length = mp3_frame(head)
    if length:
        return at + begin + length >= size - 200 or mp3_frame(piece[begin + length:begin + length + 4]) > 0
    return len(head) == 4 and head[2] < 16 and head[2] >> 2 & 3 != 3 and piece.find(head[:3], begin + 24, begin + 3000) >= 0


def check_mp3(file: BinaryIO, size: int, on: Callable[[], None]) -> Verdict:
    at = 0
    for _ in range(20):
        head = read_at(file, at, 10)
        if head[:3] != b"ID3" or len(head) < 10:
            break
        at += 10 + sum((byte & 0x7F) << shift for byte, shift in zip(head[6:10], (21, 14, 7, 0)))
    if at >= size:
        return ("broken", "Only its title and cover are left, the sound is missing.")
    head = read_at(file, at, 64)
    if looks_like(head) and not mp3_frame(head[:4]):
        return None  # another kind of sound that's called .mp3
    for at in range(at, min(size, at + 32 * PIECE), PIECE - 4096):  # a cover can be big, and some programs note its size wrong
        on()
        piece = read_at(file, at, PIECE)
        begin = next((match.start() for match in SYNC.finditer(piece) if starts(piece, match.start(), at, size)), -1)
        if begin >= 0:
            break
    else:
        return UNREADABLE
    for name in (b"Xing", b"Info"):  # the encoder's note about how long the whole song is
        mark = piece.find(name, begin, begin + 200)
        if mark >= 0 and len(piece) >= mark + 16:
            flags = struct.unpack(">I", piece[mark + 4:mark + 8])[0]
            if flags & 2:
                whole = struct.unpack(">I", piece[mark + 8 + 4 * (flags & 1):][:4])[0]
                missing = whole - (size - at - begin)
                if whole and missing > max(4096, whole // 100):
                    return cut(missing, whole)
    return empty_end(file, size)


def empty_end(file: BinaryIO, size: int) -> Verdict:
    """Downloads that never finished often have their full length and nothing in the rest. Only for kinds that pack their
    sound: in a WAV this is silence."""
    if size > 4 * 65536 and not read_at(file, size - 65536, 65536).strip(b"\0"):
        return ("damaged", "Its end is empty, as after a download that never finished.")
    return None


def check_flac(file: BinaryIO, size: int, on: Callable[[], None]) -> Verdict:
    at = 0
    head = read_at(file, 0, 10)
    if head[:3] == b"ID3" and len(head) == 10:
        at = 10 + sum((byte & 0x7F) << shift for byte, shift in zip(head[6:10], (21, 14, 7, 0)))
    if read_at(file, at, 4) != b"fLaC":
        return UNREADABLE
    at += 4
    for _ in range(1000):
        part = read_at(file, at, 4)
        if len(part) < 4:
            return SILENT
        at += 4 + int.from_bytes(part[1:], "big")
        if part[0] & 0x80:
            break
    return SILENT if at >= size else empty_end(file, size)


def check_ogg(file: BinaryIO, size: int, on: Callable[[], None]) -> Verdict:
    if read_at(file, 0, 4) != b"OggS":
        return UNREADABLE
    tail_at = max(0, size - 70_000)  # a page is 65 KB at most
    tail = read_at(file, tail_at, 70_000)
    last = tail.rfind(b"OggS")
    if last < 0:
        return empty_end(file, size) or ("damaged", "Its end is damaged.")
    count = tail[last + 26] if len(tail) > last + 26 else 256
    parts = tail[last + 27:last + 27 + count]  # none in the last page is fine: it only says that this was all
    return ("damaged", "It ends too early.") if len(parts) < count or last + 27 + count + sum(parts) > len(tail) else None


def check_mp4(file: BinaryIO, size: int, on: Callable[[], None]) -> Verdict:
    if read_at(file, 4, 4) != b"ftyp":
        return UNREADABLE
    at, names = 0, set()
    while at < size and len(names) < 1000:
        part = read_at(file, at, 16)
        if len(part) < 8:
            break
        length, name = struct.unpack(">I", part[:4])[0], part[4:8]
        if length == 1 and len(part) == 16:
            length = struct.unpack(">Q", part[8:])[0]
        length = length or size - at
        if length < 8:
            break
        names.add(name)
        if name in (b"mdat", b"moov") and at + length - size > (max(4096, length // 100) if name == b"mdat" else 0):
            return cut(at + length - size, length)
        at += length
    if b"moov" in names or b"moof" in names:
        return None
    return ("damaged" if b"mdat" in names else "broken", "The part that says how to play it is missing, as after a recording or a download that broke off.")


def check_midi(file: BinaryIO, size: int, on: Callable[[], None]) -> Verdict:
    head = read_at(file, 0, 14)
    if head[:4] != b"MThd" or len(head) < 14:
        return UNREADABLE
    at, tracks = 8 + struct.unpack(">I", head[4:8])[0], struct.unpack(">H", head[10:12])[0]
    for number in range(tracks):
        part = read_at(file, at, 8)
        if len(part) < 8:
            missing = tracks - number
            return ("damaged", f"{missing} of its {tracks} tracks {'is' if missing == 1 else 'are'} missing.") if number else ("broken", "There are no notes in it.")
        at += 8 + struct.unpack(">I", part[4:])[0]
    return ("damaged", "It ends too early.") if at > size + 16 else None


def check_flp(file: BinaryIO, size: int, on: Callable[[], None]) -> Verdict:
    head = read_at(file, 0, 22)
    if head[:4] != b"FLhd" or len(head) < 22 or head[14:18] != b"FLdt":
        return UNREADABLE
    length = struct.unpack("<I", head[18:22])[0]
    return cut(22 + length - size, 22 + length) if 22 + length > size else None


def check_packed(file: BinaryIO, size: int, on: Callable[[], None]) -> Verdict:
    """Live's sets and presets are XML, packed with gzip."""
    head = read_at(file, 0, 64)
    if head.lstrip()[:5] == b"<?xml":
        return None
    if head[:2] != b"\x1f\x8b":
        return UNREADABLE
    try:
        for _ in unpacked(file, on):
            pass
    except (zlib.error, EOFError):
        return ("damaged", "It ends too early, or a part of it is damaged, so Live can’t open it.")
    return None


def check_zip(file: BinaryIO, size: int, on: Callable[[], None]) -> Verdict:
    tail = read_at(file, max(0, size - 65_557), 65_557)
    end = tail.rfind(b"PK\5\6")
    if end >= 0 and tail[end + 4:end + 6] != b"\0\0":
        return None  # the last one of several parts. They only make sense together
    try:
        with zipfile.ZipFile(file) as archive:
            items = archive.infolist()
            if sum(item.file_size for item in items) > MOST_UNPACKED:
                return None
            for item in items:
                if item.flag_bits & 1 or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                    continue  # it wants a password, or it's packed in a way that Python can only undo as a whole, in memory
                try:
                    with archive.open(item) as inner:
                        while inner.read(PIECE):
                            on()
                except (zipfile.BadZipFile, zlib.error, EOFError) as error:
                    # Only Python minds a name that's written in two ways, and that old Macs count wrong beyond 4 GB
                    if "differ" in str(error) or "magic" in str(error) and size > 2 ** 32:
                        continue
                    return ("damaged", f"“{item.filename.rpartition('/')[2][:80]}” in it is damaged, and maybe other files too.")
                except (NotImplementedError, RuntimeError, ValueError):
                    continue
    except zipfile.BadZipFile:
        if read_at(file, 0, 4) != b"PK\3\4":
            return UNREADABLE
        return ("damaged", f"Its end is missing, probably because the download never finished. A program like {'The Unarchiver' if system.MAC else '7-Zip or WinRAR'} may still get a part of it out.")
    except (NotImplementedError, ValueError, struct.error):
        pass
    return None


def check_rar(file: BinaryIO, size: int, on: Callable[[], None]) -> Verdict:
    return empty_end(file, size) if read_at(file, 0, 6) == b"Rar!\x1a\x07" else UNREADABLE


def check_7z(file: BinaryIO, size: int, on: Callable[[], None]) -> Verdict:
    head = read_at(file, 0, 32)
    if head[:6] != b"7z\xbc\xaf\x27\x1c" or len(head) < 32:
        return UNREADABLE
    at, length, sum_of_it = struct.unpack("<QQI", head[12:32])  # of the list of what's in it, which comes last
    if 32 + at + length <= size and (length > 64 * PIECE or zlib.crc32(read_at(file, 32 + at, length)) == sum_of_it):
        return None
    return ("damaged", "Its end is missing, probably because the download never finished, so it can’t be opened.")


def check_png(file: BinaryIO, size: int, on: Callable[[], None]) -> Verdict:
    if read_at(file, 0, 8) != b"\x89PNG\r\n\x1a\n":
        return UNREADABLE
    at = 8
    for _ in range(100_000):
        part = read_at(file, at, 8)
        if part[4:] == b"IEND":
            return None
        at += 12 + struct.unpack(">I", part[:4])[0] if len(part) == 8 else 0
        if len(part) < 8:
            return ("damaged", "It ends too early.")
    return None


def check_jpeg(file: BinaryIO, size: int, on: Callable[[], None]) -> Verdict:
    if read_at(file, 0, 2) != b"\xff\xd8":
        return UNREADABLE
    for at in range(size, 0, -PIECE):  # phones put a film behind the picture
        on()
        if b"\xff\xd9" in read_at(file, max(0, at - PIECE - 1), PIECE + 1):
            return None
    return ("damaged", "It ends too early.")


CHECKS = {"wav": check_wave, "aif": check_aiff, "aiff": check_aiff, "mp3": check_mp3, "flac": check_flac, "ogg": check_ogg, "oga": check_ogg, "opus": check_ogg,
          "m4a": check_mp4, "mid": check_midi, "midi": check_midi, "flp": check_flp, "fst": check_flp, "als": check_packed, "adg": check_packed,
          "zip": check_zip, "rar": check_rar, "7z": check_7z, "png": check_png, "jpg": check_jpeg, "jpeg": check_jpeg}
KNOWN = {*CHECKS, "aac", "wma", "alp", "logicx", "nki", "webp", "gif", "bmp", "pdf"}  # for the rest of these only: is there anything in it?
UNFINISHED = {"part", "crdownload", "partial", "opdownload", "crswap", "dawqol-part"}  # what browsers leave of a download
PAUSED = {"!ut", "!qb", "bc!", "fdmdownload"}  # and other programs, which may still go on with it weeks later


HALF = re.compile("[\ud800-\udfff\ufffd]+")  # of an emoji, where a program cut a long name off. Songs often have the last one of these for it


def alike(text: str) -> str:
    """Names that Windows and Macs would call the same: "É" can be one letter or two, big or small."""
    return text.casefold() if text.isascii() else HALF.sub("\ufffd", unicodedata.normalize("NFC", text).casefold())


def ending(name: str) -> str:
    return name.rpartition(".")[2].lower() if "." in name else ""


def check(file: BinaryIO, name: str, size: int, on: Callable[[], None] = go_on) -> Verdict:
    """What's wrong with a file, or None. An OSError means it couldn't be read, which is no proof of anything."""
    end = ending(name)
    if name.startswith("._"):  # a Mac puts one beside each file on other drives and into archives
        return ("broken", "A leftover from a Mac. There’s nothing in it for you.") if size < PIECE and read_at(file, 0, 4) == b"\0\5\x16\7" else None
    if end in UNFINISHED:
        return ("broken", "A download that never finished.")
    if end in PAUSED:
        return ("damaged", "A download that isn’t finished. Its program may still go on with it.")
    if end == "asd":  # only those are asked about whose sound is gone, see search.py
        return ("broken", "Ableton Live’s notes about a sound that isn’t there any more.")
    if end not in KNOWN:
        return None
    if not size:
        return ("broken", "It’s empty.")
    if nothing_in(file, size, on):
        return ("broken", "It has a size, but there’s nothing in it. That happens when a computer or a drive fails while writing.")
    if end not in CHECKS:
        return None
    verdict, head = CHECKS[end](file, size, on), read_at(file, 0, 512)
    if verdict and is_text(head):
        return A_TEXT
    return None if verdict is UNREADABLE and looks_like(head) and not fits(end, head) else verdict


def is_text(head: bytes) -> bool:
    """Letters and nothing else. The last one may be cut in half."""
    try:
        head.decode("utf-8")
    except UnicodeDecodeError as error:
        if error.start < len(head) - 3:
            return False
    return not re.search(rb"[\x00-\x08\x0e-\x1f]", head)


def fits(end: str, head: bytes) -> bool:
    """Whether a beginning belongs to what a file is called."""
    return {"wav": head[:4] in (b"RIFF", b"RIFX", b"RF64", b"BW64"), "aif": head[:4] == b"FORM", "aiff": head[:4] == b"FORM", "mp3": head[:3] == b"ID3"}.get(end, False)


# ---------- What a project uses ----------

def unpacked(file: BinaryIO, on: Callable[[], None] = go_on, most: int = 0) -> Iterator[bytes]:
    """What's in a gzip file, piece by piece. EOFError when its end is missing."""
    file.seek(0)
    machine, total = zlib.decompressobj(31), 0
    while True:
        piece = file.read(256 * 1024)
        if not piece:
            break
        while piece:
            out = machine.decompress(piece, 4 * PIECE)
            total += len(out)
            if most and total > most:
                raise OverflowError
            yield out
            on()
            piece = machine.unconsumed_tail
            if machine.eof:
                rest = machine.unused_data
                if rest[:2] != b"\x1f\x8b":  # what comes after the end doesn't count
                    return
                machine = zlib.decompressobj(31)
                piece = rest
    if not machine.eof:
        raise EOFError


ENDS = ("wav", "mp3", "flac", "ogg", "oga", "opus", "aif", "aiff", "m4a", "aac", "wma", "wv", "mid", "midi", "rex", "rx2", "ds", "sf2", "sfz", "nki", "fst", "adg", "adv",
        "png", "jpg", "jpeg", "bmp", "webp", "gif")
_ENDS = [end.encode() for end in sorted(ENDS, key=len, reverse=True)]
# In UTF-16, as FL writes its text, there's a zero after each letter. What comes next doesn't matter: right after the name FL's Slicer
# writes how many slices there are, and 50 of them look like a "2"
NAMED = re.compile(rb"\.(?:" + b"|".join(_ENDS) + rb"|\0(?:" + b"|".join(b"".join(bytes([each, 0]) for each in end) for end in _ENDS) + b"))", re.I)
# What a plugin keeps, like the sound that's in a sampler, Live writes as digits (2E776176 is ".wav") and Reaper as base64, in short lines
CODED = re.compile(b"2E(?:00)?(?:" + b"|".join(b"(?:00)?".join(b"(?:%02X|%02X)" % (each, ord(chr(each).upper())) for each in end) for end in _ENDS) + b")")
DIGITS = b"0123456789ABCDEF"
AFTER = re.compile(rb"(?:[0-9A-F]{2}){0,4}")
LINE = re.compile(rb"\s*([A-Za-z0-9+/]{4,}={0,2})\s*")
BEFORE = re.compile(r'[\x00-\x1f"<>|*?]')  # what can't be in a name
CLEAR = set('"<>')  # what's around one in a text
TOPS = re.compile(r"/(Users|Volumes|Applications|Library|System|private|var|tmp|opt|usr|home)/|%FLStudio\w+%[\\/]")  # where paths on a Mac begin
OPENS = ('="', 'FILE "')  # where a name begins for sure, in XML and in Reaper's songs
UP_TO_IT = re.compile(r"(?:.*[\x00-\x1f])?", re.S)  # all before the piece of text that's the last one
XML = re.compile(r'="|</|/>')
OLD_LETTERS = ["mbcs"] if sys.platform == "win32" else ["mac-roman", "cp1252", "cp1250", "cp1251"] if system.MAC else []  # a Mac can't tell which Windows an old project is from
ADDRESS = re.compile(r"^.*file:(//(localhost)?)?", re.I)  # file:///C:/Music/kick.wav
LONGEST = 1200  # bytes of a path
SOME = 512 * 1024  # is read at once: everything else in the loader waits while a text is searched


def named_in(data: bytes) -> Set[str]:
    """Everything in a piece of a file that looks like the path or the name of a sound."""
    found = set()
    for match in NAMED.finditer(data):
        begin, end = match.span()
        if data[begin + 1] == 0:
            texts = [data[max(begin - LONGEST, begin % 2):end].decode("utf-16-le", "replace")]
        else:
            piece = data[max(0, begin - LONGEST):end]
            piece = piece[max(piece.rfind(b"\0"), piece.rfind(b"\n")) + 1:]
            try:
                texts = [piece.decode("utf-8")]
            except UnicodeDecodeError:  # an old project, in the letters of the computer it was made on
                texts = [piece.decode(letters, "replace") for letters in ("utf-8", "latin-1", *OLD_LETTERS)]
        for text in texts:
            first = max((each.end() for each in BEFORE.finditer(text)), default=0)
            starts = {first, max(first, text.rfind("\ufffd") + 1)}  # that's what no text is, like numbers right before a name, or HALF an emoji in it
            if system.MAC and text[first - 1:first] > "\x1f" and not text.endswith(OPENS, 0, first):  # 'Where?.wav' and 'Kick 12".wav' are good names there. So one can begin before that
                line = UP_TO_IT.match(text).end()
                starts.add(max(line, *(text.rfind(each) + 1 for each in CLEAR)))
                if not XML.search(text, line):  # which writes a " in a name as "&quot;"
                    top = TOPS.search(text, line)
                    starts |= {line, top.start() if top else line, *(text.rfind(each) + 2 for each in (" '", " `") if text.rfind(each) >= line)}  # what Reaper takes around a name with a " in it
            for start in starts:
                clear = text[start - 1:start] in CLEAR  # where it begins
                snippet = ADDRESS.sub("", text[start:])
                drives = [each.start() for each in re.finditer(r"[A-Za-z]:[\\/]", snippet)]
                if system.MAC and not drives:  # "/Users/" is as good as a drive. Up to four letters before it are none of the path, see below
                    top = TOPS.search(snippet)
                    drives = [top.start()] if top and top.start() < 5 else []
                snippet = snippet[drives[-1]:] if drives else snippet
                found.add(snippet)
                if "&" in snippet:  # in XML that's how some letters are written
                    found.add(html.unescape(snippet))
                if "=" in snippet:  # sample=kick.wav
                    found.add(snippet.rpartition("=")[2])
                if system.MAC and ":" in snippet and not drives:  # "Macintosh HD:Users:somebody:Music:kick.wav", as Macs wrote it long ago
                    found.add(snippet.rpartition(":")[2])
                if not drives and not clear:  # FL writes how long a name is right before it, and how its sample loops. That looks like up to four more letters
                    found.update(snippet[at:] for at in range(1, 5))
    return found


def decoded(piece: bytes) -> Iterator[bytes]:
    """The parts of a Live set's digits that end with the name of a sound."""
    piece = piece.translate(None, b" \t\r\n")
    for match in CODED.finditer(piece):
        at, end = match.span()
        before = piece[max(0, at - 2 * LONGEST):at]
        count = len(before) - len(before.rstrip(DIGITS))
        yield bytes.fromhex((piece[at - count // 2 * 2:end] + AFTER.match(piece, end).group()).decode("ascii"))


def unfolded(file: BinaryIO) -> Iterator[bytes]:
    """What's written in a Reaper project's lines of base64."""
    file.seek(0)
    whole: List[bytes] = []
    for line in file:
        match = LINE.fullmatch(line)
        if match and len(match.group(1)) % 4 == 0:
            whole.append(binascii.a2b_base64(match.group(1)))
        elif whole:
            yield b"".join(whole) + b"\0"
            whole = []
        if len(whole) > 4000:
            yield b"".join(whole)
            whole = []


def pieces_of(file: BinaryIO) -> Iterator[bytes]:
    """What there is to read in a project: some are packed, like Live's with gzip and Studio One's as a ZIP."""
    head, most = read_at(file, 0, 4), 4 * MOST_PROJECT
    if head[:2] == b"\x1f\x8b":
        yield from unpacked(file, most=most)
    elif head == b"PK\3\4":
        with zipfile.ZipFile(file) as archive:
            for item in archive.infolist():
                if ending(item.filename) in ENDS:  # a recording, not what names one
                    continue
                with archive.open(item) as inner:
                    for piece in iter(lambda: inner.read(SOME), b""):
                        most -= len(piece)
                        if most < 0:
                            raise OverflowError
                        yield piece
    else:
        file.seek(0)
        yield from iter(lambda: file.read(SOME), b"")
        if head in (b"<REA", b"<TRA"):
            yield from unfolded(file)


SAMPLERS = tuple(name.encode(letters) for name in ("Kontakt", "Battery 4", "Maschine") for letters in ("ascii", "utf-16-le"))  # what they keep in a song is packed


def uses(file: BinaryIO, size: int, on: Callable[[], None] = go_on, found: Optional[Set[str]] = None) -> Set[str]:
    """The samples that a project or an instrument names. OverflowError when it's too big to say. It doesn't need to know each
    program's format: they all write paths as plain text, once they're unpacked. found: where they go. When it's damaged, those from
    before the damage are in there. "?" is one of them when it has a sampler that nobody else can look into."""
    if size > MOST_PROJECT:
        raise OverflowError
    found, rest = set() if found is None else found, b""
    for piece in pieces_of(file):
        piece = rest + piece
        found |= named_in(piece)
        for state in decoded(piece):
            found |= named_in(state)
        if any(name in piece for name in SAMPLERS):
            found.add("?")
        rest = piece[-4 * LONGEST:]  # a name can begin in one piece and end in the next
        on()
    return found


A_SONG = re.compile(r"\.(flp|als|alp|logicx|band|cpr|npr|ptx|ptf|rpp(-bak)?|song|bwproject|dawproject|reason|rns|cwp|sesx|mmpz?|mxprj|mprj|xpj" + ("|logic|lso|concert" if system.MAC else "") + r")(/|$)", re.I)


def uses_in_zip(file: BinaryIO, ends: Container[str], on: Callable[[], None] = go_on) -> Set[str]:
    """The samples that the songs in a ZIP name, which are the files with one of these endings. What's in there with them isn't needed from
    anywhere else."""
    found: Set[str] = set()
    with zipfile.ZipFile(file) as archive:
        items = archive.infolist()
        for item in items:
            if ending(item.filename) in ends:
                try:
                    uses(io.BytesIO(archive.read(item) if item.file_size <= MOST_PROJECT else b""), item.file_size, on, found)
                except (OverflowError, EOFError, RuntimeError, zlib.error, zipfile.BadZipFile):  # too big, damaged, or it wants a password. The others may be fine
                    continue
    there = {alike(re.split(r"[\\/]", item.filename)[-1]) for item in items}
    return {name for name in found if alike(re.split(r"[\\/]", name)[-1]) not in there}


def holds_a_song(file: BinaryIO) -> bool:
    """Whether a ZIP has a project in it. FL and many people keep finished songs like that."""
    with zipfile.ZipFile(file) as archive:
        return any(map(A_SONG.search, archive.namelist()))
