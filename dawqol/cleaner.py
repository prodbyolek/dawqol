"""The Cleaner: finds copies, ZIPs that are unpacked already, broken files and files that nobody used for long, and takes away what
somebody approved.

The page (/app/cleaner) asks over the live connection, and this does it. The messages are described in api/cleaning.py. What a
file has to pass before it goes:

1. Only folders that were picked in a window on this computer are searched, and never those of Windows, macOS, programs or plugins.
2. Only sounds, MIDI, projects, packs, pictures, texts and leftovers can be found. Files that dawqol doesn't know never are, nor
   are hidden files, links, and files that are only in a cloud.
3. The site can't name a file. It only knows the numbers that a search gave to what it found, and no two searches give the same
   ones.
4. Nothing goes without a plan: the page says what was picked, this counts it and says what to think about, and only that plan,
   once and within ten minutes, can be approved. Used samples, projects, own recordings and most of a folder need a yes of their
   own.
5. Before anything goes, all projects are looked at again: what one of them started to need since the search stays.
6. Right before each file goes it's looked at again too: still in its folder, unchanged, not open in another program, still broken
   or unused. For a copy, another one that stays is compared with it byte by byte. One copy always stays, unless all of them were
   picked as old or broken. For a ZIP, all that was unpacked is read once more.
7. Everything goes to the Recycle Bin, or to the Trash on a Mac, and only what still fits in: Windows would delete the rest for
   good (bin.py). It can be put back from here.

All of that happens on this computer. What the page shows only passes through dawqol.com, which keeps none of it. Here, each
dawqol account has its own: the folders and what's protected in cleaner.json, and in the folder "cleaned" what was cleaned and
what was read in the files (readings.py). What a search found is only in memory.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import queue
import re
import secrets
import struct
import sys
import threading
import time
from collections import Counter, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from . import bin as recycle
from . import checks, cleaned, packs, places, readings, system
from .bin import Bin
from .checks import NOT_HERE, Stopped, open_quietly
from .cleaned import Cleaning, Gone
from .config import data_dir
from .folders import CAREFUL, NOT_IN_NAMES, Problem, fitting, inside, real_path, same, show, start_program, trouble, why_not
from .results import CHANGED, Filter, Guard, Results
from .search import (ACCOUNT, BACKUP, DAY, DAYS, HARMLESS, HIDDEN, IN_CLOUDS, LISTS, LOOKED_AFTER, MATTERS, MOST_FILES, PASSING, PROGRAM, Folder, Found, Item, Search, alike, beside,
                     called, entries_of, is_left, kept_as, last_use, marks_of, node_of, noted_use, tracks_opening, why_shut)

log = logging.getLogger(__name__)

WATCHED = 75  # seconds that a page's "watch" lasts. It asks again every 30
LONG = 60  # seconds after which somebody does something else until a search is done
KEPT = 3600  # seconds that what was found stays in memory once nobody looks at it any more
MOST_FOLDERS, MOST_PROTECTED, MOST_HISTORY = 12, 500, 100
MOST_KEPT = 100_000  # files in all of the history
PLAN_LASTS = 600
LOOK_AGAIN = 60  # seconds until a cleaning reads the songs once more: people go on working meanwhile
TRIES = 10  # with a second between them, for a song that can't be read right now
BIN_ASKED = 5  # seconds that an answer of Windows about its Recycle Bin counts: others put things in there too
FEWEST_DAYS, MOST_DAYS = 30, 3650
CLOUD = re.compile(r"(^|/)(onedrive|dropbox|google ?drive|icloud ?drive|icloud|nextcloud|owncloud|pcloud ?(drive|sync)?|proton ?drive|mega(sync)?|box( sync)?|creative cloud files|syncthing"
                   r"|resilio sync|(my|shared) drives?|mój dysk|meine ablage|mon drive|mi unidad|il mio drive|meu drive|o meu disco|mijn drive)( ?[-(][^/]*)?(?=/|$)")
SURE = ("used", "projects", "own", "most")  # what needs a yes of its own
NOTHING = {"folders": [], "reads": [], "protected": [], "days": DAYS}
NO_BIN = "Its drive has no Trash, and dawqol never deletes for good." if system.MAC else "Its drive has no Recycle Bin, or one that’s too small for it. dawqol never deletes for good."
FULL_BIN = f"The {system.BIN} is full. Empty it, then clean again."
SHUT_BIN = "macOS doesn’t let dawqol take this out of the Trash. You can do that yourself in Finder, or allow dawqol in System Settings › Privacy & Security › Full Disk Access."
AWAY = "“{}” isn’t there right now. If it’s on another drive, connect it first."
SOMEBODY = re.compile(r"(/Users/)(?!Shared(/|$))[^/]+", re.I)  # on a Mac: another account there, or one on a drive from another Mac


def in_cloud(path: str) -> bool:
    """Whether a folder is one that a cloud keeps the same on several computers: what goes here goes there too."""
    return bool(CLOUD.search(alike(path).replace("\\", "/")) or system.MAC and IN_CLOUDS.search(path + "/"))


def in_icloud(path: str) -> bool:
    """Whether iCloud does that with a folder whose path doesn't say so: many Macs keep their Documents and their Desktop there."""
    if not system.MAC:
        return False
    try:
        from Foundation import NSURL, NSURLIsUbiquitousItemKey

        return bool(NSURL.fileURLWithPath_(path).getResourceValue_forKey_error_(None, NSURLIsUbiquitousItemKey, None)[1])
    except Exception as error:  # then nobody hears about it, as with a cloud that dawqol doesn't know
        checks.say_once(f"This Mac doesn't say what's in iCloud ({type(error).__name__})")
        return False


def shown(path: str) -> str:
    """A path for the page, without the name of somebody's account on this computer: that's often their real one."""
    home = str(Path.home())
    if not system.MAC:
        return "…" + path[len(home):] if inside(path, home) else path
    if inside(path, home):  # an "é" in it can be one letter here and two there
        path = "/".join(["…", *path.split("/")[home.count("/") + 1:]])
    return SOMEBODY.sub(r"\1…", ACCOUNT.sub(r"\1", path))


def drive_name(drive: str) -> str:
    """What the page calls a drive."""
    return "this Mac" if system.MAC and drive == "/" else os.path.basename(drive) if system.MAC else drive


def as_written(path: str) -> str:
    """A path with the names that things really have on the drive. On Windows os.path.realpath says that already, but on a Mac "KICK.wav" stays
    "KICK.wav" for it, also when it's called "kick.wav" there."""
    found = "/"
    for part in path.split("/")[1:] if system.MAC else ():
        there = os.path.join(found, part)
        told = checks.told(there, checks.ITS_NAME)
        if len(told) > 8:
            start, length = struct.unpack_from("=iI", told)
            name = told[start:start + length].rstrip(b"\0").decode("utf-8", "replace")
            there = os.path.join(found, name) if system.key(name) == system.key(part) else there  # a drive itself can have another name than its folder in /Volumes
        found = there
    return found if system.MAC else path


def parts_of(at: Any) -> List[str]:
    """The names on the way to a folder in one of the locations. None of them may lead out of that."""
    if not isinstance(at, dict) or not isinstance(at.get("path"), str):
        raise Problem("That folder isn’t there any more.")
    parts = at["path"].split("/") if at["path"] else []
    if any(part in ("", ".", "..") or ("\0" in part if system.MAC else NOT_IN_NAMES.search(part)) or sys.platform == "win32" and part[-1] in ". " for part in parts):
        raise Problem("That folder isn’t there any more.")
    return parts


def equal(one: str, other: str, on: Callable[[], None]) -> bool:
    with open_quietly(one) as first, open_quietly(other) as second:
        most = min(4 * checks.PIECE, os.fstat(first.fileno()).st_size + 1)  # a lot, because a hard disk goes back and forth between the two each time
        while True:
            piece = first.read(most)
            if piece != second.read(most):
                return False
            if not piece:
                return True
            on()


def program_in(path: str) -> str:
    """A file right in a folder that says it's a program's or a plugin's. In Downloads there's one now and then."""
    if os.path.basename(path).lower() in PASSING:
        return ""
    with os.scandir(path) as entries:
        return next((entry.name for entry in entries if PROGRAM.search(entry.name)), "")


class Room:
    """What still fits into the Recycle Bins, or whether there's a Trash on a Mac's drives."""

    def __init__(self, bin_of: Callable[[str], Bin]):
        self._bin_of = bin_of
        self._bins: Dict[str, Tuple[float, Bin, int]] = {}  # drive -> when it was asked, its answer, what came in since

    def add(self, path: str, size: int) -> str:
        """Counts a file in, or says why it can't go there."""
        drive = system.drive_of(path) if system.MAC else os.path.normcase(os.path.splitdrive(path)[0])
        asked, there, added = self._bins.get(drive) or (0.0, None, 0)
        if not there or time.monotonic() - asked > BIN_ASKED:
            began, there, added = time.monotonic(), self._bin_of(path), 0
            asked = time.monotonic() + 9 * (time.monotonic() - began)  # with thousands of things in it Windows needs seconds. That's a tenth of the time at most
        why = NO_BIN if not there.most or size > there.most else FULL_BIN if added + size > there.free else ""
        self._bins[drive] = asked, there, added if why else added + size
        return why


@dataclass
class Job:
    """What takes long: searching, cleaning, putting back."""
    id: int = 0  # so that the page can tell two short ones apart
    what: str = ""  # "scan", "clean" or "undo"
    step: str = ""
    done: int = 0
    total: int = 0
    why: str = ""
    stop: threading.Event = field(default_factory=threading.Event)


@dataclass
class Plan:
    id: int
    until: float
    picked: Dict[int, str]  # number -> the list it was picked in
    paths: Set[str]  # of all of those
    used: Set[int]  # the ones that were known to be used when it was made
    sure: Set[str]  # what needs a yes


class Cleaner:
    """pick(title, done) and unpick() are the File manager's window for a folder. known(person) lists that person's folders in it,
    came_in(person, path) knows whether a file came in from its page, open_daws() the names of the DAWs that are open, and say(title, text) shows a message on this computer."""

    def __init__(self, pick: Callable[[str, Callable[[str], None]], None], unpick: Callable[[], None] = lambda: None, known: Callable[[str], List[dict]] = lambda person: [],
                 path: Optional[Path] = None, bin_of=recycle.bin_of, bin_it=recycle.bin_it, put_back=recycle.put_back, show_bin=recycle.show_bin,
                 start_program=start_program, show=show, daw_places=places.daw_places, open_daws: Callable[[], List[str]] = lambda: [],
                 say: Callable[[str, str], None] = lambda title, text: None, came_in: Callable[[str, str], bool] = lambda person, path: False):
        self.on_change: Callable[[], None] = lambda: None
        self.tell: Callable[[dict], None] = lambda message: None
        self._pick, self._unpick, self._known, self._came_in = pick, unpick, known, came_in
        self._path = path or data_dir() / "cleaner.json"
        self._bin_of, self._bin_it, self._put_back, self._show_bin = bin_of, bin_it, put_back, show_bin
        self._start_program, self._show, self._daw_places, self._open_daws, self._say = start_program, show, daw_places, open_daws, say
        self._queue: "queue.Queue" = queue.Queue()
        self._work: "queue.Queue" = queue.Queue()
        self._wanted = ""  # whose folders these are from now on. The rest follows a moment later
        self._view: Optional[Tuple[str, dict]] = None  # what the page shows, and whose it is
        self._watched_until = 0.0
        self._lock = threading.RLock()  # around all that's below
        self._kept, self._unsaved = {}, False  # it's read on its own thread, see _run
        self._person = ""
        self._newest = 0  # the number of the last folder that was added
        self._numbered = 0  # and of the last thing that was protected
        self._history: List[Cleaning] = []
        self._guard = Guard()  # what's protected
        self._results = Results(Found(), self._guard)
        self._revision = int(time.time() * 1000)  # of the lists. One higher with every change, and never one that was there before
        self._plan: Optional[Plan] = None
        self._job = Job()
        self._result: Optional[dict] = None  # of the last cleaning
        self._away: Set[str] = set()  # folders and protected things that aren't there: their drive is unplugged, say
        self._no_bin: Set[str] = set()  # folders whose drive has no Recycle Bin
        self._synced: Set[str] = set()  # folders in iCloud that don't look like it
        self._tracks = True  # whether it's noted when files are opened, on all of their drives
        self._chosen: Set[str] = set()  # folders that somebody uses somewhere, here or in another program
        self._looking = False
        self._picking: Optional[dict] = None  # the question that opened the window
        self._opened: "deque" = deque(maxlen=10)  # when a file, Explorer or the Recycle Bin was opened, the last times
        self._cache: dict = {}  # what was read, see readings.py
        self._stopping = threading.Event()
        self._threads = [threading.Thread(target=self._run, name="cleaner", daemon=True), threading.Thread(target=self._run_work, name="cleaner-work", daemon=True)]

    # Called from other threads. None of these ever waits

    def start(self) -> None:
        for thread in self._threads:
            thread.start()

    def stop(self) -> None:
        self._stopping.set()
        self._queue.put(None)
        self._work.put(None)
        for thread in self._threads:
            if thread.is_alive():
                thread.join(timeout=5)

    def use(self, person: Any) -> None:
        """Whose folders these are: a dawqol account's number. Nobody's (None) once they logged out."""
        self._wanted = wanted = str(person) if type(person) is int else ""
        if wanted != self._person:
            self._job.stop.set()  # right away: what's waiting in front of this can take long
        self._queue.put(lambda: self._use(wanted))

    def command(self, message: dict) -> None:
        """What a page asks. Whose page that is isn't up to the message, and neither is what somebody picked in the window here."""
        if message.get("do") == "stop" and self._wanted == self._person:
            self._job.stop.set()
        self._put(self._handle, message)

    @property
    def overview(self) -> Optional[dict]:
        """What the page shows all the time. Nothing while no page is open."""
        person, view = self._view or ("", None)
        return view if view and person == self._wanted and time.monotonic() < self._watched_until else None

    @property
    def busy(self) -> bool:
        """An update of the loader waits for this: something goes on that takes long, or there are lists that somebody goes through. Those are
        only in memory, see _rest, and their page doesn't watch while something else is in front of it."""
        return self._job.step in BUSY or bool(self._picking or self._results.found.when)

    # What the page shows

    def _changed(self, anyway: bool = False) -> None:
        with self._lock:
            view = (self._person, self._look()) if self._person else None
            if view == self._view and not anyway:
                return
            self._view = view
        self.on_change()

    def _look(self) -> dict:
        mine, found, job = self._mine, self._results.found, self._job
        taken = [each["path"] for each in mine["folders"]]
        missed = [found.wanted[gone.path] for each in self._history for gone in each.files if gone.path in found.wanted] if found.wanted else []

        def row(each: dict) -> dict:
            return {"id": each["id"], "name": each["name"], "path": shown(each["path"]), "missing": each["path"] in self._away}

        return {
            "type": "clean", "step": "overview", "revision": self._revision,
            "folders": [{**row(each), "files": found.files[each["id"]], "size": found.sizes[each["id"]], "looked": each["id"] in found.tops, "cloud": in_cloud(each["path"]) or each["path"] in self._synced,
                         "nobin": each["path"] in self._no_bin}
                        for each in mine["folders"]],
            "reads": [{**row(each), "looked": each["id"] in found.reads} for each in mine["reads"]],
            "known": [row(each) for each in self._known(self._person) if not any(inside(each["path"], path) or inside(path, each["path"]) for path in taken)][:MOST_FOLDERS],
            "picking": bool(self._picking), "protected": len(mine["protected"]), "astray": sum(each["path"] in self._away for each in mine["protected"]),
            "days": mine["days"], "tracks": self._tracks, "job": {"id": job.id, "what": job.what, "step": job.step, "done": job.done, "total": job.total, "why": job.why},
            "found": self._results.summary() if found.when else None, "wanted": {"count": len(missed), "by": list(dict.fromkeys(missed))[:5]}, "result": self._result,
            "history": [{"id": each.id, "when": each.when, "count": each.count, "size": each.size} for each in reversed(self._history)]}

    def _fresh(self) -> None:
        """The lists changed. What a page picked in them before counts no more, and neither does what it was going to approve."""
        self._results.fresh()
        self._revision += 1
        self._plan = None

    # What's kept

    def _load(self) -> dict:
        def folders(kept: Iterable[dict]) -> List[dict]:
            return [{"id": int(each["id"]), "name": str(each["name"]), "path": str(each["path"])} for each in kept]

        try:
            people = json.loads(self._path.read_text(encoding="utf-8"))["people"]
            return {person: {
                "folders": folders(kept["folders"]), "reads": folders(kept["reads"]), "protected": [{"id": int(each["id"]), "path": str(each["path"])} for each in kept["protected"]],
                "days": max(FEWEST_DAYS, min(MOST_DAYS, int(kept["days"])))} for person, kept in people.items()}
        except FileNotFoundError:
            return {}
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            log.warning("The Cleaner's folders aren't written as they should be (%s)", error)
            try:  # kept aside: the next save would write over it
                self._path.replace(self._path.with_suffix(".bad"))
            except OSError:
                pass
            return {}

    @property
    def _mine(self) -> dict:
        return self._kept.get(self._person, NOTHING)

    def _keep(self, **changes: Any) -> None:
        """Changes what's kept for this person."""
        self._kept = {**self._kept, self._person: {**self._mine, **changes}}
        self._save()

    def _save(self) -> None:
        """When that doesn't work it's tried again later. A drive that's full is a good reason to be here, not one to stop."""
        temporary = self._path.with_suffix(".tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with temporary.open("w", encoding="ascii", newline="\n") as file:
                json.dump({"people": self._kept}, file)
                file.flush()
                os.fsync(file.fileno())  # when the computer goes off right after this, nothing that's protected is forgotten
            temporary.replace(self._path)
            self._unsaved = False
        except OSError as error:
            log.warning("The Cleaner's folders can't be saved (%s)", error)
            self._unsaved = True

    def _read_before(self, person: str) -> Path:
        return self._path.with_name("cleaned") / f"{person}-read.gz"

    # Its own thread: everything that's quick

    def _put(self, work: Callable, *given: Any) -> None:
        person = self._wanted

        def later() -> None:
            if person and person == self._person:  # otherwise it's what somebody else asked for, just before they logged out
                work(*given)

        self._queue.put(later)

    def _run(self) -> None:
        system.thread_reads(system.FROM_CLOUD, system.OFF)  # on a Mac: everything here waits for this thread, so it doesn't wait for a cloud
        wait = 1
        while not self._stopping.is_set():
            try:
                self._kept = self._load()
                break
            except OSError as error:  # another program has it open for itself. Everything waits for it: what's kept would be written over otherwise
                log.warning("The Cleaner's folders can't be read right now (%s)", error)
                self._stopping.wait(wait)
                wait = min(60, 2 * wait)
        while not self._stopping.is_set():
            try:
                work = self._queue.get(timeout=600)
            except queue.Empty:
                work = self._rest
            if not work:
                return
            try:
                with self._lock:
                    work()
                    if self._unsaved:
                        self._save()
                    for each in self._history:
                        if each.unsaved:
                            each.keep(each.files)
            except Exception:
                log.exception("The Cleaner stumbled")

    def _rest(self) -> None:
        """Nobody has looked at it for long. The loader runs all day, and what was found in a big library takes a lot of memory."""
        if self._job.step not in BUSY and self._results.found.when and time.monotonic() > self._watched_until + KEPT:
            self._results, self._cache = Results(Found(), self._guard), {}
            self._fresh()

    def _handle(self, message: dict) -> None:
        do = message.get("do")
        if do == "watch":
            self._watched_until = time.monotonic() + WATCHED
            self._look_around()
            return self._changed(anyway=True)
        action = getattr(self, f"_do_{do}") if isinstance(do, str) and do in DOS else self._too_new
        self._answer(message, lambda: action(message))

    def _answer(self, message: dict, work: Callable[[], Optional[dict]], person: str = "") -> None:
        person, answer = person or self._person, {"type": "clean", "step": "answer", "ask": message.get("ask"), "ok": True, "why": ""}
        try:
            answer.update(work() or {})
        except Problem as problem:
            answer.update(ok=False, why=str(problem))
        except OSError as error:
            log.warning("The Cleaner couldn't %s (%s)", message.get("do"), type(error).__name__)
            answer.update(ok=False, why=trouble(error))
        except Exception:
            log.exception("The Cleaner stumbled")
            answer.update(ok=False, why="That didn’t work. Try again.")
        self._changed()
        if not answer.pop("later", False) and person == self._wanted:
            self.tell({**answer, "revision": self._revision})

    def _aside(self, message: dict, work: Callable[[], Optional[dict]]) -> dict:
        """For what may have to wait for a drive: on a thread of its own, so that nothing else has to."""
        threading.Thread(target=self._answer, args=(message, work, self._person), name="cleaner-aside", daemon=True).start()
        return {"later": True}

    def _opens(self) -> None:
        """Before anything opens on this computer: a page gone wild, or one with somebody else at it, could ask for hundreds of windows."""
        if len(self._opened) == self._opened.maxlen and time.monotonic() - self._opened[0] < 10:
            raise Problem("That’s a lot at once. Wait a moment.")
        self._opened.append(time.monotonic())

    @staticmethod
    def _too_new(message: dict) -> None:
        raise Problem("This loader can’t do that yet. It updates by itself soon.")

    def _use(self, person: str) -> None:
        if person == self._person:
            return
        self._job.stop.set()
        if self._picking:
            self._picking = None
            self._unpick()
        self._person, self._result, self._cache, self._job = person, None, {}, Job(self._job.id)
        self._watched_until, self._away, self._no_bin, self._synced = 0.0, set(), set(), set()
        self._history = cleaned.load(self._path.with_name("cleaned"), person) if person else []
        self._guard = Guard(each["path"] for each in self._mine["protected"])
        self._results = Results(Found(), self._guard)
        self._fresh()
        self._changed()

    def _look_around(self) -> None:
        """Sees which folders and protected things aren't there, and what the folders' drives can do. On a thread of its own, and
        only on one: a network drive that's gone can take half a minute to say so."""
        if self._looking:
            return
        self._looking, mine = True, self._mine
        folders = [each["path"] for each in mine["folders"]]
        everything = {*folders, *(each["path"] for each in (*mine["reads"], *mine["protected"], *self._known(self._person)))}

        def look() -> None:
            away, no_bin, synced, tracks = set(), set(), set(), True
            try:
                there = self._there()
                away = {path for path in everything if not there(path)}
                synced = {path for path in folders if path not in away and in_icloud(path)}
                drives = {system.drive_of(path): path for path in folders if path not in away}
                without = {drive for drive, path in drives.items() if not self._bin_of(path).most}  # Windows counts all that's in there each time
                no_bin = {path for path in folders if path not in away and system.drive_of(path) in without}
                tracks = all(map(tracks_opening, drives.values()))
            finally:
                with self._lock:
                    self._looking = False
                    if self._mine is mine:
                        self._away, self._no_bin, self._synced, self._tracks = away, no_bin, synced, tracks
                        self._changed()

        threading.Thread(target=look, name="cleaner-look", daemon=True).start()

    @staticmethod
    def _there() -> Callable[[str], bool]:
        """Says whether something is there, and asks each drive only once: one that's gone would take as long every time."""
        system.thread_reads(system.FROM_CLOUD, system.OFF)  # on a Mac: a folder that's only in a cloud isn't fetched for that
        drives: Dict[str, bool] = {}

        def there(path: str) -> bool:
            drive = system.drive_of(path).rstrip("/") + os.sep
            if drive not in drives:
                drives[drive] = os.path.isdir(drive)
            return drives[drive] and (os.path.lexists(path) or checks.is_shut(path))  # what a Mac doesn't let us see isn't gone

        return there

    # Folders

    def _folder(self, number: Any) -> dict:
        for each in self._mine["folders"]:
            if each["id"] == number:
                return each
        raise Problem("That folder isn’t on the list any more.")

    def _idle(self) -> None:
        if self._job.step in BUSY:
            raise Problem("Wait until dawqol is done, or press Stop first.")

    def _is_room_for(self, part: str) -> None:
        if len(self._mine[part]) >= MOST_FOLDERS:
            raise Problem(f"{MOST_FOLDERS} folders at most. Take one off the list first.")

    def _add(self, path: str, reads: bool = False) -> dict:
        """reads: only its projects count, for what they use. Nothing in it is ever listed."""
        self._idle()
        part, name = "reads" if reads else "folders", called(path) or path
        folders = self._mine[part]
        self._is_room_for(part)
        if not os.path.isdir(path):
            raise Problem(AWAY.format(name))
        why = why_not(path, [each for each in folders if each["path"] not in self._away])  # what's away can only be asked for its name
        if why or any(inside(path, each["path"]) or inside(each["path"], path) for each in folders if each["path"] in self._away):
            raise Problem(why or f"“{name}” is here already, or one that’s in it or around it.")
        around = next((each["name"] for each in self._mine["folders"] if each["path"] not in self._away and inside(real_path(path), real_path(each["path"]))), "") if reads else ""
        if around:
            raise Problem(f"“{name}” is in “{around}”, so the songs in there are read already.")
        after = None if reads else LOOKED_AFTER.search(os.path.realpath(path).replace(os.sep, "/"))
        if after:
            raise Problem(f"A program looks after “{after.group(2).rpartition('/')[2]}” itself, and needs what’s in there. Pick a folder with only your own things.")
        if system.MAC:
            try:
                entries_of(path)
            except OSError as error:  # somebody said no when macOS asked them about it, say
                why = why_shut(error, path)
                if not why:
                    raise
                raise Problem(why) from None
        program = "" if reads else program_in(path)
        if program:
            raise Problem(f"“{program}” in there belongs to a program or a plugin, and those need their files. Pick a folder with only your own things.")
        # Numbers aren't given out again: a page that's out of date would mean the wrong folder
        self._newest = number = max(int(time.time()), self._newest + 1, *(each["id"] + 1 for each in (*self._mine["folders"], *self._mine["reads"])))
        self._keep(**{part: [*folders, {"id": number, "name": name, "path": path}]})
        self._look_around()
        return {"folder": number}

    def _do_pick(self, message: dict) -> dict:
        self._idle()
        reads = message.get("reads") is True
        self._is_room_for("reads" if reads else "folders")
        if self._picking:
            raise Problem("The window for picking a folder is open on this computer already.")
        self._picking = message
        self._pick("Pick a folder that your projects are in" if reads else "Pick a folder for dawqol to look through", lambda path: self._put(self._picked, message, path))
        return {"later": True}  # once something is picked

    def _picked(self, message: dict, path: str) -> None:
        if self._picking is not message:
            return
        self._picking = None

        def add() -> dict:
            if not path:
                raise Problem("")  # closed without picking one
            return self._add(os.path.normpath(path), message.get("reads") is True)

        self._answer(message, add)

    def _do_cancel(self, message: dict) -> None:
        if self._picking:
            self._unpick()  # which answers what asked for the window

    def _do_borrow(self, message: dict) -> dict:
        """Takes over a folder of the File manager. With "at", that's one in there which somebody wants to clean. All of the File manager's folder
        comes then, because the other copy can be anywhere in it, or only that one when something else in there is on this page. Answers
        with where it is on this page."""
        at = message.get("at") or {"location": message.get("folder"), "path": ""}
        parts = parts_of(at)
        path = whole = next((each["path"] for each in self._known(self._person) if each["id"] == at.get("location")), "")
        if not whole:
            raise Problem("That folder isn’t in the File manager any more.")
        if parts:
            path = as_written(os.path.realpath(os.path.join(whole, *parts)))
            if not os.path.isdir(path) or not inside(path, real_path(whole)):  # a link could lead to a folder that nobody picked
                raise Problem("That folder isn’t there any more.")
        there = self._place_of(path)
        if not there:
            try:
                self._add(whole)
            except Problem:
                if not parts:
                    raise
                self._add(path)
            there = self._place_of(path)
        return {"folder": there["location"], "at": there}

    def _place_of(self, path: str) -> Optional[dict]:
        """Where a folder is on this page, if it's one of its folders or in one."""
        path = real_path(path)
        for each in self._mine["folders"]:
            top = real_path(each["path"]) if each["path"] not in self._away else each["path"]
            if inside(path, top):
                below = "/".join(path.split("/")[top.rstrip("/").count("/") + 1:]) if system.MAC else ""  # the two can be written in another way
                return {"location": each["id"], "path": "" if same(path, top) else below or os.path.relpath(path, top).replace(os.sep, "/")}
        return None

    def _do_forget(self, message: dict) -> None:
        """Takes a folder off the page, with what was found and read in it. The folder itself stays as it is, and so does what's
        protected in it: it may come back as a part of a bigger one."""
        self._idle()
        number, reads = message.get("folder"), self._mine["reads"]
        if any(each["id"] == number for each in reads):
            return self._keep(reads=[each for each in reads if each["id"] != number])
        self._folder(number)
        self._keep(folders=[each for each in self._mine["folders"] if each["id"] != number])
        found = self._results.found
        found.packed = {each: zipped for each, zipped in found.packed.items() if zipped.folder[0] != number}
        self._results.drop([item.id for item in found.items.values() if item.location == number])
        found.files.pop(number, None)
        top = found.tops.pop(number, "")
        found.missing = [each for each in found.missing if each != number]
        found.programs = [each for each in found.programs if each[0] != number]
        if top:
            start = kept_as(top).rstrip(os.sep) + os.sep
            self._cache = {key: value for key, value in self._cache.items() if not key[1].startswith(start)}
            readings.save(self._read_before(self._person), self._cache)
        self._fresh()

    # Protecting

    def _protect(self, kept: List[dict]) -> None:
        self._keep(protected=kept)
        self._guard = Guard(each["path"] for each in kept)
        self._results.protect(self._guard)
        self._fresh()

    def _do_protect(self, message: dict) -> None:
        """Files (by number) or a folder that never show up again. Of copies, the protected one stays."""
        self._idle()
        wanted = [self._results.item(number).path for number in message.get("ids") or ()]
        if message.get("at"):
            wanted.append(self._path_of(message["at"]))
        if not wanted:
            raise Problem("Select something first.")
        new, kept = {Guard.key(path): path for path in wanted if not self._guard.holds(path)}, self._mine["protected"]
        if len(kept) + len(new) > MOST_PROTECTED:
            raise Problem(f"{MOST_PROTECTED} at most. Protect a whole folder instead.")
        first = max(self._numbered, *(each["id"] for each in kept), 0) + 1  # not given out again either
        self._numbered = first + len(new) - 1
        self._protect([*kept, *({"id": first + at, "path": path} for at, path in enumerate(new.values()))])

    def _do_unprotect(self, message: dict) -> None:
        self._idle()
        kept = [each for each in self._mine["protected"] if each["id"] != message.get("id")]
        if len(kept) == len(self._mine["protected"]):
            raise Problem("That isn’t protected any more.")
        self._protect(kept)

    def _do_protected(self, message: dict) -> dict:
        """What's protected, the newest first, a page at a time. What isn't there any more may have another name now."""
        begin, rows = max(0, message.get("from") or 0), self._mine["protected"][::-1]

        def work() -> dict:
            there = self._there()
            return {"protected": fitting([{"id": each["id"], "path": shown(each["path"]), "missing": not there(each["path"])} for each in rows[begin:]]), "total": len(rows), "from": begin}

        return self._aside(message, work)

    def _at(self, message: dict, name: str = "at") -> Optional[Folder]:
        """The folder that a question is about, if there's one."""
        return self._folder_place(message[name]) if message.get(name) else None

    def _folder_place(self, at: Any) -> Folder:
        """A folder inside one of the locations."""
        parts_of(at)
        return self._folder(at.get("location"))["id"], at["path"]

    def _path_of(self, at: Any) -> str:
        """Where that folder really is. It has to be there."""
        number, place = self._folder_place(at)
        path = os.path.realpath(os.path.join(self._folder(number)["path"], *place.split("/")) if place else self._folder(number)["path"])
        if not os.path.isdir(path):
            raise Problem("That folder isn’t there any more.")
        return path

    # Working

    def _begin(self, what: str, step: str, work: Callable, *given: Any) -> None:
        self._job = Job(max(self._job.id + 1, int(time.time())), what, step)  # also after a restart it's a new one
        self._work.put((self._job, work, given))

    def _run_work(self) -> None:
        """The thread for everything that takes long: searching, cleaning, putting back. One at a time."""
        checks.read_last()
        while not self._stopping.is_set():
            waiting = self._work.get()
            if waiting is None:
                return
            job, work, given = waiting

            def on() -> None:
                if job.stop.is_set() or self._stopping.is_set():
                    raise Stopped

            step, why = "done", ""
            try:
                on()
                work(job, on, *given)
            except Stopped:
                step = "stopped"
            except Problem as problem:
                step, why = "failed", str(problem)
            except Exception as error:
                log.exception("The Cleaner's work stumbled")
                step, why = "failed", trouble(error) if isinstance(error, OSError) else "That didn’t work. Try again."
            late = self._job is not job
            job.why, job.step = why, step
            try:
                if late:  # somebody logged out meanwhile, and the next one's list was read before all of this was noted
                    with self._lock:
                        self._history = cleaned.load(self._path.with_name("cleaned"), self._person) if self._person else []
                self._changed()
            except Exception:  # the page hears of it with its next "watch". Without this thread nothing would work any more
                log.exception("The Cleaner stumbled")

    def _teller(self, job: Job) -> Callable[[str, int, int], None]:
        """How far a job is, for the page: a few times a second is enough."""
        told = 0.0

        def tell(step: str, done: int, total: int) -> None:
            nonlocal told
            new = job.step != step
            job.step, job.done, job.total = step, done, total
            if new or time.monotonic() - told > 0.3:
                told = time.monotonic()
                self._changed()

        return tell

    def _do_stop(self, message: dict) -> None:
        self._job.stop.set()

    # Searching

    def _do_scan(self, message: dict) -> None:
        self._idle()
        asked = message.get("look", LISTS)
        look = [each for each in LISTS if each in asked]
        if not self._mine["folders"]:
            raise Problem("Pick a folder first.")
        if not look:
            raise Problem("Pick what to look for first.")
        days = message.get("days")
        if type(days) is int and days != self._mine["days"]:
            self._keep(days=max(FEWEST_DAYS, min(MOST_DAYS, days)))
        self._plan, self._result = None, None
        self._begin("scan", "listing", self._scan, look)

    def _search(self, job: Job, on: Callable[[], None], look: Iterable[str], tell: Optional[Callable[[str, int, int], None]] = None, before: Iterable[str] = ()) -> Search:
        """before: folders elsewhere whose songs counted in the last search. They have to be there still."""
        elsewhere, away = self._daw_places()
        with self._lock:
            on()  # nobody else logged in meanwhile
            mine, gone = self._mine, [each.path for cleaning in self._history for each in cleaning.files]
            elsewhere, off = [*elsewhere, *before, *(each["path"] for each in (*mine["reads"], *self._known(self._person)))], self._away
            first = secrets.randbelow(2 ** 32) * MOST_FILES + 1  # no page has seen any of these numbers yet, also not before a restart
            search = Search(mine["folders"], look, mine["days"], Guard(each["path"] for each in mine["protected"]), elsewhere, self._cache, on, tell or self._teller(job), first, gone)
        search.found.reads = {each["id"] for each in mine["reads"]}
        for path in away:
            if not any(inside(path, each) for each in (*elsewhere, *(each["path"] for each in mine["folders"]))):  # those are said to be away themselves
                search.cant_read(path, closed=True, name=shown(path))  # maybe that drive never comes back. Only its owner knows
        # Not under the lock: a computer in the network that's off takes 20 seconds to say nothing
        self._chosen = {system.key(real_path(path)) for path in (*elsewhere, *(each["path"] for each in (*mine["folders"], *mine["protected"]))) if path not in off}
        return search

    def _scan(self, job: Job, on: Callable[[], None], look: List[str]) -> None:
        begun = time.monotonic()
        with self._lock:
            on()
            person, cache = self._person, self._cache
        if not cache:
            cache.update(readings.load(self._read_before(person)))
        search = self._search(job, on, look)
        try:
            found = search.run()
        finally:  # what was read until somebody pressed Stop doesn't have to be read again either
            if search.news or cache and not self._read_before(person).exists():
                readings.save(self._read_before(person), cache)
        with self._lock:
            on()
            self._results = Results(found, self._guard, self._results)
            self._fresh()
        if time.monotonic() - begun > LONG:
            self._report("Done looking", "The Cleaner’s page shows what it found. Nothing goes before you say so.")

    # What was found, for the page

    def _filter(self, message: dict) -> Filter:
        """What a question, or a step of what's picked, looks for."""
        return Filter(str(message.get("kind") or ""), tuple(alike(str(message.get("words") or "")).split()), self._at(message), message.get("right") is True, self._at(message, "also"),
                      message.get("suggested") is True)

    def _picked_in(self, message: dict) -> Dict[str, Tuple[Dict[int, None], List[int]]]:
        """list -> what the page picked in it, and what of that a project uses, see Results.picks."""
        if any(set(step) - STEP for pick in message.get("picks") or () for step in pick.get("steps") or ()):  # a newer site's. Without that part it would mean more files
            self._too_new(message)
        return {pick["list"]: self._results.picks(pick["list"], ((step.get("on") is True, tuple(step["ids"]) if "ids" in step else self._filter(step)) for step in pick.get("steps") or ()))
                for pick in message.get("picks") or () if pick.get("list") in LISTS}

    def _do_list(self, message: dict) -> dict:
        return self._results.page(message, self._filter(message), {name: those for name, (those, _) in self._picked_in(message).items()})

    def _do_folders(self, message: dict) -> dict:
        return self._results.folders(self._at(message), max(0, message.get("from") or 0), {name: those for name, (those, _) in self._picked_in(message).items()})

    def _do_twins(self, message: dict) -> dict:
        return self._results.twins(max(0, message.get("from") or 0), {name: those for name, (those, _) in self._picked_in(message).items()})

    def _do_choose(self, message: dict) -> None:
        self._idle()
        self._results.choose(message, self._at(message))
        self._fresh()

    def _do_open(self, message: dict) -> dict:
        found, item, person = self._results.found, self._results.item(message.get("id")), self._person
        if item.kind == "leftover":
            raise Problem(f"dawqol can’t open that. “{system.IN_ITS_FOLDER}” works for all.")
        self._opens()
        found.opened.add(item.id)

        def work() -> None:
            if not os.path.isfile(item.path):
                raise Problem("That isn’t there any more.")
            if item.kind in CAREFUL and (system.download_mark(item.path) or self._came_in(person, item.path)):  # files from the File manager's page have the mark too, where the drive can keep it
                self._shown(found, item)
                raise Problem(f"“{item.name}” came from the internet, so it only opens by hand. Your computer shows you where it is.")
            try:
                self._start_program(item.path)
            except OSError as error:
                if isinstance(error, system.NoProgram) or getattr(error, "winerror", 0) == 1155:
                    raise Problem(f"No program on this computer opens that. “{system.IN_ITS_FOLDER}” works for all.") from None
                raise

        return self._aside(message, work)

    def _do_show(self, message: dict) -> dict:
        found, item = self._results.found, self._results.item(message.get("id"))
        self._opens()

        def work() -> None:
            if not os.path.lexists(item.path):
                raise Problem("That isn’t there any more.")
            self._shown(found, item)

        return self._aside(message, work)

    def _shown(self, found: Found, item: Item) -> None:
        """Shows a file in its folder. Explorer opens all that are in there, to say how long they are."""
        with self._lock:
            found.opened.update(each.id for each in found.items.values() if each.folder == item.folder)
        self._show(item.path)

    def _do_bin(self, message: dict) -> None:
        self._opens()
        self._show_bin()

    # Approving

    def _picks(self, message: dict) -> Tuple[Dict[int, str], int, int]:
        """What the page picked: number -> the list it was picked in, how many of those stay because a project uses them, and how many
        because one copy has to. Of several lists the last one counts: an old file can go without another copy of it, say."""
        picked, needed, spared = {}, set(), 0
        if message.get("revision") != self._revision:
            raise Problem(CHANGED)
        for name, (numbers, stay) in self._picked_in(message).items():
            needed.update(stay)
            for number in numbers:
                picked[number] = max(picked.get(number, name), name, key=LISTS.index)
        for group in self._results.found.groups.values():  # one copy stays, whatever the page says
            if all(number in picked for number in group.copies):
                last = next((number for number in (group.keep, *group.copies) if picked[number] == "duplicates"), None)
                if last:
                    del picked[last]
                    spared += 1
        return picked, len(needed.difference(picked)), spared

    def _do_count(self, message: dict) -> dict:
        """How much is picked, while somebody is still at it. "by" is how many of each list, so a file can be in there twice. With a folder
        ("at") also what could go of that."""
        picked, needed, spared = self._picks(message)
        by, at = {name: those for name, (those, _) in self._picked_in(message).items()}, self._at(message)
        return {**self._results.sizes(picked), "needed": needed, "spared": spared, "by": {name: len(by.get(name, ())) for name in LISTS}, **(self._results.lists(at, by) if at else {})}

    def _do_plan(self, message: dict) -> dict:
        """What would go, counted, before anybody says yes to it. What doesn't fit into the Recycle Bin isn't part of that, or what's on a drive without one."""
        self._idle()
        self._plan = None
        found = self._results.found
        picked, needed, spared = self._picks(message)
        if not picked:
            raise Problem("One copy of each file has to stay." if spared else "Your songs or instruments use all of these. You can still select them one by one." if needed else "Select something first.")
        room, stays = Room(self._bin_of), Counter()
        for number in list(picked):
            why = room.add(found.items[number].path, found.items[number].size)
            if why:
                stays[why] += 1
                del picked[number]
        if not picked:
            raise Problem(f"There’s no room for these in the {system.BIN}. Empty it, then try again." if stays[FULL_BIN]
                          else "Their drive has no Trash, and dawqol never deletes for good. You can delete them yourself in their folder." if system.MAC
                          else "Their drive has no Recycle Bin, or they’re bigger than it takes, and dawqol never deletes for good. You can delete them yourself in their folder.")
        items = [found.items[number] for number in picked]
        synced = {each["id"] for each in self._mine["folders"] if each["path"] in self._synced}
        each, drives, holes = Counter(item.location for item in items), Counter(), Counter()
        for item in items:
            drives[system.drive_of(item.path) or os.sep] += item.size
            if picked[item.id] == "duplicates" and found.items[found.groups[found.group_of[item.id]].keep].folder != item.folder:
                holes[item.folder] += item.kind in MATTERS
        most = [location for location, count in each.items() if count > 20 and count > found.files[location] / 2]
        think = {"used": sum(item.id in found.used for item in items), "projects": sum(item.kind == "project" for item in items),
                 "own": sum(item.id in found.own and picked[item.id] != "duplicates" for item in items),
                 "most": len(most),
                 "damaged": sum(name == "broken" and found.broken[number][0] == "damaged" for number, name in picked.items()),
                 "holes": sum(0 < count < sum(found.filled[folder][kind] for kind in MATTERS) for folder, count in holes.items()),
                 "backup": sum(name in ("duplicates", "packed") and bool(BACKUP.search(found.items[number].path)) for number, name in picked.items()),
                 "empty": sum(count >= sum(found.filled[folder].values()) for folder, count in Counter(item.folder for item in items).items()),
                 "cloud": sum(item.location in synced or in_cloud(os.path.dirname(item.path)) for item in items), "nobin": stays[NO_BIN], "full": stays[FULL_BIN]}
        self._plan = plan = Plan(secrets.randbelow(2 ** 40) + 1, time.monotonic() + PLAN_LASTS, picked, {system.key(item.path) for item in items}, {item.id for item in items if item.id in found.used},
                                 {name for name in SURE if think[name]})
        reasons = (lambda item: item.id in found.used), (lambda item: item.kind == "project"), (lambda item: item.id in found.own and picked[item.id] != "duplicates")
        careful = dict.fromkeys(item.id for reason in reasons for item in list(filter(reason, items))[:17])  # some for each: the page names them
        return {"plan": plan.id, "count": len(items), "size": sum(item.size for item in items), "spared": spared, "needed": needed, "think": think,
                "rows": fitting(list(map(self._results.row, careful)), 30_000), "most": most, "open": self._opened_daws(),
                "drives": [{"name": drive_name(drive), "size": size} for drive, size in drives.most_common(20)], "by": {name: sum(each == name for each in picked.values()) for name in LISTS}}

    def _do_planned(self, message: dict) -> dict:
        """The files of a plan, folder by folder, a page at a time."""
        plan, begin, results = self._plan, max(0, message.get("from") or 0), self._results
        if not plan or plan.id != message.get("plan"):
            raise Problem("Look at what goes once more, and then say yes again.")
        numbers = sorted(plan.picked, key=lambda number: (results.found.items[number].folder, results.found.items[number].name.casefold()))
        return {"rows": fitting(list(map(results.row, numbers[begin:begin + 400]))), "total": len(numbers), "from": begin}

    def _opened_daws(self) -> List[str]:
        """A project that isn't saved yet can use what's going to go."""
        try:
            return list(dict.fromkeys(self._open_daws()))
        except Exception:
            log.exception("Couldn't see which DAWs are open")
            return []

    def _do_clean(self, message: dict) -> None:
        self._idle()
        plan = self._plan
        if not plan or plan.id != message.get("plan") or time.monotonic() > plan.until:
            raise Problem("Look at what goes once more, and then say yes again.")
        if not plan.sure <= set(message.get("sure") or ()):
            raise Problem("Say yes to each of the points first.")
        self._plan, self._result = None, None
        self._begin("clean", "listing", self._clean, plan)

    # Cleaning

    def _clean(self, job: Job, on: Callable[[], None], plan: Plan) -> None:
        with self._lock:
            on()
            person, results = self._person, self._results
            number = max(int(time.time()), *(each.id + 1 for each in self._history), 0)
        found = results.found
        cleaning = Cleaning(self._path.with_name("cleaned") / f"{person}-{number}.txt", number, int(time.time()), [])
        tell, room, gone, left, again = self._teller(job), Room(self._bin_of), [], [], 0.0
        try:
            for at, (each, name) in enumerate(plan.picked.items()):
                on()
                if time.monotonic() > again:
                    began, needed = time.monotonic(), self._needed(job, on, found, None if not at else lambda *told: None)
                    again = time.monotonic() + max(LOOK_AGAIN, 10 * (time.monotonic() - began))
                tell("cleaning", at, len(plan.picked))
                item = found.items[each]
                try:
                    by = needed.get(system.key(item.path))
                    if by and each not in plan.used:
                        raise Problem(f"“{by}” uses it by now." if "." in by else "An instrument beside it needs it.")
                    try:
                        self._check_again(found, item, name, plan, on)
                    except (Problem, OSError, Stopped):
                        raise
                    except Exception:  # a ZIP that nobody can read any more, say. The others can go all the same
                        log.exception("A file couldn't be looked at once more")
                        raise Problem("dawqol couldn’t look at it once more.") from None
                    if by is None:
                        raise Problem("dawqol couldn’t see whether one of your songs needs it by now.")
                    path = item.path
                    why = room.add(path, item.size)
                    if why:
                        raise Problem(why)
                    drive = cleaned.drive_number(path)
                    there = self._bin_it(path)
                    if there is None or os.path.lexists(path):
                        raise Problem("It didn’t go to the Trash. It may be locked, or macOS doesn’t let dawqol move it." if system.MAC
                                      else "It didn’t go to the Recycle Bin. It may be open in another program.")
                    gone.append(each)
                    if not there and system.MAC:  # nothing is deleted there. But what can't be put back from here isn't what the page promised
                        left.append({"path": item.place, "why": "It’s in the Trash, but macOS didn’t say where. So only you can put it back, in Finder."})
                        raise Lost(f"“{item.name}” is in the Trash, but macOS didn’t say where. So only you can put it back, in Finder. dawqol stopped right there, and nothing else went.")
                    if not there:  # never seen for what fits in. Whatever the reason is, nothing else may follow it
                        left.append({"path": item.place, "why": "Windows deleted it for good instead of keeping it in the Recycle Bin."})
                        raise Lost(f"Windows deleted “{item.name}” for good instead of keeping it in the Recycle Bin. dawqol stopped right there, and nothing else went.")
                    cleaning.add(Gone(path, there, item.size, at, drive=drive, written=item.written))
                    if item.kind == "audio":
                        self._take_along(path + ".asd", at, room, cleaning, drive)
                except Problem as problem:
                    left.append({"path": item.place, "why": str(problem)})
                except OSError as error:
                    left.append({"path": item.place, "why": trouble(error)})
            job.done = len(plan.picked)
        except Lost as lost:
            raise Problem(str(lost)) from None
        finally:
            if cleaning.unsaved:
                cleaning.keep(cleaning.files)
            with self._lock:
                if self._job is job:  # and nobody else logged in meanwhile
                    self._tidy({(found.items[each].top, os.path.dirname(found.items[each].path)) for each in gone})
                    results.drop(gone, gone=True)
                    self._fresh()
                    self._result = {"what": "cleaned", "id": number if cleaning.files else 0, "count": len(gone), "size": cleaning.size, "left": len(left), "why": fitting(left[:50], 40_000)}
                    self._remember(cleaning)
            if gone:
                self._report("Cleaned up", f"{len(gone):,} files are in the {system.BIN} now. The Cleaner’s page puts them back if you miss one." if len(gone) > 1
                             else f"1 file is in the {system.BIN} now. The Cleaner’s page puts it back if you miss it.")

    def _report(self, title: str, text: str) -> None:
        """Says it on this computer too. The page may be closed by now, or be somebody else's who has this login."""
        try:
            self._say(title, text)
        except Exception:
            log.exception("Couldn't show a message")

    def _needed(self, job: Job, on: Callable[[], None], found: Found, tell: Optional[Callable[[str, int, int], None]]) -> Dict[str, str]:
        """What the songs need right now, see Search.needed_now. Of one that could be read in the search and can't be any more, because its DAW
        is saving it, say, nobody knows what it started to use. So that's tried again for a while, and otherwise nothing goes."""
        for tries_left in range(TRIES, 0, -1):
            now = self._search(job, on, (), tell, found.elsewhere)
            needed, missing = now.needed_now(), set(now.found.missing) - set(found.missing)
            shut = [path for path in now.found.shut if not any(inside(path, each) for each in found.shut)]
            lost = [*(each["name"] for each in now.locations if each["id"] in missing), *(called(path) or path for path in now.found.away if path not in found.away),
                    *(called(path) or path for path in shut)]
            # Some DAWs have a song open for writing all the time. Windows tells its new size and time only once somebody opens it, so all of them
            # are, and are read again. In the end that has to do
            if not lost and (tries_left == 1 or not [path for path in now.projects if checks.ending(path) not in HARMLESS and checks.is_written(path)]):
                return needed
            job.stop.wait(1)
            on()
        raise Problem(next((now.refused[path] for path in shut if path in now.refused), "")
                      or f"dawqol can’t read “{lost[0]}” right now, so it can’t see what your songs need. Close it, or connect its drive. Then look again.")

    def _take_along(self, path: str, number: int, room: Room, cleaning: Cleaning, drive: int) -> None:
        """Live's notes about a sound that just went. They say nothing without it, and nothing is lost when they stay."""
        try:
            name = as_written(os.path.realpath(path))  # "Kick.WAV" has "kick.wav.asd" beside it
            seen = os.stat(name) if same(name, path) and os.path.isfile(name) else None
            there = self._bin_it(name) if seen and not room.add(name, seen.st_size) else None
        except OSError:
            return
        if there:
            cleaning.add(Gone(name, there, seen.st_size, number, along=True, drive=drive, written=seen.st_mtime_ns))

    def _check_again(self, found: Found, item: Item, name: str, plan: Plan, on: Callable[[], None]) -> None:
        """The last gate. A Problem says why a file stays after all."""
        with self._lock:
            top = self._folder(item.location)["path"]
        path, top = item.path, os.path.realpath(top)
        if not os.path.lexists(path):
            raise Problem("It isn’t there any more.")
        # A link on the way, or in its place, could lead out of the folder
        if not same(os.path.realpath(path), path) or not inside(path, top) or not os.path.isfile(path):
            raise Problem("It’s a link to somewhere else now. dawqol leaves those alone.")
        seen = os.stat(path)
        if marks_of(seen) & (HIDDEN | NOT_HERE):
            raise Problem("It’s hidden by now, or only in a cloud. dawqol leaves those alone.")
        if (seen.st_size, seen.st_mtime_ns) != (item.size, item.written):
            raise Problem("It changed since the search.")
        if checks.is_written(path):
            raise Problem("Another program is writing to it right now.")
        if checks.is_open(path):
            raise Problem("Another program has it open right now.")
        if name == "duplicates" and not self._stays(found, item, plan, on):
            raise Problem("Its other copy isn’t there any more, or it changed.")
        if name == "packed" and not packs.is_whole(path, found.packed[item.id].at, plan.paths, on):
            raise Problem("Not all that’s in it is still unpacked, so it stays.")
        if name == "old" and item.id not in found.opened and max(last_use(seen), noted_use(path, seen) if system.MAC else 0) > item.touched:
            raise Problem("It was opened since the search.")
        if name == "broken" and item.name.lower().endswith(".asd") and not is_left(item.name, beside(os.listdir(os.path.dirname(path)))):
            raise Problem("Its sound is there again.")
        if name == "broken" and not found.broken[item.id][1].startswith("The drive"):  # reading that once more could take minutes
            with open_quietly(path) as file:
                if not checks.check(file, item.name, item.size, on):
                    raise Problem("It isn’t broken any more.")

    @staticmethod
    def _stays(found: Found, item: Item, plan: Plan, on: Callable[[], None]) -> bool:
        """Whether there's another copy, still the same byte for byte, that nobody picked."""
        group = found.groups[found.group_of[item.id]]
        for number in (group.keep, *group.copies):
            if number in plan.picked:
                continue
            other = found.items[number].path
            try:
                if (os.path.isfile(other) and not marks_of(os.stat(other)) & NOT_HERE and node_of(other) != node_of(item.path)
                        and equal(item.path, other, on) and os.path.isfile(other)):  # somebody else can still delete it while it's read
                    return True
            except OSError:
                continue
        return False

    def _tidy(self, folders: Iterable[Tuple[str, str]]) -> None:
        """Takes away folders that have nothing in them any more. Putting files back makes them again. One that somebody uses stays:
        a DAW or the File manager would look for it."""
        for top, folder in folders:
            while inside(folder, top) and not same(folder, top) and system.key(folder) not in self._chosen:
                try:
                    if system.MAC and os.listdir(folder) == [".DS_Store"]:  # how Finder showed this folder. It writes that into each one that somebody opens
                        os.unlink(os.path.join(folder, ".DS_Store"))
                    os.rmdir(folder)  # only works for empty ones
                except OSError:
                    break
                folder = os.path.dirname(folder)

    # Putting back

    def _remember(self, cleaning: Cleaning) -> None:
        """Puts a cleaning on the list, and takes the oldest ones off when that's too many."""
        kept, total = [], 0
        for each in (cleaning, *reversed(self._history)):
            total += len(each.files)
            if each.files and len(kept) < MOST_HISTORY and (not kept or total <= MOST_KEPT):
                kept.append(each)
            else:
                each.keep([])
        self._history = kept[::-1]

    def _cleaning(self, message: dict) -> Cleaning:
        for each in self._history:
            if each.id == message.get("id"):
                return each
        raise Problem(f"That can’t be put back from here any more. Look in the {system.BIN}.")

    def _do_gone(self, message: dict) -> dict:
        """What went in a cleaning, a page at a time. What a project misses now comes first."""
        cleaning, begin, words = self._cleaning(message), max(0, message.get("from") or 0), alike(str(message.get("words") or "")).split()
        wanted = self._results.found.wanted
        rows = [{"id": each.number, "path": shown(each.path), "size": each.size, "used": wanted.get(each.path, "")} for each in cleaning.files if not each.along]
        rows = sorted((row for row in rows if all(word in alike(row["path"]) for word in words)), key=lambda row: (not row["used"], row["path"].casefold()))
        return {"gone": fitting(rows[begin:begin + 400]), "total": len(rows), "from": begin}

    def _do_undo(self, message: dict) -> None:
        """Puts back a cleaning, some files of one, or all that a project misses."""
        self._idle()
        if message.get("wanted") is True:
            chosen = [(each, {gone.number for gone in each.files if gone.path in self._results.found.wanted}) for each in reversed(self._history)]  # what was there last comes first
        else:
            cleaning = self._cleaning(message)
            there = {gone.number for gone in cleaning.files}
            numbers = there if message.get("ids") is None else set(message["ids"])
            if not numbers <= there:
                raise Problem("Some of these are back already. Look at the list once more.")
            chosen = [(cleaning, numbers)]
        chosen = [(each, numbers) for each, numbers in chosen if numbers]
        if not chosen:
            raise Problem("Select something first.")
        self._plan, self._result = None, None
        self._begin("undo", "undoing", self._undo, chosen)

    def _undo(self, job: Job, on: Callable[[], None], chosen: List[Tuple[Cleaning, Set[int]]]) -> None:
        with self._lock:
            on()
            found, history = self._results.found, {each.id: each for each in self._history}
        chosen = [(history[each.id], numbers) for each, numbers in chosen if each.id in history]  # the list may have been read again since
        files = [(cleaning, gone) for cleaning, numbers in chosen for gone in cleaning.files if gone.number in numbers]
        waiting = {cleaning.id: {(gone.number, gone.along): gone for gone in cleaning.files} for cleaning, _ in chosen}  # what still is in the Recycle Bin
        tell, done, total, back, left = self._teller(job), 0, sum(not gone.along for _, gone in files), [], []
        try:
            for cleaning, gone in files:
                if gone.along:  # its sound was just before it
                    if (gone.number, False) not in waiting[cleaning.id]:
                        del waiting[cleaning.id][gone.number, True]
                        self._bring(gone)
                    continue
                on()
                tell("undoing", done, total)
                done += 1
                try:
                    if not gone.is_there():
                        if not gone.drive_is_there():
                            raise Problem("Its drive isn’t connected. Connect it, then try again.")
                        del waiting[cleaning.id][gone.number, False]
                        if os.path.isfile(gone.path) and os.path.getsize(gone.path) == gone.size:
                            continue  # somebody put it back from the Recycle Bin themselves
                        raise Problem(f"It isn’t in the {system.BIN} any more.")
                    if os.path.lexists(gone.path):
                        raise Problem("There’s another file where it was.")
                    self._put_back(gone.there, gone.path)
                    del waiting[cleaning.id][gone.number, False]
                    back.append(gone)
                except Problem as problem:
                    left.append({"path": os.path.basename(gone.path), "why": str(problem)})
                except OSError as error:
                    left.append({"path": os.path.basename(gone.path), "why": SHUT_BIN if system.MAC and error.errno == errno.EPERM else trouble(error)})
            job.done = total
        finally:
            with self._lock:
                for cleaning, _ in chosen:
                    cleaning.keep(list(waiting[cleaning.id].values()))
                if self._job is job:
                    self._history = [each for each in self._history if each.files]
                    found.back += len(back)
                    for gone in back:
                        found.wanted.pop(gone.path, None)
                    self._results.fresh()
                    self._result = {"what": "undone", "id": 0, "count": len(back), "size": sum(gone.size for gone in back), "left": len(left), "why": fitting(left[:50], 40_000)}

    def _bring(self, gone: Gone) -> None:
        """Puts back what went along with a sound. Live makes it again when that doesn't work."""
        try:
            if gone.is_there() and os.path.isfile(gone.path[:-4]) and not os.path.lexists(gone.path):
                self._put_back(gone.there, gone.path)
        except OSError:
            pass


class Lost(Exception):
    """A file is gone, and can't be put back from here."""


BUSY = ("listing", "projects", "glancing", "comparing", "checking", "cleaning", "undoing")
STEP = {"on", "ids", "kind", "words", "at", "right", "also", "suggested"}
DOS = {"pick", "cancel", "borrow", "forget", "protect", "unprotect", "protected", "scan", "stop", "list", "folders", "twins", "choose", "open", "show", "bin", "count", "plan", "planned", "clean", "gone", "undo"}
