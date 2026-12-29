"""The File manager: the folders that somebody lets dawqol look after on this computer.

The page (/app/manager) asks over the live connection, and this does it: it watches the folders, says what's in them,
moves, renames and deletes, makes new ones, takes files to Send, and takes in what somebody drops on the page. The
messages are listed in api/live.py.

dawqol.com never keeps a file unless it's sent to somebody. What the Metadata page and the Kit creator read and save in these
folders only passes through it (site/manager/far.js). And it can't name a place on this computer either. It only knows
the locations that were picked in the window this computer showed (pick), by their number, and what's inside them, and the songs
that the Downloader saved, by theirs (_song). Every place is checked against its location here (_place), so what comes from the site can't reach anything else. Nothing is ever
overwritten, and deleting means the Recycle Bin, or the Trash on a Mac. What comes in from the page is never a program, and projects, packs and
texts from there only open by hand: with somebody's login alone, nobody can bring a file here and have it opened too.

What a Mac does in another way is in system.py, or it's said where it comes up here. Names are the biggest part of that: they can have nearly
every letter there, "é" can be one or two, and a folder can be a song of Logic. macOS also asks the person before a program looks into some
folders, and waits for the answer.

The locations and their tags stay on this computer, in folders.json, apart for each dawqol account. What's still on its way
to Send is noted in sending.json, so that it goes on when the loader starts again.
"""

from __future__ import annotations

import base64
import ctypes
import errno
import filecmp
import io
import json
import logging
import os
import queue
import re
import secrets
import shutil
import stat
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from . import system
from .bin import StaysInBin, bin_it, bin_of, put_back
from .checks import open_quietly
from .config import SITE, data_dir, put_on_disk
from .lengths import length_of
from .system import BIN, BUNDLES, MAC, SYSTEM, NoProgram, drive_of, is_bundle, only_in_cloud

log = logging.getLogger(__name__)

KINDS = {
    "audio": {"wav", "mp3", "flac", "ogg", "oga", "opus", "aif", "aiff", "m4a", "aac", "wma"},
    "midi": {"mid", "midi"},
    "project": {"flp", "als", "alp", "adg", "fst", "nki", "logicx"},
    "pack": {"zip", "rar", "7z"},
    "picture": {"png", "jpg", "jpeg", "webp", "gif", "bmp"},
    "text": {"txt", "pdf"},
}
KIND_OF = {end: kind for kind, ends in KINDS.items() for end in ends}
PRESETS = {"adv", "agr", "asd", "exs", "fsc", "fxb", "fxp", "h2p", "nfo", "nicnt", "nkc", "nkm", "nkr", "nksf", "nkx", "nmsv", "rex", "rx2", "serumpreset",
           "sf2", "sfz", "syx", "vital", "vstpreset"}
TAKEN = {*KIND_OF, *PRESETS}  # what comes in from the page. Nothing that runs. site/manager/words.js has the same ones
CAREFUL = {"project", "pack", "text"}  # kinds that don't open from the page when they came in from there
WATCHED = 75  # seconds that a page's "watch" lasts. It asks again every 30
FAST, SLOW = 2.0, 60.0  # seconds between looks while a page is open, and while none is
SHARE = 15  # a look at the folders may take a fifteenth of the time, however many files there are
ASKING = 2.0  # seconds that a look may wait for what only a cloud knows about a location (look_into)
WHOLE_AFTER = 10.0  # seconds that a new audio file stays the same before it counts as a render, where nobody can tell whether a program writes it
HELD_OPEN = 60.0  # seconds after which it counts even though a program keeps it open: a DAW that plays what it rendered
MANY = 4  # new audio files in one location at one look (a song as WAV, MP3, OGG and FLAC at once): more are a pack that was downloaded or a song's stems, no renders
FETCHES = 2  # IOPOL_MATERIALIZE_DATALESS_FILES_ON, see _run
MOST_LOCATIONS, MOST_FILES, MOST_DEEP = 12, 50_000, 16
SONGS = 0  # the number of a location that's none: the songs that the Downloader saved. The others' numbers are times
MOST_TAGS, MOST_TAG = 8, 24
MOST_FOLDERS = 600  # that the page hears about
MOST_BYTES = 90_000  # of a list in one message. The server takes 256 KB
MOST_UNDO = 20
MOST_JOBS = 12  # that stay on the list
CHUNK = 4 * 1024 ** 2  # MOST_CHUNK in api/sends.py
MOST_NFO = 64 * 1024  # bytes of a kit's .nfo, which are a few lines
MOST_IN = 1024 ** 3  # bytes of a file that comes in from the page
MOST_PIECE = 128 * 1024  # bytes of a file in one answer. In base64 that's a third more
MOST_FRESH = 128 * 1024 ** 2  # new bytes that wait for their "save", all of them together
CHANGED = {*KINDS["audio"], "mp1", "mp2", "mp4", "m4b", "m4r", "bwf", "aifc", *KINDS["picture"], "nfo", "txt"}  # what pages can change or make. Up to 0.13.1 without the seven after "audio": savesTags in site/manager/words.js
SHORTCUT = re.compile(rb"\[InternetShortcut\]\r\nURL=https?://[\x21-\x7e]+\r\n")  # a kit's link to somebody's website. Nothing else in it, or it could do more
KEEP_FREE = 1024 ** 3  # bytes that such a file leaves free on its drive
MOST_COMING = 60  # such files at once
GIVE_UP = 300  # seconds without a part of one, and it isn't coming any more
PART = ".dawqol-part"
LEFT_OVER = re.compile("[0-9a-f]{16}" + re.escape(PART))  # what carry() calls a copy until it's whole, and _expect() a file from the page
A_DAY = 86400
ON_ITS_WAY = ("waiting", "packing", "sending")  # the steps of a send that isn't over
WAIT = 45  # seconds that the page waits for an answer, when it doesn't say how long
A_WHILE = 1.0  # seconds that a list of lengths may take in one go
A_MOMENT = 10  # seconds after a file was saved in which the next one of the same kit can come
TOO_LONG = 1023 if MAC else 259  # letters in a path. More only works on computers where somebody switched that on, and never in the Recycle Bin. A Mac counts bytes
TOO_DEEP = f"Its path is too long for {'a Mac' if MAC else 'Windows'}. Give one of the folders it’s in a shorter name, or move it further up."
AWAY = "“{}” can’t be reached. Is its drive connected?"
ONLINE = system.CLOUD  # how Windows marks files that are only in OneDrive or another cloud. only_in_cloud() knows a Mac's mark too
JUNK = {"desktop.ini", "thumbs.db", ".ds_store", *(("icon\r", ".localized") if MAC else ())}  # Windows and Macs leave these in folders. One with nothing else in it is empty
OF_WINDOWS = {"$recycle.bin", "system volume information"}  # what it keeps on a drive that a Mac uses too. Not every driver says that it's hidden
NOT_IN_NAMES = re.compile(r'[\x00-\x1f\x7f<>:"/\\|?*]')
NOT_IN_PLACES = re.compile(r"[\x00-\x1f\x7f]") if MAC else NOT_IN_NAMES  # what's there already. A Mac takes nearly everything, and "Mix 12/24" in Finder is "Mix 12:24" for programs
RESERVED = re.compile(r"(con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³])(\..*)?", re.I)
MESSY = {"backup", "crash", "ableton project info"}  # folders whose files nobody rendered
CLOSED = ("/System", "/Library", "/Applications", "/usr", "/bin", "/sbin", "/etc", "/var", "/private", "/opt", "/dev", "/cores")  # what's a Mac's own, and its programs
CLOUDS = ("Mobile Documents", "CloudStorage")  # in somebody's Library, but Finder shows what's in them like any other folder. The first is iCloud's, with a folder for each app
CLOUD_NAMES = {"GoogleDrive": "Google Drive", "ProtonDrive": "Proton Drive", "SynologyDrive": "Synology Drive"}  # the others' folders are called like them
OF_FINDER = ("com.apple.metadata:_kMDItemUserTags", "com.apple.metadata:kMDItemFinderComment", "com.apple.metadata:kMDItemWhereFroms")  # a file's tags, its comment and where it came from
MAY_LOOK = "System Settings › Privacy & Security › Files & Folders"  # where a Mac keeps what somebody let a program look into
GHOST = re.compile(r"\.(.+)\.icloud", re.S)  # before macOS 14, a song that's only in iCloud is a small hidden ".Kick.wav.icloud" in its place
GHOSTS = MAC and int(os.uname().release.partition(".")[0]) < 23  # whether this is such a Mac
ICLOUD = (f"Library/{CLOUDS[0]}", "Desktop", "Documents")  # what iCloud keeps of somebody's home. The last two only when they want that, which nothing says
ONLY_THERE = "“{}” is only in your cloud, not on this computer. Open it there once, then it works here."
LINKS = {getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C), getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)}


class Problem(Exception):
    """Something that didn't work, in words for the page."""


# ---------- Names and places ----------

def tag_of(text: Any) -> str:
    """"#Drum Kits" is "drum-kits"."""
    if not isinstance(text, str):
        return ""
    text = re.sub(r"\s+", "-", unicodedata.normalize("NFC", text).strip().lstrip("#").strip().lower())
    return "".join(c for c in text if c.isalnum() or c in "-_")[:MOST_TAG].strip("-_")


def tags_of(given: Any) -> List[str]:
    return list(dict.fromkeys(filter(None, map(tag_of, given))))[:MOST_TAGS] if isinstance(given, list) else []


def in_one_form(name: str) -> str:
    """On a Mac "é" can be one letter or two. People type one, and that's what goes to others: Windows shows the second kind as two letters."""
    return unicodedata.normalize("NFC", name) if MAC else name


def spelled(name: str) -> str:
    """For comparing names: in small letters, and with "é" as one letter on every system. What comes out of a Mac's ZIP has it as two on Windows as well."""
    return unicodedata.normalize("NFC", name).casefold()


def out_of_reach(name: str) -> str:
    """What to say about a name that Windows can't get at, or nothing. It would give what's called the same without the end."""
    if sys.platform != "win32" or name[-1] not in ". ":
        return ""
    return f"“{name}” is there, but its name ends with a {'dot' if name[-1] == '.' else 'space'}, and Windows can’t get at it by that name."


def as_folder(name: str) -> str:
    """The name of a location as that of a folder. A whole drive is called "E:\\" on Windows, and one of the network "\\\\studio\\Beats"."""
    drive = re.fullmatch(r"([A-Za-z]):\\?", name)
    return name if MAC else f"Drive {drive[1]}" if drive else name.rstrip("\\").rpartition("\\")[2]


def for_windows(places: List[str]) -> Dict[str, str]:
    """What the folders and files of a ZIP are called in it. A Mac's names can have nearly every letter, and Windows' own unzip leaves out a "What?.wav" without
    a word. dawqol.com does the same with the name of a single file (clean_file_name). What's in a song of Logic keeps its names: Logic needs them, and only
    Macs have it."""
    if not MAC:
        return {place: place for place in places}
    names, used = {}, set()
    for place in sorted(places):  # each folder before what's in it
        above, _, name = place.rpartition("/")
        name = in_one_form(name)
        if not any(map(is_bundle, above.split("/"))):
            name = NOT_IN_NAMES.sub("_", name).rstrip(" .") or "_"
            name = f"_{name}" if RESERVED.fullmatch(name) else name
        stem, end = os.path.splitext(name)
        start = f"{names[above]}/{stem}" if above else stem
        number, free = 2, start + end
        while free.lower() in used:
            free, number = f"{start} ({number}){end}", number + 1
        used.add(free.lower())
        names[place] = free
    return names


def name_of(given: Any) -> str:
    """A name for a new folder or file, or a Problem that says what's wrong with it. A Mac would take nearly every name, but kits and
    songs go on to people with Windows. A space in front stays: packs have " Kick.wav" beside "Kick.wav"."""
    name = in_one_form(given.rstrip()) if isinstance(given, str) else ""
    if not name:
        raise Problem("Give it a name.")
    if NOT_IN_NAMES.search(name):
        raise Problem('A name can’t have any of these: < > : " / \\ | ? *')
    if name.endswith(".") or name.startswith(".") or RESERVED.fullmatch(name):
        raise Problem("Windows doesn’t allow that name." if not MAC else "People with Windows couldn’t use that name. Pick another one." if RESERVED.fullmatch(name)
                      else "A name can’t begin or end with a dot.")
    if len(name) > 150:
        raise Problem("That name is too long.")
    return name


def folder_name_of(given: Any) -> str:
    """The same for a folder. One that's called like a song of Logic is a single file in Finder, and nobody would get at what's in it."""
    name = name_of(given)
    if is_bundle(name):
        raise Problem(f"A Mac shows a folder with “{os.path.splitext(name)[1]}” at the end as one file. Give it another name.")
    return name


def kind_of(name: str) -> str:
    return KIND_OF.get(name.rpartition(".")[2].lower(), "other") if "." in name else "other"


def same(one: str, other: str) -> bool:
    return system.key(one) == system.key(other)


def inside(path: str, folder: str) -> bool:
    """Whether a path is a folder or something in it. Both as realpath gives them."""
    path, folder = system.key(path), system.key(folder)
    return path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)


def below(path: str, folder: str) -> str:
    """The way from a folder to what's in it. A Mac's relpath doesn't know that "Loops" and "loops" are the same one, and would lead out of there."""
    return os.sep.join(path.split(os.sep)[folder.rstrip(os.sep).count(os.sep) + 1:]) if MAC else os.path.relpath(path, folder)


def taken(spot: str, by: str = "") -> bool:
    """Whether something is there already, other than what's going there itself: big and small letters of a name can be changed. A few drives of
    Macs tell those apart, and then it may be another file after all."""
    return (os.path.lexists(spot) and not (same(spot, by) and (not MAC or os.path.samestat(os.lstat(spot), os.lstat(by))))
            or GHOSTS and os.path.lexists(os.path.join(os.path.dirname(spot), f".{os.path.basename(spot)}.icloud")))


def too_long(path: str) -> bool:
    """Whether the system can't do anything with a path any more. A Mac counts its bytes, and "é" has two or three."""
    return (len(path.encode("utf-8", "surrogatepass")) if MAC else len(path)) > TOO_LONG


def off_limits() -> Tuple[List[str], List[str]]:
    """What can't be a location: folders of the system and of programs, with all that's in them, and the ones that hold
    everything somebody has, but not what's in those."""
    named = [os.environ.get(name) for name in ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432", "ProgramData", "APPDATA", "LOCALAPPDATA")]
    holding = [str(Path.home()), os.environ.get("SystemDrive", "") + os.sep]
    if MAC:
        library = str(Path.home() / "Library")
        clouds = [os.path.join(library, name) for name in CLOUDS]
        try:  # one by one, because of the clouds between them. A link in there may lead to somebody's own drive
            programs = [path for path in (os.path.join(library, name) for name in os.listdir(library)) if not any(same(path, cloud) for cloud in clouds) and not os.path.islink(path)]
        except OSError:
            programs = [library]
        named = [*CLOSED, str(Path.home() / "Applications"), *programs]
        holding += ["/Users", "/Volumes", library, *clouds]
    whole = [os.path.realpath(path) for path in (*filter(None, named), str(data_dir()))]
    return whole, [os.path.realpath(path) for path in holding]


def real_path(path: str) -> str:
    """realpath, also for a network folder whose computer is off."""
    try:
        return os.path.realpath(path)
    except OSError:
        return os.path.normpath(path)


def why_not(path: str, locations: List[dict]) -> str:
    """Why a folder can't be a location, or nothing."""
    real = os.path.realpath(path)
    whole, holding = off_limits()
    if any(inside(real, each) or inside(each, real) for each in whole) or any(inside(each, real) for each in holding):
        return f"That folder also holds things that aren’t yours to sort, like {SYSTEM} or your {'apps' if MAC else 'programs'}. Pick the one your music is in."
    if any(map(is_bundle, real.split(os.sep)[3:])):  # not somebody's own name, or a drive's
        return "A Mac shows that folder as one file, and dawqol leaves those as they are. Pick the one that it’s in."
    for location in locations:
        other = real_path(location["path"])
        if same(real, other):
            return f"“{location['name']}” is here already."
        if inside(real, other):
            return f"That one is in “{location['name']}”, which is here already."
        if inside(other, real):
            return f"“{location['name']}”, which is here already, is in that one. Take it off the list first, then add the bigger one."
    return ""


def is_link(entry) -> bool:
    """A link to somewhere else, which isn't followed. OneDrive's files look similar to Windows, but they're real."""
    if entry.is_symlink():
        return True
    return getattr(entry.stat(follow_symlinks=False), "st_reparse_tag", 0) in LINKS


def is_hidden(entry) -> bool:
    """As in Explorer, which shows what's only marked as the system's: folders with an icon of their own often are."""
    return system.is_marked_hidden(entry.stat(follow_symlinks=False))


def is_junk(name: str) -> bool:
    """Whether a file is only there for Explorer or Finder. On drives that can't keep a Mac's notes about "x", they're in "._x"."""
    return name.lower() in JUNK or MAC and name.startswith("._") and name[2:].lower() in JUNK


def left_out(entry, bundles: bool = True) -> bool:
    """What the page doesn't show. bundles: also the folders that are one file for a Mac."""
    return (entry.name.startswith(".") or entry.name.lower() in JUNK or entry.name.endswith(PART) or is_link(entry) or is_hidden(entry)
            or MAC and bool(NOT_IN_PLACES.search(entry.name) or entry.name.lower() in OF_WINDOWS or bundles and is_bundle(entry.name) and entry.is_dir(follow_symlinks=False)))


def as_typed(entry) -> str:
    """Its name as somebody would type it (in_one_form), because the page compares names letter by letter. Finder and older drives write "é" as two.
    A few drives see two names in that, and there it stays as it is."""
    name = in_one_form(entry.name)
    if name != entry.name:
        try:
            if os.path.samestat(os.lstat(os.path.join(os.path.dirname(entry.path), name)), entry.stat(follow_symlinks=False)):
                return name
        except OSError:
            pass
    return entry.name


def called(path: str) -> str:
    """What people call a folder. On a Mac the clouds' own ones have other names, often with somebody's e-mail address in them, and that's
    nothing for the page."""
    name, above = os.path.basename(path) or path, os.path.dirname(path)
    if not MAC:
        return name
    if same(path, str(Path.home())):  # it has the account's name
        return "Home"
    icloud, others = (str(Path.home() / "Library" / each) for each in CLOUDS)
    if same(above, icloud) and same(name, "com~apple~CloudDocs"):
        return "iCloud Drive"
    if same(above, others):
        name = name.partition("-")[0]
        return CLOUD_NAMES.get(name, name)
    return in_one_form(name)


def no_entry(path: str, name: str) -> str:
    """What to say about a folder that this Mac doesn't let dawqol look into, or nothing. macOS asks the person the first time, and this waits until
    they answer. It also waits when only a cloud knows what's in there."""
    if MAC:
        try:
            with os.scandir(path) as entries:
                next(iter(entries), None)
        except PermissionError as error:
            return trouble(error, name)
        except OSError:
            pass
    return ""


# ---------- What's in a location ----------

@dataclass
class Index:
    files: Dict[str, Tuple[int, float]] = field(default_factory=dict)  # place -> (bytes, when it was written)
    folders: List[str] = field(default_factory=list)
    missing: bool = False  # its drive isn't there, say
    full: bool = False  # more files than it looks at
    closed: bool = False  # it's there, but macOS doesn't let dawqol look into it
    unread: List[str] = field(default_factory=list)  # folders that only a cloud knows more about so far


def scan(path: str, deep: bool = True, bundles: bool = False, until: Optional[float] = None) -> Index:
    """The folders nearest to the top come first: one big folder of samples doesn't keep the others off the page then. bundles: also
    what's in the folders that are one file for a Mac. until: when this thread stops waiting for clouds, see look_into()."""
    index, waiting = Index(), deque([("", 0)])
    while waiting and not index.full:
        place, depth = waiting.popleft()
        if until is not None and place and time.monotonic() >= until:
            system.thread_reads(system.FROM_CLOUD, system.OFF)
            until = None
        try:
            with os.scandir(os.path.join(path, *place.split("/")) if place else path) as entries:
                for entry in entries:
                    try:
                        if left_out(entry, not bundles):
                            if LEFT_OVER.fullmatch(entry.name) and time.time() - entry.stat(follow_symlinks=False).st_ctime > A_DAY:
                                drop(entry.path)  # the computer went off in the middle of a move to another drive
                            continue
                        name = as_typed(entry) if MAC else entry.name
                        inner = f"{place}/{name}" if place else name
                        if entry.is_dir(follow_symlinks=False):
                            index.folders.append(inner)
                            if deep and depth < MOST_DEEP:
                                waiting.append((inner, depth + 1))
                        elif len(index.files) >= MOST_FILES:
                            index.full = True
                            break
                        else:
                            found = entry.stat(follow_symlinks=False)
                            index.files[inner] = (found.st_size, found.st_mtime)
                    except OSError:
                        continue  # it went away while we looked
        except OSError as error:
            if not place:
                return Index(missing=True, closed=MAC and isinstance(error, PermissionError))
            if MAC and error.errno == errno.EDEADLK:
                index.unread.append(place)
    index.folders.sort(key=lambda each: [part.casefold() for part in each.split("/")])
    return index


def look_into(path: str, wait: float) -> Index:
    """scan() for a whole location. Until somebody looks into a folder of Google Drive on this Mac, only Google knows what's in it (Apple's TN3150), and with
    thousands of those nothing else would get its turn for minutes. So this waits that many seconds for them, and the next look goes on with the rest."""
    if not MAC:
        return scan(path)
    try:
        return scan(path, until=time.monotonic() + wait)
    finally:
        system.thread_reads(system.FROM_CLOUD, FETCHES)


def kept_by_daw(place: str) -> str:
    """The folder on the way to a file that a DAW fills for itself, or nothing when somebody made that file: Ableton keeps
    its recordings in a project's Samples folder, and FL its safety copies in Backup."""
    parts = place.split("/")[:-1]
    low = [part.lower() for part in parts]
    for at in range(len(parts) - 1, -1, -1):
        if low[at] in MESSY or low[at] == "samples" and at and low[at - 1].endswith(" project"):
            return "/".join(parts[:at + 1])
    return ""


def write_json(path: Path, what: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(what, indent=1), encoding="utf-8")  # only plain letters: a name can have half an emoji in it, which no file takes
    put_on_disk(temporary)
    temporary.replace(path)


def fitting(items: List[dict], most: int = MOST_BYTES) -> List[dict]:
    """The first ones that fit into a message."""
    kept, size = [], 0
    for item in items:
        size += len(json.dumps(item)) + 2
        if size > most:
            break
        kept.append(item)
    return kept


# ---------- To dawqol.com ----------

def upload_http(token: str, path: str, data: bytes, kind: str = "application/json") -> dict:
    from .login import USER_AGENT, tls, whole

    request = urllib.request.Request(SITE + path, method="POST", data=data, headers={
        "Authorization": f"Bearer {token}", "User-Agent": USER_AGENT, "Content-Type": kind})
    try:
        with whole(), urllib.request.urlopen(request, timeout=90, context=tls()) as reply:
            return json.loads(reply.read(65536))
    except urllib.error.HTTPError as answer:
        if answer.code >= 500 and answer.code != 507:  # the site is restarting, say
            raise OSError(f"dawqol.com answered {answer.code}") from None
        try:
            with whole():
                found = json.loads(answer.read(65536))
        except ValueError:
            found = {}
        return found if isinstance(found, dict) and found.get("result") not in (None, "ok", "done") else {"result": "wrong"}


REFUSED = {"full": "Your storage on dawqol.com is full. Make room under Send, Accounts.", "room": "dawqol’s storage is full right now. Try again later.",
           "big": "A file can have 1 GB at most.", "many": "A send takes 100 files at most."}
OFFLINE = "The connection to dawqol.com broke off."
OPENS_IN = 5  # seconds that a Mac's "open" may take. It's done long before
NO_PROGRAM = ("-10814", "kLSApplicationNotFoundErr", "No application knows how to open")  # how it says that nothing opens a file, on older and newer Macs


def come_forward() -> None:
    """Right before a window that somebody asked for on the page. Windows puts what a program in the background opens behind the
    browser, as if nothing had happened. An empty mouse event makes this the program with the last input, and those may."""
    if sys.platform == "win32":
        ctypes.WinDLL("user32").SendInput(1, (ctypes.c_byte * 40)(), 40)  # an INPUT with nothing in it


@contextmanager
def like_explorer():
    """For starting a program: it gets this one's surroundings, and the packed loader's lead to the folder with its own libraries. A
    plugin in an FL Studio that was opened from here would get an old one of ours instead of Windows' own (tried on 2026-12-23)."""
    ours = getattr(sys, "_MEIPASS", "").lower()
    if sys.platform != "win32" or not ours:
        yield
        return
    kernel, folder = ctypes.WinDLL("kernel32"), ctypes.create_unicode_buffer(32768)
    kernel.SetDllDirectoryW.argtypes = [ctypes.c_wchar_p]
    kernel.GetDllDirectoryW(len(folder), folder)
    before = {name: value for name, value in os.environ.items() if ours in value.lower()}
    try:
        kernel.SetDllDirectoryW(None)
        for name, value in before.items():
            others = [part for part in value.split(os.pathsep) if not part.lower().startswith(ours)]
            os.environ[name] = os.pathsep.join(others)  # without any, Windows takes it out
        yield
    finally:
        os.environ.update(before)
        kernel.SetDllDirectoryW(folder.value or None)


def mac_open(*what: str) -> None:
    """A Mac's "open", as if somebody had clicked on it in Finder. It's over at once and says when that didn't work. Only when macOS asks something
    first, or a drive is slow, it goes on by itself: then somebody else waits for its end, or it would stay in the list of programs."""
    program = subprocess.Popen(["/usr/bin/open", *what], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        said = program.communicate(timeout=OPENS_IN)[1].decode("utf-8", "replace").strip()
    except subprocess.TimeoutExpired:
        threading.Thread(target=program.communicate, name="open", daemon=True).start()
        return
    if program.returncode:
        log.warning("This Mac couldn't open something (%s)", said)
        raise (NoProgram if any(each in said for each in NO_PROGRAM) else OSError)(errno.EIO, said or f"open: {program.returncode}", what[-1])


def start_program(path: str) -> None:
    come_forward()
    if sys.platform == "win32":
        with like_explorer():
            os.startfile(path)  # noqa: S606, only the kinds in KINDS get here
    else:
        mac_open(path)


def show(path: str) -> None:
    come_forward()
    if sys.platform == "win32":
        subprocess.Popen(f'explorer "{path}"' if os.path.isdir(path) else f'explorer /select,"{path}"')
    else:
        mac_open(*([path] if os.path.isdir(path) and not is_bundle(path) else ["-R", path]))  # a bundle would open in its program


# ---------- The File manager ----------

class Folders:
    """pick(title, done) shows the window for picking a folder and calls done(path or ""), from any thread. unpick() closes it."""

    def __init__(self, pick: Callable[[str, Callable[[str], None]], None], unpick: Callable[[], None] = lambda: None,
                 path: Optional[Path] = None, songs: Any = None, http=upload_http, trash=bin_it, bin_of=bin_of, put_back=put_back, start_program=start_program, show=show):
        self.on_change: Callable[[], None] = lambda: None
        self.tell: Callable[[dict], None] = lambda message: None
        self.hurry: Callable[[dict], None] = lambda message: self.tell(message)  # the same without a pause between them
        self.overview: Optional[dict] = None  # what the page knows about the locations. Nothing while no page is open
        # Audio Monitor's Export check (monitor_exports.py): a new render once it's whole, {"location", "place", "path", "bytes", "when"}, on this thread.
        # And what it measured of a file, while it's the same one: (location, place, bytes, when) -> its numbers, or None
        self.on_render: Callable[[dict], None] = lambda render: None
        self.checked: Callable[[int, str, int, float], Optional[dict]] = lambda location, place, size, when: None
        self._pick, self._unpick, self._songs = pick, unpick, songs  # songs: the Downloader (downloads.py), where there's one
        self._path = path or data_dir() / "folders.json"
        self._http, self._trash, self._bin_of, self._put_back, self._start_program, self._show = http, trash, bin_of, put_back, start_program, show
        self._queue: "queue.Queue" = queue.Queue()  # what its thread does next. All that a message from the site can do is in _handle
        self._uploads: "queue.Queue" = queue.Queue()
        self._person, self._token = "", ""
        self._login: Any = None  # another one each time somebody logs in: an upload from before stops
        self._kept: Dict[str, List[dict]] = {}  # each account's locations
        self._came: Dict[str, List[Tuple[int, int]]] = {}  # and what came in from its page: (bytes, when it was written) of each, wherever it is by now
        self._unsaved = False
        self._indexes: Dict[int, Index] = {}
        self._first: Dict[int, float] = {}  # when this run looked at each location first: what was written before that is no render
        self._told: Set[Tuple[int, str, int, float]] = set()  # the renders that on_render heard of
        self._settling: Dict[Tuple[int, str], Tuple[int, float, float]] = {}  # new audio files: (bytes, when written, when first seen so)
        self._moves: List[dict] = []
        self._answered: Dict[int, dict] = {}  # the last answers, for a page that lost its connection before it got one
        self._hands = threading.Lock()  # a file is either read for an upload or moved, never both at once
        self._going: Dict[int, dict] = {}  # what isn't up yet, or failed and nobody has read it: {"person", "when", "job", "files"}
        self._noting = threading.Lock()
        self._jobs: List[dict] = []  # what the page hears about them
        self._coming: Dict[int, dict] = {}  # files on their way in from the page, by the number that it gave them
        self._called_off: "deque" = deque(maxlen=1000)  # the numbers that somebody pressed Stop for
        self._picking: Optional[dict] = None  # what the open window is for
        self._lengths: Dict[tuple, float] = {}  # (a file's path, its mark) -> how long the song is
        self._fresh: Dict[Any, dict] = {}  # new bytes from a page, until it says which file they go into
        self._saving_until = 0.0
        self._watched_until = self._next = 0.0
        self._revision = 0
        self.busy = False  # it's moving or deleting something. An update of the loader waits for that
        self._stopping = threading.Event()
        self._threads = [threading.Thread(target=self._run, name="folders", daemon=True),
                         threading.Thread(target=self._run_uploads, name="folders-send", daemon=True)]

    # Called from other threads

    def start(self) -> None:
        for thread in self._threads:
            thread.start()

    def stop(self) -> None:
        self._stopping.set()
        self._unpick()
        self._queue.put(None)
        self._uploads.put(None)
        for thread in self._threads:
            if thread.is_alive():
                thread.join(timeout=5)
        for number in list(self._coming):
            self._leave(number)

    def use(self, person: Any, token: str = "") -> None:
        """Whose folders these are: a dawqol account's number. Nobody's (None) once they logged out."""
        self._queue.put(lambda: self._use(str(person) if type(person) is int else "", token))

    def command(self, message: dict) -> None:
        """What a page asks for. Its number is also the number of the send that it begins."""
        came, number = time.monotonic(), message.get("id")
        if message.get("do") == "stop":  # at once: a move to another drive can keep the rest waiting for minutes
            self._called_off.append(number)
            for job in self._jobs:
                if job["id"] == number and job["step"] in ON_ITS_WAY:
                    job["step"] = "stopped"
                    self._note_sends()  # the loader may be closed before _do_stop gets its turn
        self._queue.put(lambda: self._handle(message, came))

    def measured(self) -> None:
        """Audio Monitor's Export check measured a file: the page gets its rows again, with the numbers. From any thread."""
        self._queue.put(self._measured)

    def _measured(self) -> None:
        self._revision += 1  # the page asks again for the folder's list that it shows
        if self._person and time.monotonic() < self._watched_until:
            self._tell_overview()

    def known(self, person: str) -> List[dict]:
        """An account's locations, for the Cleaner."""
        return [{name: each[name] for name in ("id", "name", "path")} for each in list(self._kept.get(person, []))]

    def came_in(self, person: str, path: str) -> bool:
        """Whether a file came in from that account's page (_came_in). Also for the Cleaner: not every drive can keep the mark of a download."""
        found = os.stat(path)
        return any(size == found.st_size and abs(when - found.st_mtime) < 3 for size, when in list(self._came.get(person, ())))

    # Its own thread

    def _run(self) -> None:
        system.thread_reads(system.FROM_CLOUD, FETCHES)  # when macOS starts the loader at login, it may only get an error for what's in a cloud (launchd.plist(5))
        wait = 1
        while not self._stopping.is_set():
            try:
                self._kept, self._going = self._load(), self._load_sends()
                self._sweep()
                break
            except OSError as error:  # another program has the file for itself. Nothing may be saved over it, so all else waits
                log.warning("The File manager's locations can't be read right now (%s)", error)
                self._stopping.wait(wait)
                wait = min(60, wait * 2)
        while not self._stopping.is_set():
            self.busy = self._is_saving()
            try:
                task = self._queue.get(timeout=max(0.05, min(self._next - time.monotonic(), SLOW)))
                if task is None:
                    return
            except queue.Empty:
                task = None
            try:
                if task:
                    task()
                if self._person and time.monotonic() >= self._next:
                    self._look()
                elif not self._person:
                    self._next = time.monotonic() + SLOW
            except Exception:
                log.exception("The File manager stumbled")
                self._next = max(self._next, time.monotonic() + FAST)

    def _handle(self, message: dict, came: float) -> None:
        do, wait = str(message.get("do")), message.get("wait")
        if not self._person:
            return
        if do == "watch":
            new = time.monotonic() > self._watched_until
            self._watched_until = time.monotonic() + WATCHED
            if new or message.get("fresh") is True:
                self._look(tell=True)
            return
        if message.get("ask") in self._answered:  # nothing happens twice because a page asks again
            return self.tell(self._answered[message["ask"]])
        if do == "look" and not self._indexes and self._locations:  # asked before the first look
            self._look()
        answer = {"type": "files", "step": "answer", "ask": message.get("ask"), "ok": True, "why": ""}
        try:
            action = getattr(self, f"_do_{do}") if do in DOS else None
            if not action:
                raise Problem("This loader can’t do that yet. It updates by itself soon.")
            if do not in ("stop", "cancel", "put") and time.monotonic() - came > (wait if type(wait) is int and wait > 5 else WAIT) - 5:
                raise Problem("Files were still on their way to another drive. Try again." if not MAC else  # the page has said already that it didn't work
                              "Files were still on their way to another drive, or macOS is asking you something on this Mac. Look there, then try again.")
            if do in ("bytes", "save"):  # a page that saves a kit does it file by file
                self._saving_until = time.monotonic() + A_MOMENT
            self.busy = do in CHANGES or self._is_saving()
            answer.update(action(message) or {})
        except Problem as problem:
            answer.update(ok=False, why=str(problem))
        except OSError as error:
            log.warning("The File manager couldn't %s (%s)", do, error)
            answer.update(ok=False, why=trouble(error))
        except Exception:  # the page waits for an answer, whatever happened
            log.exception("The File manager couldn't %s", do)
            answer.update(ok=False, why="That didn’t work. Try again.")
        if do == "save" or do == "folder" and self._is_saving():
            self._next = min(self._next, time.monotonic() + FAST / 4)  # one look for a whole kit
        elif do in CHANGES:  # also when only a part of it worked. Before the answer, so that the page asks for what's new
            self._look(tell=True)
        if do in ("lengths", "inside", "get", "bytes", "save"):  # many of them, one after the other, and somebody waits for the last one
            return self.hurry(answer) if do != "save" else self._say(answer, self.hurry)
        if do == "put":  # the page can ask for any part again, and so many of them would push out the answers that can't be given twice
            self.tell(answer)
        elif not answer.pop("later", False):
            self._say(answer)

    def _is_saving(self) -> bool:
        return time.monotonic() < self._saving_until

    def _say(self, answer: dict, tell: Optional[Callable[[dict], None]] = None) -> None:
        if "files" not in answer and type(answer["ask"]) is int:  # a list can be asked for again
            self._answered[answer["ask"]] = answer
            if len(self._answered) > 100:
                self._answered.pop(next(iter(self._answered)))
        (tell or self.tell)(answer)

    def _use(self, person: str, token: str) -> None:
        if token:
            self._token = token
        if person == self._person:
            return
        if self._picking:
            self._picking = None
            self._unpick()
        for number in list(self._coming):
            self._leave(number)
        self._person, self._indexes, self._moves, self._answered, self._fresh, self._jobs, self.overview = person, {}, [], {}, {}, [], None
        self._first, self._told, self._settling = {}, set(), {}
        self._token, self._login = token if person else "", object()  # an upload that's running stops at its next part
        self._watched_until = 0.0
        self._next = 0.0
        for send in [each for each in self._going.values() if each["person"] == person and each["job"]["step"] != "stopped"]:  # from before the loader was closed, or this person left
            job, files = send["job"], send["files"]
            if job["step"] != "failed" and time.time() - send["when"] > A_DAY:  # dawqol.com has dropped what was half up by now
                job.update(step="failed", why="The loader was closed before everything was up. Send it again.")
                drop_zips(files)
            if job["step"] != "failed":
                job.update(step="waiting", sent=sum(file["mark"][0] for file in files if file["up"]))
            self._line_up(send)

    # What's kept

    def _load(self) -> dict:
        """The locations, or an OSError when they can't be read right now. Up to 0.13.1, loaders noted what came in with the location that it came into."""
        try:
            found = json.loads(self._path.read_text(encoding="utf-8"))
            came = {person: [*found.get("came", {}).get(person, ()), *(each for location in locations for each in location.get("came", ()))] for person, locations in found["people"].items()}
            self._came = {person: [(int(size), int(when)) for size, when in each] for person, each in came.items()}
            return {person: [{"id": each["id"], "name": str(each["name"]), "path": str(each["path"]), "tags": {
                str(place): {"tags": tags_of(kept["tags"]), "node": kept.get("node")} for place, kept in each["tags"].items()}}
                for each in locations if type(each["id"]) is int] for person, locations in found["people"].items()}
        except FileNotFoundError:
            return {}
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            log.warning("The File manager's locations aren't as they should be (%s)", error)
            try:  # kept aside: the next save would write over it
                self._path.replace(self._path.with_suffix(".bad"))
            except OSError:
                pass
            return {}

    def _save(self) -> None:
        """What was done to a file stays done when this can't be written right now. _look tries again then."""
        try:
            write_json(self._path, {"people": self._kept, "came": self._came})
            self._unsaved = False
        except OSError as error:
            log.warning("The File manager's locations can't be saved right now (%s)", error)
            self._unsaved = True

    def _load_sends(self) -> Dict[int, dict]:
        """What was still on its way to Send when the loader was closed, or an OSError as above."""
        try:
            found = json.loads(self._path.with_name("sending.json").read_text(encoding="utf-8"))
            return {send["job"]["id"]: {**send, "files": [{**file, "mark": file["mark"] and tuple(file["mark"])} for file in send["files"]]}
                    for send in found if time.time() - send["when"] < 30 * A_DAY and send["job"]["step"] != "stopped"}  # of somebody who doesn't log in here any more, say
        except FileNotFoundError:
            return {}
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            log.warning("What was still going up isn't as it should be (%s)", error)
            return {}

    def _sweep(self) -> None:
        """ZIPs that nothing needs any more: the computer went off while one was made, say."""
        needed = {file["zip"] for send in self._going.values() for file in send["files"] if file.get("zip")}
        for path in self._path.with_name("sending").glob("*.zip"):
            if str(path) not in needed:
                drop_zips([{"zip": str(path)}])

    def _note_sends(self) -> None:
        """From both threads."""
        with self._noting:
            try:
                write_json(self._path.with_name("sending.json"), list(self._going.values()))
            except OSError as error:
                log.warning("What's going up can't be noted right now (%s)", error)

    @property
    def _locations(self) -> List[dict]:
        return self._kept.get(self._person, [])

    def _location(self, number: Any) -> dict:
        for location in self._locations:
            if location["id"] == number:
                return location
        raise Problem("That location isn’t on the list any more.")

    # Looking

    def _look(self, tell: bool = False) -> None:
        """Reads the locations again, and tells the page when something is new."""
        began, watched, changed = time.monotonic(), time.monotonic() < self._watched_until, False
        if self._unsaved:
            self._save()
        for number in [number for number, coming in self._coming.items() if began - coming["when"] > GIVE_UP]:
            self._leave(number)
        for number in [number for number, waiting in self._fresh.items() if began - waiting["when"] > GIVE_UP]:
            del self._fresh[number]
        for location in self._locations:
            if MAC and location["id"] not in self._indexes:  # the first time, macOS asks the person whether dawqol may look in there
                asked = time.monotonic()
                no_entry(location["path"], location["name"])
                began += time.monotonic() - asked  # that they thought about it doesn't make it a slow drive
            looked = time.time()
            index = look_into(location["path"], ASKING if watched else 0)
            if not index.missing:
                self._renders(location, index, looked)
            if not index.missing and self._follow(location, index):
                changed = True
            if index != self._indexes.get(location["id"]):
                self._indexes[location["id"]] = index
                changed = True
        for gone in set(self._indexes) - {location["id"] for location in self._locations}:
            del self._indexes[gone]
            changed = True
        took = time.monotonic() - began
        if watched and changed and any(index.unread for index in self._indexes.values()):
            took = 0  # to go on with those. Waiting for a cloud is no work for a drive
        self._next = time.monotonic() + max(FAST if watched else SLOW, took * SHARE)
        if changed:
            self._revision += 1
        if watched and (changed or tell or self.overview is None):
            self._tell_overview()
        elif not watched:
            self.overview = None

    def _renders(self, location: dict, index: Index, looked: float) -> None:
        """Tells on_render of each new audio file once, when it's whole: written after this run's first look at its location, neither kept by
        a DAW for itself nor brought by dawqol (from the page or by the Downloader), the same in two looks in a row as the file itself says (a
        folder's listing keeps what it had while a program writes into it, on Windows), and no other program has it open any more (WHOLE_AFTER
        where nobody can tell, HELD_OPEN in any case). More than MANY at one look are none. looked: when this look began."""
        number, before = location["id"], self._indexes.get(location["id"])
        first = self._first.setdefault(number, looked)
        if before is None or first == looked:
            return
        came, whole = self._came.get(self._person, ()), []
        for place, (listed, written) in index.files.items():
            if written <= first or kind_of(place) != "audio" or kept_by_daw(place) or (number, place, listed, written) in self._told:
                continue
            path = os.path.join(location["path"], *place.split("/"))
            try:
                found = os.stat(path)
            except OSError:
                continue
            size, when = found.st_size, found.st_mtime
            seen = self._settling.get((number, place))
            if (number, place, size, when) in self._told:
                continue
            if not seen or seen[:2] != (size, when):
                self._settling[(number, place)] = (size, when, looked)
                continue
            held = system.open_elsewhere(path)
            if held is not False and looked - seen[2] < (HELD_OPEN if held else WHOLE_AFTER):
                continue
            del self._settling[(number, place)]
            self._told.add((number, place, size, when))
            if not (any(size == got and abs(when - at) < 3 for got, at in came) or self._songs and self._songs.made(path)):
                whole.append({"location": number, "place": place, "path": path, "bytes": size, "when": when})
        for gone in [key for key in self._settling if key[0] == number and key[1] not in index.files]:
            del self._settling[gone]
        if len(whole) <= MANY:
            for render in whole:
                self.on_render(render)

    def _follow(self, location: dict, index: Index) -> bool:
        """A folder with tags that was renamed or moved outside of dawqol keeps them: drives number their folders."""
        there, changed = set(index.folders), False

        def path(place: str) -> str:
            return os.path.join(location["path"], *place.split("/"))

        for place in there.intersection(location["tags"]):  # it was away for a while
            if not location["tags"][place].get("node"):
                location["tags"][place]["node"] = node_of(path(place))
                changed = changed or bool(location["tags"][place]["node"])
        lost = {kept["node"]: place for place, kept in location["tags"].items() if place and place not in there and kept.get("node")
                and not (index.full and os.path.isdir(path(place)))}  # it's there, but the look didn't come that far
        if lost:
            for place in there - set(location["tags"]):
                old = lost.get(node_of(path(place)))
                if old:
                    location["tags"][place] = location["tags"].pop(old)
                    changed = True
            for place in lost.values():  # really gone: its number is no good any more, or this would look for it each time
                if place in location["tags"] and not index.unread:
                    location["tags"][place]["node"] = None
                    changed = True
        if changed:
            self._save()
        return changed

    def _tags(self, location: dict, place: str, since: str = "") -> List[str]:
        """A folder's tags: its own and those of the folders it's in, from the top or from one of them on (since)."""
        found, parts = [], place.split("/")
        for depth in range(len(parts) + 1):
            folder = "/".join(parts[:depth])
            if len(folder) >= len(since):
                found += location["tags"].get(folder, {}).get("tags", ())
        return list(dict.fromkeys(found))

    def _tell_overview(self) -> None:
        locations, folders, newest = [], [], []
        for location in self._locations:
            index = self._indexes.get(location["id"], Index())
            count = dict.fromkeys(("", *index.folders), 0)
            size, latest = dict(count), {}  # latest: folder -> (when, place, size) of what was made in it last
            for place, (bytes_in, when) in index.files.items():  # as in a tag's list: what a DAW keeps for itself only counts for the folder it keeps it in
                folder, last, shows = place, kept_by_daw(place), kind_of(place) != "other"
                while folder:
                    folder = folder.rpartition("/")[0]
                    if folder in count:
                        count[folder] += 1
                        size[folder] += bytes_in
                        if shows and not last and (folder not in latest or when > latest[folder][0]):
                            latest[folder] = (when, place, bytes_in)
                    if folder == last:
                        break
            tags = {place: kept["tags"] for place, kept in location["tags"].items()}
            locations.append({"id": location["id"], "name": location["name"], "missing": index.missing, "full": index.full,
                              "count": count[""], "size": size[""], "tags": tags.get("", []), **({"closed": True} if index.closed else {})})
            for place in index.folders:
                folders.append({"at": {"location": location["id"], "path": place}, "count": count[place], "size": size[place], "tags": tags.get(place, [])})
                if place in latest and ("/" not in place or tags.get(place)):  # the page only shows it there, and the others' would take much room
                    folders[-1]["latest"] = self._row(location, *latest[place])
        # Those with tags and those at the top come first when there's no room for all, in the page's order again after that
        order = {id(folder): at for at, folder in enumerate(folders)}
        ranked = sorted(folders, key=lambda each: (not each["tags"], each["at"]["path"].count("/"), order[id(each)]))
        shown = sorted(fitting(ranked[:MOST_FOLDERS], 2 * MOST_BYTES), key=lambda each: order[id(each)])  # the only long list in this one
        newest = self._find(None, "", "", "audio")[:6]
        self.overview = {"type": "files", "step": "overview", "revision": self._revision, "locations": locations, "folders": shown,
                         "more": len(folders) - len(shown), "newest": newest, "jobs": [dict(job) for job in self._jobs], "mac": sys.platform == "darwin"}
        self.on_change()

    def _find(self, at: Optional[dict], words: str, tag: str, kind: str) -> List[dict]:
        """Files, newest first: in one folder (at), or everywhere that the words and the tag say."""
        found, wanted = [], spelled(words).split()
        location_of = None if at is None else at["location"]
        for location in self._locations:
            if location_of not in (None, location["id"]):
                continue
            under = at["path"] + "/" if at and at["path"] else ""
            for place, (size, when) in self._indexes.get(location["id"], Index()).files.items():
                if not place.startswith(under) or at and not wanted and not tag and "/" in place[len(under):]:
                    continue
                if kind and kind_of(place) != kind or at is None and not wanted and not tag and kept_by_daw(place):
                    continue
                if wanted and not all(word in name for name in [spelled(place)] for word in wanted):
                    continue
                if tag and tag not in self._tags(location, place.rpartition("/")[0], kept_by_daw(place)):  # FL's safety copies aren't somebody's #projects
                    continue
                found.append((when, location, place, size))
        found.sort(key=lambda each: (-each[0], each[2]))
        return [self._row(location, when, place, size) for when, location, place, size in found]

    def _row(self, location: dict, when: float, place: str, size: int) -> dict:
        """A file, as the page knows it. checked: what Audio Monitor's Export check measured of it, while it's the same file."""
        row = {"at": {"location": location["id"], "path": place}, "size": size, "when": int(when), "kind": kind_of(place), "tags": self._tags(location, place.rpartition("/")[0])}
        checked = self.checked(location["id"], place, size, when)
        return {**row, "checked": checked} if checked else row

    # Places. Everything that touches a file goes through here

    def _place(self, at: Any, what: str = "", own: bool = False) -> Tuple[dict, str, str]:
        """The location, the place in it and the full path of what the page means, which has to be there. own: as in _song."""
        if not isinstance(at, dict) or not isinstance(at.get("path"), str):
            raise Problem("That isn’t there any more.")
        if at.get("location") == SONGS:
            return self._song(at["path"], what, own)
        location, place = self._location(at.get("location")), at["path"]
        for part in place.split("/") if place else ():
            if not part or part.startswith(".") or NOT_IN_PLACES.search(part):
                raise Problem("That isn’t there any more.")
            if out_of_reach(part):
                raise Problem(out_of_reach(part))
        away = AWAY.format(location["name"])
        try:
            top = os.path.realpath(location["path"])
            full = os.path.join(top, *place.split("/")) if place else top
            real = os.path.realpath(full)
        except OSError:  # it's on a computer that's off
            raise Problem(away) from None
        except ValueError:  # half an emoji, which a Mac's names can't have
            raise Problem("That isn’t there any more.") from None
        # A link on the way, or in its place, could lead out of the location
        if not same(real, full) or not inside(full, top):
            raise Problem("That’s a link to somewhere else. dawqol leaves those alone.")
        if not os.path.exists(full):
            raise Problem(no_entry(top, location["name"]) or away if not os.path.isdir(top) else TOO_DEEP if too_long(full) else "That isn’t there any more.")
        if what == "folder" and not os.path.isdir(full) or what == "file" and not os.path.isfile(full):
            raise Problem("That isn’t there any more.")
        *way, last = place.split("/")
        if any(map(is_bundle, way)) or is_bundle(last) and os.path.isdir(full):  # one file for a Mac. The page doesn't have those, nor what's in them
            raise Problem("That isn’t there any more.")
        why = no_entry(full, os.path.basename(full) if place else location["name"]) if what == "folder" else ""
        if why:
            raise Problem(why)
        return location, place, full

    def _song(self, place: str, what: str, own: bool) -> Tuple[dict, str, str]:
        """A song that the Downloader saved here. Nobody has to let in a folder for those: its place is its number there and its name.
        What's beside it stays out of reach. Only what this does itself gets the folder that it's in (own, without the name): a
        changed song goes there, and one that comes back."""
        number, _, name = place.partition("/")
        file = self._songs.file_of(int(number)) if self._songs and re.fullmatch(r"[0-9]{1,15}", number) else None
        if not file or (name != file.name or what == "folder") and not (own and not name):
            raise Problem("That isn’t there any more.")
        folder = os.path.realpath(file.parent)
        full = os.path.join(folder, name) if name else folder
        if not same(os.path.realpath(full), full):
            raise Problem("That’s a link to somewhere else. dawqol leaves those alone.")
        if name and not os.path.isfile(full):
            raise Problem(f"“{name}” isn’t in its folder any more." if os.path.isdir(folder) else AWAY.format(called(folder)))
        return {"id": SONGS, "name": called(folder), "path": folder, "tags": {}}, place, full

    # What the page can ask for

    def _do_look(self, message: dict) -> dict:
        at = message.get("at")
        if at is not None:
            location, place, _ = self._place(at, "folder")
            at = {"location": location["id"], "path": place}
            if place in self._indexes.get(location["id"], Index()).unread:  # now this Mac knows what's in there: _place() has looked into it
                self._look()
        found = self._find(at, str(message.get("words") or ""), tag_of(message.get("tag")), str(message.get("kind") or ""))
        shown = fitting(found[:400])
        return {"files": shown, "total": len(found), "revision": self._revision}

    def _do_lengths(self, message: dict) -> dict:
        """How long songs and loops are, in seconds. The page asks for a few at a time. When these take long, on a slow drive say,
        only the first ones come back, and it asks for the rest: what somebody clicks on goes in between."""
        found, began = [], time.monotonic()
        for item in message.get("items") or ():
            try:
                full = self._place(item, "file")[2]
                key = (full, mark_of(full))
                found.append(self._lengths.get(key) or length_of(full))
                if found[-1]:  # else it may only be that a DAW has it for itself right now
                    if len(self._lengths) >= MOST_FILES:
                        self._lengths.clear()
                    self._lengths[key] = found[-1]
            except Problem:  # it went away meanwhile
                found.append(0)
            if time.monotonic() - began > A_WHILE:
                break
        return {"lengths": found}

    def _do_pick(self, message: dict) -> dict:
        """The window for a folder that's there already ("pick"), or for where a new set goes ("make")."""
        if self._picking and self._picking["ask"] == message.get("ask"):  # the page asks again
            return {"later": True}
        if self._picking:
            raise Problem("The window for picking a folder is open on this computer already.")
        if len(self._locations) >= MOST_LOCATIONS:
            raise Problem(f"{MOST_LOCATIONS} locations at most. Take one off the list first.")
        wanted = {"ask": message.get("ask"), "make": None}
        title = "Pick a folder that dawqol may look after"
        if message["do"] == "make":
            folders = [{"name": folder_name_of(each.get("name")), "tags": tags_of(each.get("tags"))} for each in message.get("folders") or () if isinstance(each, dict)][:30]
            if len({each["name"].casefold() for each in folders}) < len(folders):
                raise Problem("Two of the folders have the same name.")
            wanted["make"] = {"name": folder_name_of(message.get("name")), "folders": folders}
            title = f"Where should “{wanted['make']['name']}” go?"
        self._picking = wanted
        self._pick(title, lambda path: self._queue.put(lambda: self._picked(wanted, path)))
        return {"later": True}  # once something is picked

    _do_make = _do_pick

    def _do_cancel(self, message: dict) -> dict:
        self._unpick()  # which answers what asked for the window
        return {}

    def _picked(self, wanted: dict, path: str) -> None:
        if self._picking is not wanted:
            return
        self._picking = None
        answer = {"type": "files", "step": "answer", "ask": wanted["ask"], "ok": True, "why": ""}
        try:
            if not path:
                raise Problem("")  # closed without picking one
            answer["location"] = self._add(os.path.normpath(path), wanted["make"])
        except Problem as problem:
            answer.update(ok=False, why=str(problem))
        except OSError as error:
            log.warning("A location couldn't be added (%s)", error)
            answer.update(ok=False, why=trouble(error))
        except Exception:
            log.exception("A location couldn't be added")
            answer.update(ok=False, why="That didn’t work. Try again.")
        self._look(tell=True)
        self._say(answer)

    def _add(self, path: str, make: Optional[dict]) -> int:
        if make:
            path = os.path.join(path, make["name"])
        if make and os.path.lexists(path):
            raise Problem(f"There’s a “{make['name']}” in there already. To use that one, pick “Folders I have”.")
        why = why_not(path, self._locations)
        if why:
            raise Problem(why)
        tags = {}
        if make:
            os.mkdir(path)
            for each in make["folders"]:
                os.mkdir(os.path.join(path, each["name"]))
                if each["tags"]:
                    tags[each["name"]] = {"tags": each["tags"], "node": node_of(os.path.join(path, each["name"]))}
        elif not os.path.isdir(path):
            raise Problem(no_entry(path, called(path)) or "That isn’t a folder.")
        why = no_entry(path, called(path))
        if why:
            raise Problem(why)
        # Numbers aren't given out again: a page that's out of date would mean the wrong location
        number = max(int(time.time()), *(location["id"] + 1 for location in self._locations), 0)
        self._kept.setdefault(self._person, []).append({"id": number, "name": called(path), "path": path, "tags": tags})
        self._save()
        return number

    def _do_forget(self, message: dict) -> dict:
        """Takes a location off the page. What's in it stays as it is."""
        location = self._location(message.get("location"))
        self._locations.remove(location)
        self._save()
        return {}

    def _do_tag(self, message: dict) -> dict:
        location, place, full = self._place(message.get("at"), "folder")
        tags = tags_of(message.get("tags"))
        location["tags"].pop(place, None)
        if tags:
            location["tags"][place] = {"tags": tags, "node": node_of(full)}
        self._save()
        self._revision += 1  # the files in it have other tags now, so the page asks for them again
        return {"tags": tags}

    def _do_folder(self, message: dict) -> dict:
        location, place, full = self._place(message.get("at"), "folder")
        name, tags = folder_name_of(message.get("name")), tags_of(message.get("tags"))
        if os.path.lexists(os.path.join(full, name)):
            raise Problem(f"There’s a “{name}” in there already.")
        os.mkdir(os.path.join(full, name))
        new = f"{place}/{name}" if place else name
        self._untag(location, new)
        if tags:
            location["tags"][new] = {"tags": tags, "node": node_of(os.path.join(full, name))}
        self._save()
        return {}

    def _do_move(self, message: dict) -> dict:
        to, target, folder = self._place(message.get("to"), "folder")
        moved, why = [], ""
        for item in message.get("items") or ():
            try:
                location, place, full = self._place(item)
                if not place:
                    raise Problem("A whole location can’t be moved from here.")
                if same(os.path.dirname(full), folder):
                    continue  # it's there already
                if os.path.isdir(full) and inside(folder, full):
                    raise Problem("A folder can’t go into itself.")
                name = free_name(folder, os.path.basename(full), os.path.isdir(full))
                self._carry(full, os.path.join(folder, name))
                there = f"{target}/{name}" if target else name
                self._retag(location, place, to, there)
                back = (self._song_back, (full, to["id"], there)) if location["id"] == SONGS else (self._move_back, (location["id"], place, to["id"], there))
                moved.append((name, *back))
            except Problem as problem:
                why = why or str(problem)
            except OSError as error:
                why = why or trouble(error, os.path.basename(str(item.get("path"))))
        return self._note_move(moved, why)

    def _carry(self, old: str, new: str) -> None:
        """Moves something. Uploads that still need it go on from there."""
        with self._hands:
            files = [file for send in list(self._going.values()) for file in send["files"] if inside(file["path"], old)]
            whole = [file for file in files if mark_of(file["path"]) == file["mark"]]
            came = os.path.isfile(old) and kind_of(old) in CAREFUL and self._came_in(old)
            carry(old, new)
            if came and not self._came_in(new):  # its new drive has another time for it
                self._note_in(new)
            for file in files:
                file["path"] = new if same(file["path"], old) else os.path.join(new, below(file["path"], old))
            for file in whole:  # some drives keep the time less exactly
                file["mark"] = mark_of(file["path"]) or file["mark"]
        if files:
            self._note_sends()
        self._tell_songs(old, new)

    def _tell_songs(self, old: str, new: str) -> None:
        """The Downloader's list has a song's place too."""
        if self._songs:
            self._songs.moved(old, new)

    def _note_move(self, moved: list, why: str, undo: Any = None) -> dict:
        """moved: for each of them its name, and the function that undoes it with its arguments. undo: the number that the page got
        for something before this, when they go back together."""
        answer = {"count": len(moved), "why": why, "ok": bool(moved) or not why}
        batch = next((each for each in self._moves if each["id"] == undo), None)
        if moved and batch:
            batch["moved"] += moved
            answer["undo"] = batch["id"]
        elif moved:
            answer["undo"] = secrets.randbelow(2 ** 40)
            self._moves = [*self._moves, {"id": answer["undo"], "moved": moved}][-MOST_UNDO:]
        return answer

    def _untag(self, location: dict, place: str) -> Dict[str, dict]:
        """Takes away the tags of a folder and of those in it. Tags are kept for a while when a folder goes away outside of
        dawqol, and another one that gets its name isn't that folder."""
        gone = {old: kept for old, kept in location["tags"].items() if old == place or old.startswith(place + "/")}
        for old in gone:
            del location["tags"][old]
        return gone

    def _retag(self, location: dict, place: str, to: dict, there: str) -> None:
        """The tags of a folder, and of those in it, go where it went. So does what's still coming into them from the page."""
        for coming in self._coming.values():
            way, deep = coming["place"].split("/"), place.count("/") + 1
            if coming["location"] == location["id"] and same("/".join(way[:deep]), place):  # a dropped "Kicks" went into the "kicks" that's there
                coming.update(location=to["id"], place="/".join([there, *way[deep:]]))
                coming["folder"] = os.path.join(to["path"], *coming["place"].split("/"))
                coming["part"] = os.path.join(coming["folder"], os.path.basename(coming["part"]))
        going = self._untag(location, place)
        if self._untag(to, there) or going:
            to["tags"].update({there + old[len(place):]: kept for old, kept in going.items()})
            self._save()

    def _do_rename(self, message: dict) -> dict:
        location, place, full = self._place(message.get("at"))
        if not place:
            raise Problem("Rename a location on your computer, then add it again.")
        name, before = (folder_name_of if os.path.isdir(full) else name_of)(message.get("name")), os.path.basename(full)
        end = os.path.splitext(before)[1] if os.path.isfile(full) else ""
        if MAC:  # there it can be "." or ".5: raw", which a new name doesn't get
            end = "" if NOT_IN_NAMES.search(end) else end.rstrip(". ")
        if end and not name.lower().endswith(end.lower()):  # without it, no program knows the file any more
            name += end
        new, there = os.path.join(os.path.dirname(full), name), place[:-len(before)] + name
        if name == before:
            return {"count": 0}
        if taken(new, full):
            raise Problem(f"There’s a “{name}” in there already.")
        self._carry(full, new)
        self._retag(location, place, location, there)
        return {**self._note_move([(name, self._move_back, (location["id"], place, location["id"], there))], "", message.get("undo")),
                "at": {"location": location["id"], "path": there}}

    def _do_undo(self, message: dict) -> dict:
        move = next((each for each in self._moves if each["id"] == message.get("id")), None)
        if not move:
            raise Problem("That can’t be undone any more.")
        why, left = "", []
        for each in reversed(move["moved"]):
            name, back, where = each
            try:
                back(*where)
            except (Problem, OSError) as error:
                why = why or (str(error) if isinstance(error, Problem) else trouble(error, name))
                left.insert(0, each)
        if left:  # somebody can close what has the file open, and try again
            move["moved"] = left
            return {"ok": False, "why": why, "undo": move["id"]}
        self._moves.remove(move)
        return {}

    def _spot(self, number: int, place: str, full: str = "") -> Tuple[dict, str]:
        """The location and the path where something was, unless something else is there now."""
        location, _, folder = self._place({"location": number, "path": place.rpartition("/")[0]}, "folder", own=True)
        spot = os.path.join(folder, place.rpartition("/")[2])
        if taken(spot, full):
            raise Problem(f"There’s another “{os.path.basename(spot)}” where it was.")
        return location, spot

    def _move_back(self, old_location: int, old: str, new_location: int, new: str) -> None:
        location, place, full = self._place({"location": new_location, "path": new})
        back, spot = self._spot(old_location, old, full)
        self._carry(full, spot)
        self._retag(location, place, back, old)

    def _song_back(self, spot: str, number: int, place: str) -> None:
        """A song of the Downloader goes back to the folder it was in, which nobody let in."""
        full = self._place({"location": number, "path": place})[2]
        if os.path.lexists(spot):
            raise Problem(f"There’s another “{os.path.basename(spot)}” where it was.")
        self._carry(full, spot)

    def _take_out(self, number: int, place: str, there: str, kept: Optional[dict]) -> None:
        """Gets something out of the Recycle Bin again."""
        location, spot = self._spot(number, place)
        self._put_back(there, spot)
        if kept:
            location["tags"][place] = kept
            self._save()

    def _to_bin(self, full: str, room: Dict[str, float]) -> str:
        """Puts something into the Recycle Bin, and says where it is there: "" when Windows deleted it for good after all, or a Mac doesn't
        say where it went. room: what each drive's Recycle Bin still takes without anything of this falling out again."""
        name = os.path.basename(full)
        if too_long(full):
            raise Problem(TOO_DEEP)
        if only_in_cloud(os.stat(full)):
            raise Problem(f"“{name}” is only in your cloud, not on this computer, so it can’t go to the {BIN}. Delete it there.")
        if is_locked(full):
            raise PermissionError(errno.EPERM, "it's locked", full)
        drive, size = drive_of(full), 0 if os.path.isdir(full) else os.path.getsize(full)
        if drive not in room:
            room[drive] = self._bin_of(full).most
        if MAC and not room[drive] and os.statvfs(full).f_flag & os.ST_RDONLY:  # it has none because nothing on it can be changed
            raise OSError(errno.EROFS, "it can only be read", full)
        if not room[drive] or size > room[drive]:
            raise Problem(f"“{name}” doesn’t fit into the {BIN}. {SYSTEM} would delete it for good, so dawqol left it." if room[drive]
                          else f"There’s no {BIN} for “{name}”. {SYSTEM} would delete it for good, so dawqol left it.")
        with self._hands:
            there = self._trash(full)
        if there is None:
            raise Problem(f"“{name}” didn’t go to the Recycle Bin. Is it open in another program?" if not MAC else
                          f"macOS didn’t take “{name}” into the Trash, so it’s still where it was. Try it in Finder.")
        room[drive] -= size
        return there

    def _do_trash(self, message: dict) -> dict:
        binned, why = [], ""
        room: Dict[str, float] = {}
        for item in message.get("items") or ():
            name = os.path.basename(str(item.get("path")))
            try:
                location, place, full = self._place(item)
                if not place:
                    raise Problem("A whole location can’t be deleted from here.")
                if os.path.isdir(full):
                    with os.scandir(full) as entries:
                        inner = {entry.name: left_out(entry) for entry in entries if not is_junk(entry.name)}
                    if inner:
                        raise Problem(not_shown(list(inner)) if all(inner.values()) else "Only empty folders can be deleted here. Move or delete what’s in it first.")
                there = self._to_bin(full, room)
                kept = location["tags"].pop(place, None)
                if kept:
                    self._save()
                if not there:
                    why = (f"“{name}” is gone, but Windows didn’t put it into the Recycle Bin. dawqol stopped there." if not MAC else
                           f"“{name}” isn’t where it was any more, and macOS didn’t say where it went. Look for it in the Trash. dawqol stopped there.")
                    break
                binned.append((name, self._take_out, (location["id"], place, there, kept)))
            except Problem as problem:
                why = why or str(problem)
            except OSError as error:
                why = why or trouble(error, name)
        return self._note_move(binned, why)

    def _do_open(self, message: dict) -> dict:
        _, _, full = self._place(message.get("at"), "file")
        if kind_of(full) == "other":  # programs and scripts would start
            raise Problem("dawqol only opens songs, MIDI, projects, packs, pictures and texts. “Show” works for all.")
        if is_alias(full):  # with the name of a song, it could still lead to a program
            raise Problem("That’s a link to somewhere else. dawqol leaves those alone.")
        if kind_of(full) in CAREFUL and self._came_in(full):
            self._show(full)
            raise Problem(f"“{os.path.basename(full)}” was added on this page, so it only opens by hand. Your computer shows you where it is.")
        self._start_program(full)
        return {}

    def _do_show(self, message: dict) -> dict:
        self._show(self._place(message.get("at"))[2])
        return {}

    # Coming in

    def _do_put(self, message: dict) -> dict:
        """A part of a file that somebody dropped on the page. "from" is where in the file it belongs, and the answer says how much
        is here ("got"): there the page goes on after a gap. Once the file is whole, the answer says where it is ("at")."""
        number, start = message.get("id"), message.get("from")
        coming = self._coming.get(number)
        if number in self._called_off:
            raise Problem("Called off.")
        if not coming and start:  # the loader was closed meanwhile, or nothing came for long: all of it once more
            return {"got": 0}
        try:
            if not coming:
                coming = self._coming[number] = self._expect(message)
            coming["when"] = time.monotonic()
            if start == coming["got"] and not coming["answer"]:  # not one that's here already, nor one after a gap
                self._take_in(coming, message.get("data"))
        except OSError as error:
            self._leave(number)
            if coming and not os.path.isdir(coming["folder"]):
                raise Problem("The folder that it was going to isn’t there any more.") from error
            raise Problem(trouble(error, os.path.basename(str(message.get("name"))))) from error
        except Exception:
            self._leave(number)
            raise
        return coming["answer"] or {"got": coming["got"]}

    def _expect(self, message: dict) -> dict:
        """A file begins to come in. Until it's whole, it's in its folder under a name that the page doesn't show."""
        name, size = name_of(message.get("name")), message.get("size")
        if "." not in name or name.rpartition(".")[2].lower() not in TAKEN:
            raise Problem(f"dawqol doesn’t take “{name}”, only songs, MIDI, projects, presets, packs, pictures and texts.")
        if type(size) is not int or size < 1:
            raise Problem(f"“{name}” is empty.")
        if size > MOST_IN:
            raise Problem(f"“{name}” is over 1 GB. Copy it on your computer, and it shows up here by itself.")
        if sum(not each["answer"] for each in self._coming.values()) >= MOST_COMING:
            raise Problem("Too many files at once. Try again when some of them are in.")
        location, place, folder = self._way(message.get("at"), message.get("to"))
        part = os.path.join(folder, f"{secrets.token_hex(8)}{PART}")
        if too_long(part) or too_long(os.path.join(folder, name)):
            raise Problem(TOO_DEEP)
        if shutil.disk_usage(folder).free < size + KEEP_FREE:
            raise Problem(f"There isn’t enough room for “{name}” on that drive.")
        open(part, "xb").close()
        return {"location": location["id"], "place": place, "folder": folder, "part": part, "name": name, "size": size, "got": 0, "answer": None}

    def _way(self, at: Any, to: Any) -> Tuple[dict, str, str]:
        """Where a file from the page goes: into the folder that it was dropped on, or into one that came along with it, which is
        made in there."""
        location, place, full = self._place(at, "folder")
        if to in (None, at):
            return location, place, full
        start = f"{place}/" if place else ""
        if not isinstance(to, dict) or to.get("location") != location["id"] or not str(to.get("path")).startswith(start):
            raise Problem("That didn’t work. Try again.")
        for name in str(to["path"])[len(start):].split("/"):
            name = self._name_in({"location": location["id"], "path": f"{place}/{name}" if place else name}, "folder")
            place, new = f"{place}/{name}" if place else name, os.path.join(full, name)
            if too_long(new):
                raise Problem(TOO_DEEP)
            if not os.path.lexists(new):
                os.mkdir(new)
                if self._untag(location, place):
                    self._save()
            full = self._place({"location": location["id"], "path": place}, "folder")[2]
        return location, place, full

    def _take_in(self, coming: dict, data: Any) -> None:
        self._location(coming["location"])  # it may be off the page by now
        part = base64.b64decode(data, validate=True)
        if not part or coming["got"] + len(part) > coming["size"]:
            raise Problem("That didn’t work. Try again.")
        with open(coming["part"], "r+b") as file:  # only for this moment, so that its folder can be renamed meanwhile
            file.seek(coming["got"])
            file.write(part)
        coming["got"] += len(part)
        if coming["got"] == coming["size"]:
            coming["answer"] = self._settle(coming)

    def _settle(self, coming: dict) -> dict:
        """The whole file gets its name. When the very same one is there already, that one stays and this one goes."""
        location, place, folder = self._place({"location": coming["location"], "path": coming["place"]}, "folder")
        name, part = coming["name"], coming["part"]
        old = os.path.join(folder, name)
        same_one = os.path.isfile(old) and os.path.getsize(old) == coming["size"] and is_alike(part, old)
        if same_one:
            drop(part)
        else:
            from_outside(part)
            name = free_name(folder, name)
            if kind_of(name) in CAREFUL:
                self._note_in(part)
            patiently(carry, part, os.path.join(folder, name))
        return {"got": coming["size"], "same": same_one, "at": {"location": location["id"], "path": f"{place}/{name}" if place else name}}

    def _leave(self, number: Any) -> None:
        """A file that's in, or isn't coming any more. What's here of that one goes."""
        coming = self._coming.pop(number, None)
        if coming and not coming["answer"]:
            try:
                drop(coming["part"])
            except OSError:
                pass  # scan() takes it away after a day

    def _came_in(self, full: str) -> bool:
        """Whether a file came in from the page. Its size and time stay wherever it's moved to, until somebody changes it: what a DAW saved is their own."""
        return self.came_in(self._person, full)

    def _note_in(self, full: str) -> None:
        """Remembers that a file came in, for good: its location can go off the list and come back."""
        found = os.stat(full)
        self._came.setdefault(self._person, []).append((found.st_size, int(found.st_mtime)))
        self._save()

    # For the pages that change songs and kits

    def _do_inside(self, message: dict) -> dict:
        """All that's in a folder, however deep, or with "flat" only what's right in it: [its place in there, bytes, when it was
        written]. Folders end with "/". It comes in portions, and "from" is how many of them the page has."""
        full = self._place(message.get("at"), "folder")[2]
        index, start = scan(full, message.get("flat") is not True), message.get("from") if type(message.get("from")) is int else 0
        rows = sorted([[f"{place}/", 0, 0] for place in index.folders] + [[place, size, int(when)] for place, (size, when) in index.files.items()])
        return {"inside": fitting(rows[max(0, start):], 2 * MOST_BYTES), "total": len(rows)}

    def _do_get(self, message: dict) -> dict:
        """A piece of a file. The page checks by its size and time that it's still the one it knows."""
        full, start, size = self._place(message.get("at"), "file")[2], message.get("from"), message.get("size")
        if type(start) is not int or type(size) is not int or start < 0 or not 0 < size <= MOST_PIECE:
            raise Problem("That didn’t work. Try again.")
        found = os.stat(full)
        if only_in_cloud(found):
            raise Problem(ONLY_THERE.format(os.path.basename(full)))
        with open_quietly(full) as file:
            file.seek(start)
            data = file.read(size)
        return {"data": base64.b64encode(data).decode(), "size": found.st_size, "when": int(found.st_mtime)}

    def _do_bytes(self, message: dict) -> dict:
        """New bytes, part by part, for the file that "save" makes of them. They wait here under a number that the page gave them."""
        number, start, data = message.get("id"), message.get("from"), base64.b64decode(message.get("data") or "", validate=True)
        waiting = self._fresh.setdefault(number, {"when": 0.0, "data": bytearray()})
        waiting["when"] = time.monotonic()
        if sum(len(each["data"]) for each in self._fresh.values()) + len(data) > MOST_FRESH:
            self._fresh.pop(number)
            raise Problem("That’s too much at once. Try it with fewer files.")
        if start == len(waiting["data"]):  # not one that's here already, nor one after a gap
            waiting["data"] += data
        return {"got": len(waiting["data"])}

    def _do_save(self, message: dict) -> dict:
        """A file that a page changed or made. It's put together here, out of pieces of an old one ("of"), which never leave this computer,
        and of new bytes: "parts" has [0, from, length] for those of the old one, and [1, from, length] for new ones. "at" is where it
        goes. What's there already goes to the Recycle Bin, once the new one is whole."""
        at, parts, waiting = message.get("at"), message.get("parts") or [], self._fresh.get(message.get("id"))
        fresh = bytes(waiting["data"]) if waiting else base64.b64decode(message.get("data") or "", validate=True)
        if not isinstance(at, dict) or not isinstance(at.get("path"), str) or not parts:
            raise Problem("That didn’t work. Try again.")
        source = self._place(message["of"], "file")[2] if message.get("of") else ""
        name, before, size = self._name_in(at, "file"), os.stat(source) if source else None, sum(part[2] for part in parts)
        if before and (before.st_size, int(before.st_mtime)) != (message.get("size"), message.get("when")):
            raise Problem(f"“{os.path.basename(source)}” changed since you opened it. Open it again.")
        if MAC and before and only_in_cloud(before):  # iCloud makes room for itself, also between opening a file and saving it
            raise Problem(ONLY_THERE.format(os.path.basename(source)))
        if size > len(fresh) + (before.st_size if before else 0) or any(start < 0 or length < 0 or new and start + length > len(fresh) for new, start, length in parts):
            raise Problem("That didn’t work. Try again.")
        only_new = self._only_new(name, source, before is not None and parts == [[0, 0, before.st_size]], fresh)
        came = kind_of(name) in CAREFUL and (not source or self._came_in(source) or any(new and length for new, _, length in parts))  # also a copy of what came in
        parent = {"location": at.get("location"), "path": at["path"].rpartition("/")[0]}
        if at.get("location") == SONGS:
            self._place(at, "file")  # only over itself
        try:
            location, place, folder = self._place(parent, "folder", own=True)
        except Problem:
            location, place, folder = self._way({**parent, "path": ""}, parent)
        full = os.path.join(folder, name)
        there_already = os.path.lexists(full)
        if there_already and (only_new or in_one_form(f"{place}/{name}" if place else name) != in_one_form(at["path"])):  # or it isn't the one that the page means: name_of() made another name of it
            raise Problem(f"There’s a “{name}” in there already.")
        if there_already:
            full = self._place({**parent, "path": f"{place}/{name}" if place else name}, "file")[2]
        part = os.path.join(folder, f"{secrets.token_hex(8)}{PART}")
        if too_long(part) or too_long(full):
            raise Problem(TOO_DEEP)
        if shutil.disk_usage(folder).free < size + KEEP_FREE // 16:
            raise Problem(f"There isn’t enough room for “{name}” on that drive.")
        try:
            with open(part, "xb") as file:
                self._put_together(file, source, parts, fresh)
            if before and mark_of(source) != (before.st_size, before.st_mtime_ns):
                raise Problem(f"“{os.path.basename(source)}” changed while it was saved. Open it again.")
            stamp(part, source, before, 2 if there_already else 0)
            answer = self._put_in_place(location, f"{place}/{name}" if place else name, part, full, there_already, came, message.get("undo"))
        finally:
            if os.path.lexists(part):
                drop(part)
        self._fresh.pop(message.get("id"), None)
        self._tell_songs(full, full)  # it has another size now
        found = os.stat(full)
        return {**answer, "at": {"location": location["id"], "path": f"{place}/{name}" if place else name}, "size": found.st_size, "when": int(found.st_mtime)}

    def _name_in(self, at: dict, what: str) -> str:
        """The name of a file that a page saves, or of a folder on the way to it. One that's there already can have a name that dawqol wouldn't give, like one
        with more than 150 letters, or "Mix 12:24.wav" on a Mac."""
        name = at["path"].rpartition("/")[2]
        try:
            if name:
                self._place(at, what)
                return name
        except Problem:
            pass  # it's a new one
        return (name_of if what == "file" else folder_name_of)(name)

    def _only_new(self, name: str, source: str, as_it_is: bool, fresh: bytes) -> bool:
        """Pages change songs, FL's looks, pictures and the texts of a kit. Everything else they can only copy as it is, or bring in
        like "put" does: then this is true, and nothing may have that name yet."""
        end = os.path.splitext(name)[1].lower()
        if source and end != os.path.splitext(source)[1].lower():
            raise Problem("A file keeps its kind.")
        if as_it_is or end[1:] in CHANGED or end == ".url" and not source and SHORTCUT.fullmatch(fresh):
            return False
        if source or end[1:] not in TAKEN:
            raise Problem(f"dawqol can’t make or change files like “{name}”.")
        return True

    def _put_together(self, file: Any, source: str, parts: List[list], fresh: bytes) -> None:
        old = open_quietly(source) if source else io.BytesIO()
        with old:
            for new, start, length in parts:
                if new:
                    file.write(fresh[start:start + length])
                    continue
                old.seek(start)
                while length:
                    piece = old.read(min(length, CHUNK))
                    if not piece:
                        raise Problem(f"“{os.path.basename(source)}” changed since you opened it. Open it again.")
                    file.write(piece)
                    length -= len(piece)

    def _put_in_place(self, location: dict, place: str, part: str, full: str, there_already: bool, came: bool, undo: Any) -> dict:
        """came: whether it's something that came in from the page. undo: as in _note_move."""
        if there_already and is_alike(part, full):
            return {}  # nothing in it is new
        if came:
            self._note_in(part)
        if not there_already:
            patiently(carry, part, full)
            return {}
        there = self._to_bin(full, {})
        try:
            patiently(carry, part, full)
        except OSError:
            if there:
                self._put_back(there, full)
            raise
        if not there:
            return {}
        return {"undo": self._note_move([(os.path.basename(full), self._as_before, (location["id"], place, there))], "", undo)["undo"]}

    def _as_before(self, number: int, place: str, there: str) -> None:
        """A saved file goes to the Recycle Bin, and the one from before comes out of it."""
        full = self._place({"location": number, "path": place}, "file")[2]
        if MAC:
            return self._as_before_on_a_mac(full, there)
        after = self._to_bin(full, {})
        try:
            self._put_back(there, full)
        except OSError:
            if after:
                self._put_back(after, full)
            raise
        self._tell_songs(full, full)

    def _as_before_on_a_mac(self, full: str, there: str) -> None:
        """In case macOS lets nothing out of its Trash, both would be in there. So the newer one waits beside its place until the other one is back."""
        folder, name = os.path.split(full)
        aside = os.path.join(folder, free_name(folder, name))
        with self._hands:
            system.rename(full, aside)
        try:
            self._put_back(there, full)
        except OSError:
            system.rename(aside, full)
            raise
        self._tell_songs(full, full)
        try:
            self._to_bin(aside, {})
        except (Problem, OSError) as error:  # everything is there, and that's what counts
            log.warning("The newer one stays beside it (%s)", error)

    # Sending

    def _do_send(self, message: dict) -> dict:
        """Takes files into a send's tray on dawqol.com. "own": the send was made for them, and waits until they're in. A folder
        goes as a ZIP, so that what's in it stays together."""
        files, send, number = [], message.get("send"), message.get("ask")
        if number in self._called_off:
            raise Problem("Called off.")
        if number in self._going:  # the page asks again, and the loader was closed in between
            return {}
        if type(send) is not int:
            raise Problem("That send isn’t there any more.")
        for item in message.get("items") or ():
            location, place, full = self._place(item)
            name, mark = in_one_form(os.path.basename(full)) if place else as_folder(location["name"]), mark_of(full)
            if os.path.isdir(full):
                under = f"{place}/" if place else ""
                size = sum(each[0] for inner, each in self._indexes.get(location["id"], Index()).files.items() if inner.startswith(under))
                if size > MOST_IN:
                    raise Problem(f"“{name}” is over 1 GB, too much for one ZIP. Send what’s in it in parts.")
                files.append({"path": full, "name": f"{name}.zip", "mark": None, "row": None, "up": False, "folder": True, "size": size, "zip": "", "inner": bool(place)})  # inner: what's beside a whole location wasn't let in
                continue
            if not mark or not mark[0]:
                raise Problem(f"“{name}” is empty.")
            files.append({"path": full, "name": name, "mark": mark, "row": None, "up": False})  # row: its number on dawqol.com
        if not files:
            raise Problem("Pick the files first.")
        job = {"id": number, "send": send, "own": message.get("own") is True, "files": len(files), "size": size_of(files), "sent": 0, "step": "waiting", "why": ""}
        self._line_up({"person": self._person, "when": time.time(), "job": job, "files": files})
        self._tell_jobs()
        return {}

    def _line_up(self, send: dict) -> None:
        job, over = send["job"], len(self._jobs) + 1 - MOST_JOBS
        old = [each["id"] for each in self._jobs if each["step"] not in ON_ITS_WAY][:max(0, over)]
        self._jobs = [*(each for each in self._jobs if each["id"] not in old), job]
        for number in old:
            self._going.pop(number, None)
        self._going[job["id"]] = send
        if job["step"] == "waiting":
            self._uploads.put((send, self._token, self._login))
        self._note_sends()

    def _do_stop(self, message: dict) -> dict:
        """command() has stopped it already, so it only goes off the list. Also one that failed, once somebody has read why."""
        if any(job["id"] == message.get("id") and job["step"] == "done" for job in self._jobs):
            raise Problem("It was all up already.")
        self._leave(message.get("id"))  # when it's the number of a file that comes in
        self._jobs = [job for job in self._jobs if job["id"] != message.get("id")]
        if self._going.pop(message.get("id"), None):
            self._note_sends()
        self._tell_jobs()
        return {}

    def _tell_jobs(self) -> None:
        if self.overview:
            self.overview = {**self.overview, "jobs": [dict(job) for job in self._jobs]}
            self.on_change()

    # The uploads' own thread

    def _run_uploads(self) -> None:
        system.thread_reads(system.FROM_CLOUD, FETCHES)
        while not self._stopping.is_set():
            waiting = self._uploads.get()
            if waiting is None:
                return
            send, token, login = waiting
            job, files, why = send["job"], send["files"], ""

            def on() -> bool:  # not only by its step: that may get its next one in the very moment that command() says "stopped"
                return job["step"] in ON_ITS_WAY and job["id"] not in self._called_off and self._login is login and not self._stopping.is_set()

            try:
                for file in files:
                    if on() and file.get("folder") and not file["up"]:
                        self._pack(job, files, file, on)
                    if on() and not file["up"]:
                        job["step"] = "sending"
                        self._upload(job, file, token, on)
                if on():  # dawqol.com lets the send go, if it waits for them
                    answer = self._patient(lambda: self._http(token, "/connect/files/go", json.dumps({"send_id": job["send"], "files": [file["row"] for file in files]}).encode()), on)
                    if answer.get("result") != "ok":
                        raise Problem("The files are up, but the send didn’t start. Look at it under Send.")
            except Problem as problem:
                why = str(problem)
            except Exception:
                log.exception("Files for Send didn't go up")
                why = "That didn’t work. Try again."
            up = sum(file["up"] for file in files)
            if why and 0 < up < len(files) and not job["own"]:
                why += f" {up} of the {len(files)} files {'is' if up == 1 else 'are'} in that send already."
            if on():
                job.update(step="failed" if why else "done", why=why)
            elif job["id"] in self._called_off:
                job["step"] = "stopped"
            if job["step"] not in ON_ITS_WAY:
                drop_zips(files)
            if job["step"] in ("done", "stopped"):  # else it goes on when the loader starts again, or somebody reads why it didn't work
                self._going.pop(job["id"], None)
            self._note_sends()
            self._queue.put(self._tell_jobs)

    def _pack(self, job: dict, files: List[dict], file: dict, on: Callable[[], bool]) -> None:
        """Makes the ZIP of a folder, right before it goes up. It's gone again after that."""
        if file["zip"] and file["mark"] and mark_of(file["zip"]) == file["mark"]:
            return  # it was done when the loader was closed
        drop_zips([file])
        name, index, room = file["name"][:-4], scan(file["path"], bundles=True), self._path.with_name("sending")
        size = sum(each[0] for each in index.files.values())
        if not on():  # looking through a big folder takes a while
            return
        if only_in_icloud(file["path"]):  # a ZIP without that song would look whole
            raise Problem(ONLY_THERE.format(only_in_icloud(file["path"])))
        if not index.files:
            raise Problem(f"There are no files in “{name}”.")
        odd = next((part for place in (*index.folders, *index.files) for part in place.split("/") if out_of_reach(part)), "")
        if odd:
            raise Problem(out_of_reach(odd))
        if size > MOST_IN or index.full:
            raise Problem(f"“{name}” is too much for one ZIP. Send what’s in it in parts.")
        room.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(room).free < size + KEEP_FREE:
            raise Problem(f"There isn’t enough room on this computer to make a ZIP of “{name}”.")
        file.update(zip=str(room / f"{secrets.token_hex(8)}.zip"), mark=None, size=size, row=None)
        job.update(step="packing", sent=0, size=size)
        self._note_sends()
        try:
            with zipfile.ZipFile(file["zip"], "x", strict_timestamps=False) as pack:  # as it is: sound hardly gets any smaller
                filled = {each.rpartition("/")[0] for each in (*index.files, *index.folders)}
                names = for_windows([name, *(f"{name}/{place}" for place in (*index.folders, *index.files))])
                beside = cover_beside(file["path"], name, list(index.files)) if file.get("inner") and names[name] == name else ""
                if beside:
                    pack.write(beside, f"{os.path.splitext(name)[0]}.nfo")
                for place in index.folders:
                    if place not in filled:
                        pack.writestr(names[f"{name}/{place}"] + "/", b"")
                for place in sorted(index.files, key=str.casefold):
                    if on():
                        fetch(os.path.join(file["path"], *place.split("/")))
                    if not on():
                        return
                    with self._hands:  # the folder may be somewhere else by now
                        full = os.path.join(file["path"], *place.split("/"))
                        before = mark_of(full)
                        with pack.open(zipfile.ZipInfo.from_file(full, names[f"{name}/{place}"], strict_timestamps=False), "w") as out, open(full, "rb") as source:
                            shutil.copyfileobj(source, out, CHUNK)
                    if mark_of(full) != before:
                        raise Problem(f"“{os.path.basename(full)}” changed while it was packed. Send “{name}” again once it’s done.")
                    job["sent"] += before[0]
                    self._queue.put(self._tell_jobs)
        except OSError as error:
            raise Problem(trouble(error, os.path.basename(str(error.filename or name)))) from error
        file["mark"] = mark_of(file["zip"])
        job.update(sent=size_of([each for each in files if each["up"]]), size=size_of(files))
        self._note_sends()

    def _upload(self, job: dict, file: dict, token: str, on: Callable[[], bool]) -> None:
        name, size, at, base = file["name"], file["mark"][0], 0, job["sent"]
        fetch(file.get("zip") or file["path"])
        try:
            part = self._piece(file, at)  # before anything else: it may still be being written
            if file["row"] is None:
                begun = self._patient(lambda: self._http(token, "/connect/files/start", json.dumps({"send_id": job["send"], "name": name, "size": size}).encode()), on)
                if on() and begun.get("result") != "ok":
                    raise Problem(REFUSED.get(begun.get("result"), "dawqol.com didn’t take it. Is the send still there?"))
                file["row"] = begun.get("id")
                self._note_sends()
            while on():
                answer = self._patient(lambda: self._http(token, f"/connect/files/part?id={file['row']}&at={at}", part, "application/octet-stream"), on)
                if not on():
                    return
                if answer.get("result") not in ("ok", "done", "elsewhere") or type(answer.get("received")) is not int:
                    raise Problem("dawqol.com didn’t take it. Is the send still there?")
                at = answer["received"]  # elsewhere: an answer got lost or the loader was closed, and it says where to go on
                job["sent"] = base + at
                self._queue.put(self._tell_jobs)
                if at >= size:
                    file["up"] = True
                    return self._note_sends()
                part = self._piece(file, at)
        except OSError as error:
            raise Problem(trouble(error, name)) from error

    def _piece(self, file: dict, at: int) -> bytes:
        """The next part of a file. It's only open for this moment, so that a DAW can write it and people can move it meanwhile."""
        with self._hands, open(file.get("zip") or file["path"], "rb") as source:
            source.seek(at)
            part = source.read(CHUNK)
            found = os.fstat(source.fileno())
        if (found.st_size, found.st_mtime_ns) != file["mark"] or not part:
            raise Problem(f"“{file['name']}” changed after you sent it. Send it again once it’s done.")
        return part

    def _patient(self, ask: Callable[[], dict], on: Callable[[], bool]) -> dict:
        """Asks again when the connection breaks off."""
        for wait in (1, 3, 8, 20, None):
            try:
                return ask() if on() else {}
            except (OSError, ValueError) as error:
                log.info("dawqol.com didn't take a part of a file (%s)", error)
                if wait is None or not on():
                    raise Problem(OFFLINE) from None
                self._stopping.wait(wait)
        return {}


DOS = {"look", "lengths", "inside", "get", "bytes", "save", "pick", "make", "cancel", "forget", "tag", "folder", "move", "rename", "undo", "trash", "open", "show", "put", "send", "stop"}
CHANGES = {"forget", "tag", "folder", "move", "rename", "undo", "trash"}


# ---------- Moving ----------

def size_of(files: List[dict]) -> int:
    """What the files of a send have together. A folder's ZIP isn't there yet at first."""
    return sum(file["mark"][0] if file["mark"] else file["size"] for file in files)


def cover_beside(folder: str, name: str, places: List[str]) -> str:
    """The .nfo that FL Studio takes a kit's cover from, or nothing: it's beside the folder, "Night.nfo" for "Night" and "Night v1.nfo" for "Night v1.5".
    It's only the kit's own when its picture is one of the files in there (places). nfoName() and readNfo() in site/kits/nfo.js read it the same way."""
    path, picture = os.path.join(os.path.dirname(folder), f"{os.path.splitext(name)[0]}.nfo"), ""
    if not os.path.isfile(path) or not same(os.path.realpath(path), path) or os.path.getsize(path) > MOST_NFO:
        return ""
    fetch(path)
    with open_quietly(path) as file:
        data = file.read()
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252", "replace")
    for line in text.splitlines():
        key, _, value = line.partition("=")
        if key.strip().lower() == "bitmap" and value.strip():
            picture = value.strip().replace("\\", "/")
    return path if spelled(picture) in (spelled(f"{name}/{place}") for place in places) else ""


def drop_zips(files: List[dict]) -> None:
    for file in files:
        if file.get("zip"):
            try:
                os.remove(file["zip"])
            except OSError:
                pass  # it's gone already, or _sweep takes it away
            file["zip"] = ""


def mark_of(path: str) -> Optional[Tuple[int, int]]:
    """A file's size and time. They change when somebody writes into it."""
    try:
        found = os.stat(path)
        return found.st_size, found.st_mtime_ns
    except OSError:
        return None


def is_alike(new: str, old: str) -> bool:
    """Whether two files have the same in them. A Mac would download the whole old one for that when it's only in a cloud, and so it counts as another one."""
    return not (MAC and only_in_cloud(os.stat(old))) and filecmp.cmp(new, old, shallow=False)


def fetch(path: str) -> None:
    """Gets a file that's only in a cloud onto a Mac: whoever reads a byte of one waits until all of it is there. That can take minutes, so it's done before
    anybody holds on to the files (_hands), or nothing could be moved or deleted meanwhile."""
    try:
        if MAC and only_in_cloud(os.stat(path)):
            with open(path, "rb") as file:
                file.read(1)
    except FileNotFoundError:
        pass  # it was moved in this moment. Whoever reads it now looks where it is
    except OSError as error:
        log.warning("A file couldn't be downloaded from its cloud (%s)", error)
        raise Problem(ONLY_THERE.format(os.path.basename(path))) from error


def is_locked(path: str) -> bool:
    """Whether somebody ticked "Locked" in Finder's "Get Info". Then nobody can rename, move or delete it."""
    try:
        return MAC and bool(getattr(os.lstat(path), "st_flags", 0) & (stat.UF_IMMUTABLE | stat.SF_IMMUTABLE))
    except OSError:
        return False


def is_alias(path: str) -> bool:
    """Whether it's what Finder calls an alias: a file that leads somewhere else, whatever its name says."""
    return bool(int.from_bytes(system.note_of(path, "com.apple.FinderInfo")[8:10], "big") & 0x8000)  # kIsAlias in the file's Finder flags


def not_shown(names: List[str]) -> str:
    """What to say about a folder that only looks empty on the page."""
    if not MAC:
        return f"There’s still something hidden in it: “{names[0]}”. “{system.IN_ITS_FOLDER}” gets you there."
    name = next((name for name in names if not name.startswith(".")), "")  # a song of Logic, say. Finder shows those
    if name:
        return f"There’s still something in it that dawqol doesn’t show: “{name}”. “{system.IN_ITS_FOLDER}” gets you there."
    return f"There’s still something hidden in it: “{names[0]}”. “{system.IN_ITS_FOLDER}” gets you there, and pressing ⌘, ⇧ and . together shows it."


def node_of(path: str) -> Optional[str]:
    """The number that the drive gave a folder. It stays when the folder is renamed or moved on that drive."""
    try:
        found = os.stat(path)
        # A Mac numbers its drives anew each time it starts. What stays is where they show up, also when somebody picked a link that leads there
        return f"{drive_of(os.path.realpath(path)) if MAC else found.st_dev}:{found.st_ino}" if found.st_ino else None
    except OSError:
        return None


def free_name(folder: str, name: str, of_folder: bool = False) -> str:
    """The name, or "name (2)" when there's one already. A folder like "Kit v1.5" has no ending, but for those that are one thing for a program."""
    stem, end = os.path.splitext(name) if not of_folder or name.lower().endswith(BUNDLES) else (name, "")
    number, free = 2, name
    while taken(os.path.join(folder, free)):
        free, number = f"{stem} ({number}){end}", number + 1
    return free


def patiently(do: Callable, *what: Any) -> Any:
    """Windows and virus scanners hold on to a file for a moment when it was just written."""
    for wait in (0.1, 0.3, 1, 2):
        try:
            return do(*what)
        except PermissionError:
            time.sleep(wait)
    return do(*what)


def from_outside(path: str) -> None:
    """Marks a file as browsers mark their downloads: Windows and macOS warn then, before a program from inside of a pack starts."""
    system.mark_download(path)


def stamp(path: str, source: str, before: Optional[os.stat_result], later: int) -> None:
    """A file that was made of another one keeps its time: a song with a new title wasn't rendered today. When it takes the old one's
    place it's two seconds later, so that programs which look for changes find it. A mark from its download stays too, and so does what
    somebody gave it in Finder."""
    if not before:
        return from_outside(path)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + later * 10 ** 9))
    mark = system.download_mark(source)
    if mark:
        system.mark_download(path, mark)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + later * 10 ** 9))
    if MAC:
        for name in OF_FINDER:
            note = system.note_of(source, name)
            if note:
                system.note_down(path, name, note)
        try:  # last, because one that nobody may write into takes no notes
            os.chmod(path, before.st_mode & 0o777)  # who else on this Mac may read and change it
        except OSError:
            pass  # not every drive can keep that


def drop(path: str) -> None:
    """Deletes a file for good, also one that's marked as read-only."""
    try:
        os.remove(path)
    except PermissionError:
        mode = os.stat(path).st_mode
        if mode & stat.S_IWRITE:
            raise
        os.chmod(path, mode | stat.S_IWRITE)
        try:
            os.remove(path)
        except OSError:
            os.chmod(path, mode)
            raise


def in_icloud(path: str) -> str:
    """Which of iCloud's folders something is in, or nothing."""
    return next((each for each in ICLOUD if inside(path, os.path.realpath(Path.home() / each))), "")


def only_in_icloud(folder: str) -> str:
    """The first song in a folder that's only in iCloud (GHOST), or nothing. Newer Macs get such a song when somebody reads it, or moves its folder away
    (vfs_syscalls.c: "or has a dataless descendent")."""
    if GHOSTS and in_icloud(folder):
        for _, _, names in os.walk(folder):
            for ghost in filter(None, map(GHOST.fullmatch, names)):
                return in_one_form(ghost[1])
    return ""


def carry(old: str, new: str) -> None:
    """Moves something without ever writing over anything. To another drive, the old file only goes once the new one is whole."""
    if taken(new, old):
        raise FileExistsError(errno.EEXIST, "there is one already", new)
    if GHOSTS and in_icloud(new) not in (ICLOUD[0], in_icloud(old)) and only_in_icloud(old):  # iCloud takes away what leaves it, and the small files lead nowhere then
        raise Problem(ONLY_THERE.format(only_in_icloud(old)))
    try:
        return system.rename(old, new)
    except OSError as error:
        if error.errno != errno.EXDEV and getattr(error, "winerror", 0) != 17:
            raise
    if os.path.isdir(old):
        raise Problem("That’s on another drive. Move the files in it instead of the whole folder.")
    if is_locked(old):  # its copy would be too, and nobody could give that its name or take it away again
        raise PermissionError(errno.EPERM, "it's locked", old)
    part, before = os.path.join(os.path.dirname(new), f"{secrets.token_hex(8)}{PART}"), mark_of(old)
    try:
        system.copy(old, part)
        if os.path.getsize(part) != os.path.getsize(old):
            raise OSError(errno.EIO, "the copy isn't whole", new)
        if mark_of(old) != before:  # a render that ended meanwhile: the copy has its beginning from before
            raise Problem(f"“{os.path.basename(old)}” changed while it was copied. Move it again once it’s done.")
        system.rename(part, new)
        try:
            drop(old)
        except OSError:
            if os.path.lexists(old):  # it's in use: then it stays where it was, and only there
                drop(new)
                raise
    finally:
        if os.path.lexists(part):
            drop(part)


def mac_trouble(error: OSError, name: str) -> str:
    """What only goes wrong on a Mac, or nothing. macOS says "operation not permitted" (EPERM) for what the person didn't allow, and "permission
    denied" when a file belongs to somebody else."""
    what, paths = f"“{name}”" if name else "that", [str(path) for path in (error.filename, error.filename2) if path]
    if isinstance(error, StaysInBin):
        there, folder, name = os.path.basename(paths[0]), os.path.dirname(paths[1]), os.path.basename(paths[1])
        return f"macOS didn’t let dawqol take “{name}” out of the Trash. Open the Trash and drag {'it' if there == name else f'“{there}”'} back into “{called(folder)}”."
    if isinstance(error, NoProgram):
        return f"No app on this Mac opens {what if name else 'files like that'}."
    if isinstance(error, PermissionError):
        locked = next((each for path in paths for each in (path, os.path.dirname(path)) if is_locked(each)), "")
        if locked:
            return f"“{called(locked)}” is locked. Switch that off in Finder, under “Get Info”, then try again."
        if error.errno == errno.EPERM:
            return f"macOS doesn’t let dawqol use {what}. Allow it in {MAY_LOOK}, then try again."
        return f"Your account on this Mac isn’t allowed to do that{f' with {what}' if name else ''}."
    if error.errno == errno.EROFS:
        return "This Mac can only read that drive, so nothing on it can be changed. That’s normal for drives in Windows’ own format (NTFS)."
    if error.errno == errno.ENAMETOOLONG:
        return TOO_DEEP if any(map(too_long, paths)) else "That name is too long."
    return ""


def trouble(error: OSError, name: str = "") -> str:
    what = f"“{name}”" if name else "That"
    why = mac_trouble(error, name) if MAC else ""
    if why:
        return why
    if getattr(error, "winerror", 0) in (32, 33) or isinstance(error, PermissionError):
        return f"{what} is open in another program, or Windows doesn’t let dawqol change it. Close it there and try again."
    if error.errno == errno.ENOSPC or getattr(error, "winerror", 0) == 112:
        return "That drive is full."
    if getattr(error, "winerror", 0) == 206 or isinstance(error, FileNotFoundError) and any(too_long(str(path or "")) for path in (error.filename, error.filename2)):
        return TOO_DEEP  # Windows only says that it can't find it
    if isinstance(error, FileNotFoundError):
        return f"{what} isn’t there any more."
    if isinstance(error, FileExistsError):
        return "There’s something with that name already."
    return f"{what} didn’t work. Try again."
