"""The DAW time on somebody's profile (api/stats.py shows it): how long FL Studio and Live are open and in use, in which project, which
plugin window or FL Studio window is in front, FL Studio's exports, and the new renders in folders somebody picked while Live was in use.

Only while dawqol.com's welcome brings a "stats" block, which only its developers' version does, and the person hasn't said no. Before
they say yes it counts on this computer only. In use: the DAW or one of its windows is in front, and somebody used the keyboard or the
mouse in the last five minutes (system.idle_seconds). It keeps two weeks of it in stats.json, in stretches: one per DAW and project,
cut at local midnight and when the time zone changes, numbered in a journal of its own. A logout deletes it (forget). Each connection sends all of them again, and
dawqol.com puts each one in place of the one with its number, so nothing counts twice, and nothing is lost while it's offline.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import sys
import threading
import time
from dataclasses import replace
from functools import lru_cache
from pathlib import Path
from typing import Callable, List, Optional

from . import system
from .backends import Window
from .config import Config, data_dir
from .daws import find_daws
from .folders import fitting, write_json
from .tracker import Tracker, _process_start

log = logging.getLogger(__name__)

DAY = 86400
DAYS = 14  # what it keeps
MOST_STRETCHES = 400
IN_USE = 300  # seconds since the last input
STEP = 5.0  # at most this much of the time between two looks counts
SHORTEST = 60  # a stretch that's shorter isn't kept, unless midnight or the time zone cut it
GAP = 60  # a pause longer than that (the computer slept) begins another stretch
WRITE_SECONDS = 60
RENDER_SECONDS = 600  # a new render counts for the DAW that was in use as long ago as that
PLACES = ("piano roll", "playlist", "mixer", "channel rack", "browser")  # FL Studio's windows, by the beginning of their title
KEEPS = ("ask", "yes", "no")
MOST_USE = 96
MOST_PLUGINS = 20
MOST_OFF = 2 * DAY  # how far this computer's clock is put right by dawqol.com's, at most, either way
FIELDS = ("number", "daw", "version", "project", "unsaved", "run", "began", "ended", "offset", "use", "plugins", "places", "exports", "renders")


def clean_project(name: object) -> str:
    """A project's name as api/store.py's clean_line(name, 120) makes it, so that both hash a forgotten project the same."""
    text = name.replace("\r\n", "\n") if isinstance(name, str) else ""
    return "".join(letter if letter.isprintable() or letter == "\u200d" else " " for letter in text).strip()[:120].strip()


def project_hash(name: str) -> str:
    return hashlib.sha256(name.encode("utf-8")).hexdigest()[:16]


def local_offset(moment: int) -> int:
    """Minutes east of UTC on this computer at that moment, also when the time zone changed while the loader runs."""
    tzset = _windows_tzset() if sys.platform == "win32" else None
    if tzset is not None:
        tzset()
    return (time.localtime(moment).tm_gmtoff or 0) // 60


@lru_cache(maxsize=None)
def _windows_tzset() -> Optional[Callable[[], None]]:
    """What tells Windows' C library, which Python reads the time with, to read the time zone again. By itself it reads it once, and
    Python has no time.tzset() there: a new one while the loader runs (a flight with "Set time zone automatically", one picked by hand)
    would only count after a restart. Windows' own copy, by its place: the packed loader has another one too (checks.py's Plain). None:
    the time zone stays the one it read first."""
    import ctypes

    try:
        kernel = ctypes.WinDLL("kernel32")
        kernel.GetModuleHandleW.restype = ctypes.c_void_p
        handle = kernel.GetModuleHandleW(os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "ucrtbase.dll"))
        tzset = ctypes.CDLL("", handle=handle)._tzset if handle else None
    except (OSError, AttributeError):
        tzset = None
    if tzset is None:
        log.warning("Windows' C library can't be told to read the time zone again: a new one counts once the loader starts again")
        return None
    tzset.restype = None
    return tzset


def add_use(use: List[List[int]], start: int, end: int, most: int = MOST_USE) -> None:
    """Adds [start, end] to the pieces in use. With too many, the two closest become one."""
    if use and start <= use[-1][1]:
        use[-1][1] = max(use[-1][1], end)
    else:
        use.append([start, end])
    while len(use) > most:
        gaps = [use[index + 1][0] - use[index][1] for index in range(len(use) - 1)]
        index = gaps.index(min(gaps))
        use[index:index + 2] = [[use[index][0], use[index + 1][1]]]


def fan_out(*told: Callable) -> Callable:
    """One callback for several, like Folders.on_render, which more than one helper listens to. Each is on its own: one that fails is
    logged once, until it works again. Which ones: .told."""
    failing: set = set()

    def tell(*given) -> None:
        for each in told:
            try:
                each(*given)
                failing.discard(each)
            except Exception:
                if each not in failing:
                    log.exception("Somebody couldn't take that")
                failing.add(each)

    tell.told = told
    return tell


def clean_block(block: object) -> Optional[dict]:
    """What dawqol.com's welcome or a "stats" message says about the person's choices. None: nothing may be recorded."""
    if not isinstance(block, dict):
        return None
    forgotten = block.get("forgotten") if isinstance(block.get("forgotten"), list) else []
    return {"keep": block["keep"] if block.get("keep") in KEEPS else "ask", "names": block.get("names") is True, "plugins": block.get("plugins") is True,
            "forgot": block["forgot"] if type(block.get("forgot")) is int else 0,
            "forgotten": [[each[0], each[1]] for each in forgotten if isinstance(each, list) and len(each) == 2 and isinstance(each[0], str) and type(each[1]) is int],
            "names_from": block["names_from"] if type(block.get("names_from")) is int else 0,
            "plugins_from": block["plugins_from"] if type(block.get("plugins_from")) is int else 0}


def wire(stretch: dict, behind: int = 0) -> dict:
    """A stretch as it's sent: whole seconds, without what only this computer needs, and its times put right by the seconds that this
    computer's clock is behind dawqol.com's."""
    said = {key: value for key, value in stretch.items() if not key.startswith("_")}
    said["began"], said["ended"] = stretch["began"] + behind, stretch["ended"] + behind
    said["use"] = [list(piece) for piece in stretch["use"]]
    said["plugins"] = {name: [round(entry[0]), *entry[1:]] for name, entry in stretch["plugins"].items()}
    said["places"] = {place: round(seconds) for place, seconds in stretch["places"].items()}
    return said


class Stats:
    """The engine's watcher (see). Everything else is called from the link's thread, or by the loader."""

    def __init__(self, path: Optional[Path] = None, clock: Callable[[], float] = time.time, mono: Callable[[], float] = time.monotonic,
                 idle: Optional[Callable[[], Optional[float]]] = None, offset: Callable[[int], int] = local_offset,
                 started: Callable[[int], Optional[int]] = _process_start):
        self._path = path or data_dir() / "stats.json"
        self._clock, self._mono, self._idle, self._offset, self._started = clock, mono, idle or system.idle_seconds, offset, started
        self._lock = threading.RLock()
        self._config: Optional[Config] = None
        self._tracker: Optional[Tracker] = None
        self._person, self._journal, self._next = "", "", 1
        self._block: Optional[dict] = None
        self._stretches: List[dict] = []
        self._open: dict = {}  # pid -> its open stretch
        self._busy: dict = {}  # pid -> whether its title said it was exporting
        self._last: Optional[float] = None
        self._saved = 0
        self._behind = 0  # seconds that this computer's clock is behind dawqol.com's, by the last block (offer())
        self.on_change: Callable[[], None] = lambda: None  # there's something to send

    def configure(self, config: Optional[Config]) -> None:
        with self._lock:
            self._config, self._tracker = config, None

    def see(self, windows: List[Window]) -> None:
        """One of the engine's looks."""
        with self._lock:
            now, mono = int(self._clock()), self._mono()
            step = 0.0 if self._last is None else min(max(mono - self._last, 0.0), STEP)
            self._last = mono
            found = find_daws(windows) if windows and self._recording() else []
            running = {daw.pid for daw in found}
            closed = False
            for pid in [pid for pid in self._open if pid not in running]:
                self._close(self._open[pid], self._open[pid]["ended"])
                closed = True
            if found:
                offset, idle = self._offset(now), self._idle()
                active = idle is None or idle < IN_USE
            for daw in found:
                project, unsaved = clean_project(daw.project) if self._block["names"] else "", int(daw.project == "")
                stretch = self._open.get(daw.pid)
                if stretch and now - stretch["ended"] > GAP:
                    self._close(stretch, stretch["ended"])
                    stretch, closed = None, True
                day = (now + offset * 60) // DAY
                if stretch and stretch["offset"] != offset:
                    self._close(stretch, now, cut=True)
                    stretch, closed = self._new(daw, project, unsaved, now, offset, cut=True), True
                elif stretch and day != (stretch["began"] + stretch["offset"] * 60) // DAY:
                    midnight = day * DAY - offset * 60
                    self._close(stretch, midnight, cut=True)
                    stretch, closed = self._new(daw, project, unsaved, midnight, offset, cut=True), True
                elif stretch and (stretch["project"], stretch["unsaved"]) != (project, unsaved):
                    self._close(stretch, now)
                    stretch, closed = None, True
                if stretch is None:
                    stretch = self._new(daw, project, unsaved, now, offset)
                stretch["ended"], stretch["_dirty"] = now, True
                if daw.busy and not self._busy.get(daw.pid):
                    stretch["exports"] += 1
                self._busy[daw.pid] = daw.busy
                child = next((window for window in daw.windows if window.focused), None)
                if active and (child or daw.main and daw.main.focused):
                    at = now - stretch["began"]
                    add_use(stretch["use"], max(at - round(step), stretch["use"][-1][1] if stretch["use"] else 0), at)
                    stretch["_used"] = now
                    if child and self._block["plugins"]:
                        self._count(daw, child, stretch, step)
            self._busy = {pid: busy for pid, busy in self._busy.items() if pid in self._open}
            news = self._save(now, closed)
        if news:
            self.on_change()

    def kept(self) -> List[dict]:
        with self._lock:
            return [wire(stretch) for stretch in self._stretches]

    def _recording(self) -> bool:
        return bool(self._person and self._block and self._block["keep"] in ("ask", "yes"))

    def _sends(self) -> bool:
        return bool(self._person and self._block and self._block["keep"] == "yes")

    @staticmethod
    def _sendable(stretch: dict) -> bool:
        return not stretch["_open"] or stretch["ended"] - stretch["began"] >= SHORTEST or stretch["_cut"]

    def _new(self, daw, project: str, unsaved: int, at: int, offset: int, cut: bool = False) -> dict:
        stretch = {"number": self._next, "daw": daw.spec.key, "version": daw.version, "project": project, "unsaved": unsaved, "run": self._started(daw.pid) or 0,
                   "began": at, "ended": at, "offset": offset, "use": [], "plugins": {}, "places": {}, "exports": 0, "renders": 0,
                   "_open": True, "_pid": daw.pid, "_cut": cut, "_used": 0, "_dirty": True}
        self._next += 1
        self._stretches.append(stretch)
        self._open[daw.pid] = stretch
        return stretch

    def _close(self, stretch: dict, at: int, cut: bool = False) -> None:
        stretch["ended"] = max(stretch["began"], at)
        span = stretch["ended"] - stretch["began"]
        stretch["use"] = [[start, min(end, span)] for start, end in stretch["use"] if start < span]
        stretch["_open"], stretch["_dirty"] = False, True
        self._open.pop(stretch["_pid"], None)
        if span < SHORTEST and not cut and not stretch["_cut"]:
            self._stretches.remove(stretch)

    def _count(self, daw, window: Window, stretch: dict, step: float) -> None:
        """The time of the window in front: one of FL Studio's own, or a plugin's."""
        low = window.title.lower()
        place = next((place for place in PLACES if low.startswith(place)), None) if daw.spec.key == "fl" else None
        if place:
            stretch["places"][place] = stretch["places"].get(place, 0) + step
            return
        if self._tracker is None:
            self._tracker = Tracker(replace(self._config or Config(), show_unknown_plugins=True), lambda pid: None)
        described = self._tracker.describe_window(daw, window)
        plugin = described[1] if described else None
        if not plugin:
            return
        entry = stretch["plugins"].get(plugin.name)
        if entry is None and len(stretch["plugins"]) < MOST_PLUGINS:
            entry = stretch["plugins"][plugin.name] = [0.0, plugin.category, plugin.maker, self._tracker.database.logo(plugin)]
        if entry is not None:
            entry[0] += step

    def use(self, person: object) -> None:
        """Whose stats these are: the welcome's "person". Another one's are deleted. None, a welcome that names nobody (the public
        website's), keeps them, still two weeks at most, and records nothing more until a welcome brings a block: a logout is forget()."""
        key = str(person) if type(person) is int else ""
        with self._lock:
            if key == self._person:
                return
            if self._person:
                for stretch in list(self._open.values()):
                    self._close(stretch, stretch["ended"])
                if not key:  # whose they are stays, so that _save() goes on dropping what's older than DAYS
                    self._block = None
                    self._write()
                    return
                self._write()
            self._person, self._block, self._stretches, self._open, self._busy = key, None, [], {}, {}
            found = self._read()
            if found.get("person") == key:
                self._take(found)
            else:
                self._delete()
                self._journal, self._next = secrets.token_hex(8), 1

    def forget(self) -> None:
        """The login ended here, also by dawqol.com (the computer removed, the account deleted, not let in): nothing that this
        computer counted stays, sent or not, also when it hasn't read the file yet."""
        with self._lock:
            self._person, self._journal, self._next = "", "", 1
            self._block, self._stretches, self._open, self._busy = None, [], {}, {}
            self._delete()

    def _delete(self) -> None:
        for path in (self._path, self._path.with_suffix(".tmp")):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                log.warning("Could not delete %s", path.name, exc_info=True)

    def resume(self) -> None:
        """At the start, with a login: goes on with what this computer counted before, also while dawqol.com can't be reached."""
        with self._lock:
            if self._person:
                return
            found = self._read()
            if found.get("person"):
                self._person = found["person"]
                self._take(found)

    def offer(self, block: object) -> None:
        """What dawqol.com says this person chose (api/stats.py block()). None: nothing more may be recorded. What they deleted, forgot
        or turned off since goes here too, so that it never comes back. A switch turned on again: what began before it has none of those,
        and an open stretch from before ends, so that what follows has them. The block says when it was made ("now"), by dawqol.com's
        clock: a stretch's times are compared with the block's, and sent, in that clock."""
        made = block.get("now") if isinstance(block, dict) else None
        block = clean_block(block)
        with self._lock:
            if not self._person:
                return
            self._behind = min(max(made - int(self._clock()), -MOST_OFF), MOST_OFF) if type(made) is int and made > 0 else 0
            if block is None:
                for stretch in list(self._open.values()):
                    self._close(stretch, stretch["ended"])
            elif block["keep"] == "no":
                self._stretches, self._open, self._busy = [], {}, {}
            else:
                forgotten, kept = dict(block["forgotten"]), []
                for stretch in self._stretches:
                    began = stretch["began"] + self._behind  # by dawqol.com's clock
                    if began < block["forgot"] or forgotten.get(project_hash(stretch["project"]), -1) > began:
                        if stretch["_open"]:
                            self._open.pop(stretch["_pid"], None)
                        continue
                    names = block["names"] and began >= block["names_from"]  # on, and not turned off since it began
                    plugins = block["plugins"] and began >= block["plugins_from"]
                    if not names and stretch["project"]:
                        stretch["project"], stretch["_dirty"] = "", True
                    if not plugins and (stretch["plugins"] or stretch["places"]):
                        stretch["plugins"], stretch["places"], stretch["_dirty"] = {}, {}, True
                    if stretch["_open"] and (names, plugins) != (block["names"], block["plugins"]):  # or what follows would lose them with it
                        self._close(stretch, stretch["ended"], cut=True)
                    kept.append(stretch)
                self._stretches = kept
                if block["keep"] == "yes" and not self._sends():  # they just said yes: all of it goes
                    for stretch in kept:
                        stretch["_dirty"] = True
            self._block = block
            self._write()
            news = self._sends() and any(stretch["_dirty"] and self._sendable(stretch) for stretch in self._stretches)
        if news:
            self.on_change()

    def unsent(self, everything: bool = False) -> List[dict]:
        """The "stats" messages for dawqol.com: what changed since the last ones, or everything it keeps (a new connection)."""
        with self._lock:
            if not self._sends():
                return []
            chosen = [stretch for stretch in self._stretches if self._sendable(stretch) and (everything or stretch["_dirty"])]
            for stretch in chosen:
                stretch["_dirty"] = False
            rest, messages = [wire(stretch, self._behind) for stretch in chosen], []
            while rest:
                part = fitting(rest) or rest[:1]
                messages.append({"type": "stats", "journal": self._journal, "stretches": part})
                rest = rest[len(part):]
            return messages

    def rendered(self, render: dict) -> None:
        """A new render in a folder that somebody picked (Folders.on_render). It counts for Live when Live was in use not long before,
        and only while it records: FL Studio's exports are in its title already."""
        with self._lock:
            if not self._recording():
                return
            now = int(self._clock())
            recent = [stretch for stretch in self._stretches if stretch["_used"] and now - stretch["_used"] <= RENDER_SECONDS]
            last = max(recent, key=lambda stretch: stretch["_used"], default=None)
            if not last or last["daw"] != "live":
                return
            last["renders"] += 1
            last["_dirty"] = True
            news = self._save(now, True)
        if news:
            self.on_change()

    def overview(self) -> dict:
        """For the loader's state: whether it records, so that the profile knows which loaders still need an update."""
        with self._lock:
            return {"on": self._recording()}

    def stop(self) -> None:
        with self._lock:
            if self._person:
                self._write()

    def _save(self, now: int, force: bool = False) -> bool:
        """Writes it down at most once a minute, unless something closed. Whether there's something new to send."""
        if not self._person or not force and now - self._saved < WRITE_SECONDS:
            return False
        self._saved = now
        self._stretches = [stretch for stretch in self._stretches if stretch["_open"] or stretch["ended"] >= now - DAYS * DAY]
        extra = len(self._stretches) - MOST_STRETCHES
        if extra > 0:
            gone = {id(stretch) for stretch in sorted((each for each in self._stretches if not each["_open"]), key=lambda each: each["ended"])[:extra]}
            self._stretches = [stretch for stretch in self._stretches if id(stretch) not in gone]
        self._write()
        return self._sends() and any(stretch["_dirty"] and self._sendable(stretch) for stretch in self._stretches)

    def _write(self) -> None:
        try:
            write_json(self._path, {"person": self._person, "journal": self._journal, "next": self._next, "block": self._block,
                                    "stretches": [{key: value for key, value in stretch.items() if key != "_dirty"} for stretch in self._stretches]})
        except OSError:
            log.warning("Could not save the DAW stats", exc_info=True)

    def _read(self) -> dict:
        try:
            found = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not (isinstance(found, dict) and isinstance(found.get("person"), str) and isinstance(found.get("journal"), str) and isinstance(found.get("stretches"), list)):
            return {}
        return found

    def _take(self, found: dict) -> None:
        """What _read found. An open stretch goes on only if its DAW still runs, as the same process."""
        self._journal, self._next = found["journal"], found["next"] if type(found.get("next")) is int else 1
        self._block = clean_block(found.get("block"))
        self._stretches = [stretch for stretch in found["stretches"] if isinstance(stretch, dict) and all(key in stretch for key in FIELDS)]
        for stretch in list(self._stretches):  # _close takes a short one out of the list
            stretch.update(_open=stretch.get("_open") is True, _pid=stretch.get("_pid", 0), _cut=stretch.get("_cut") is True, _used=stretch.get("_used", 0), _dirty=False)
            if stretch["_open"]:
                if stretch["run"] and self._started(stretch["_pid"]) == stretch["run"]:
                    self._open[stretch["_pid"]] = stretch
                else:
                    self._close(stretch, stretch["ended"])
