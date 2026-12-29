"""Puts the plugin "dawqol Monitor" where FL Studio and Live look for plugins, keeps it up to date and takes it out again. The page asks for it with
a click (monitor_host.py), Windows does it (backends/monitor_plugin_windows.py), and this says when, and how it went.

What the page hears (overview):
  installed  "" it isn't there, "yes", "old" an older one, "changed" its files aren't what was built, "gone" dawqol put it in, and something else took
             it away
  asks       "yes" Windows asks before anybody may write into that folder, "password" it wants an administrator's password for it, too
  blocked    Windows' Smart App Control would let no DAW load it
  what       the last thing that was asked for: "add" (that also brings an older or a changed one in order) or "remove"
  step       how far it is: "waits" for both DAWs to be closed, "works", "done" or "failed". "" when nobody asked for anything, or somebody said No
  why        this one's own sentence for "waits" and "failed". Where it names the DAWs to close, it names only those that are open right then
  fl, live   whether they have found it (monitor_lights.py)
  copies     those in the DAW that's open: {"name" of the channel, "main": it's the Master or Main, "used": the meters follow it}

Neither DAW may have the file open while it's changed. So whatever changes or removes one that's there waits until both are closed, also across a restart
of the computer. But Windows' question only ever comes right after a click: where the folder is closed nothing waits, and nothing is updated by itself.

A thread looks every few seconds, and each job has one of its own, because Windows' question can stand for minutes."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Sequence, Tuple

import psutil

from .backends import monitor_plugin_windows as backend
from .backends.monitor_windows import is_the_daws, shared, ticks
from .checks import read_last
from .config import data_dir
from .folders import come_forward, write_json
from .install import is_older, settled
from .monitor_bundle import FILES, SIGNED, VERSION
from .monitor_lights import lights
from .monitor_slots import Copy, chosen, copies as copies_in

log = logging.getLogger(__name__)

HERE = Path(__file__).parent
LOOKS = 2.0  # s between two looks at the copies and at what waits
LIGHTS = 10.0  # at whether the DAWs have found it, while that's still to come
SELDOM = 60.0  # at what's installed, and at the lights when nothing is still to come
LATER = 600.0  # s until an update that nobody asked for is tried again
MOST = 8  # copies that the page hears of
RUNS = {"FL Studio": re.compile(r"FL(64)?( \([^)]*\))?\.exe|ilbridge\.exe|PluginManager\.exe|ILPluginScanner\d*\.exe", re.I),  # and what it loads plugins with
        "Live": re.compile(r"Ableton Live .*\.exe|Ableton Plugin Scanner\.exe", re.I)}
NAMES = {"fl": "FL Studio", "live": "Live"}  # the meters' keys

CLOSE_FIRST = "close first"  # a reason that's said with the DAWs that are open at that moment
WHY = {"rights": "Windows doesn’t allow this on this computer. Whoever looks after it can.", "broken": "The plugin in this loader is damaged. Download the loader again on dawqol.com."}
DONE = {"add": ("The plugin is updated", "FL Studio and Live have the new one from now on."), "remove": ("The plugin is out", "FL Studio and Live don’t have it any more.")}
FAILED = {"add": "The plugin isn’t updated", "remove": "The plugin is still there"}


class Damaged(Exception):
    """What this program brings along isn't what was built."""


def open_daws(exes: Optional[Iterable[str]] = None) -> Tuple[str, ...]:
    """FL Studio and Live, as far as they run, or anything of theirs that loads plugins. FL Studio first."""
    names = {exe or "" for exe in ([each.info["name"] for each in psutil.process_iter(["name"])] if exes is None else exes)}
    return tuple(daw for daw, runs in RUNS.items() if any(runs.fullmatch(name) for name in names))


def waits(open_daws: Sequence[str]) -> str:
    """While a change waits for the DAWs."""
    return f"Close {' and '.join(open_daws)}. The rest happens by itself." if open_daws else ""


def first(open_daws: Sequence[str]) -> str:
    """When Windows would ask, which it only ever does right after a click."""
    return f"Close {' and '.join(open_daws)} first, then click again. Windows asks you after that." if open_daws else "Click again. Windows asks you after that."


def stage(into: Path) -> Path:
    """The plugin in a folder of its own, as new files, so that a DAW sees that it's another one."""
    for name, right in FILES.items():
        kept = HERE / "plugin" / Path(name).name if getattr(sys, "frozen", False) else HERE.parent / "native" / "plugin" / "kept" / backend.BUNDLE / name
        try:
            raw = kept.read_bytes()
        except OSError as error:
            raise Damaged(str(error)) from error
        if hashlib.sha256(raw).hexdigest() != right:
            raise Damaged(f"{kept} is another one")
        path = into / "VST3" / backend.BUNDLE / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    return into


class Plugin:
    """Everything here may be called from any thread, and nothing waits. All of the work is done in look()."""

    def __init__(self, copies=backend, lights: Callable[[], Tuple[str, str]] = lights, open_daws: Callable[[], Tuple[str, ...]] = open_daws,
                 ask: Callable[[], None] = come_forward, say: Callable[[str, str], None] = lambda title, text: None, path: Optional[Path] = None,
                 clock: Callable[[], float] = time.monotonic):
        """copies: what puts it in and takes it out. lights: what FL Studio and Live have found. open_daws: which of them run. ask: right before Windows
        asks. say(title, text): shows a message on this computer."""
        self.on_change: Callable[[], None] = lambda: None
        self._windows, self._ask_lights, self._open_daws, self._ask, self._say, self._clock = copies, lights, open_daws, ask, say, clock
        self._path = path or data_dir() / "monitor-plugin.json"
        self._came: deque = deque()  # clicks, and how a job ended
        self._bell, self._resting, self._stopped = threading.Event(), True, False
        self._sought: Tuple[Optional[Tuple[str, int]], str] = (None, "")
        self._failing: set = set()
        self._installed, self._asks, self._blocked, self._lit = "", "", False, ("", "")
        self._copies: List[Copy] = []
        self._used: Optional[Copy] = None
        self._open: Tuple[str, ...] = ()  # the DAWs that the last look found open, for the sentences
        self._look_at, self._light_at, self._again = -1.0, -1.0, -1.0  # when it's time for the next one
        self._job: Optional[Tuple[str, str]] = None  # what, and by whom: a "click", "wait" for what has waited, or "itself"
        self._put, self._waits = self._read()  # whether dawqol put it in, and what waits for the DAWs
        self._noted = self._put, self._waits
        self._step = (self._waits, "waits", "") if self._waits else ("", "", "")
        self._before = self._step
        self._said = self._now()

    # What others may call

    def start(self) -> None:
        threading.Thread(target=self._run, name="dawqol's plugin", daemon=True).start()

    def stop(self) -> None:
        self._stopped = True
        self._bell.set()

    def rest(self, resting: bool) -> None:
        """While nobody is logged in who has Audio Monitor. A job that runs goes on, one that waits goes on later."""
        self._resting = resting
        self._bell.set()

    def order(self, what: str) -> None:
        self._came.append((self._clicked, what))
        self._bell.set()

    def look_for(self, daw: Optional[Tuple[str, int]], picked: str) -> None:
        """daw: the one that's open, and its process. picked: the channel whose copy somebody wants, "" for the Master or Main."""
        self._sought = daw, picked
        self._bell.set()

    @property
    def working(self) -> bool:
        return bool(self._job or self._came)

    def overview(self) -> dict:
        return self._said

    # One look after the other

    def _run(self) -> None:
        read_last()
        while not self._stopped:
            self.look()
            self._bell.wait(None if self._resting else LOOKS)
            self._bell.clear()

    def look(self) -> None:
        while self._came:
            does, what = self._came[0]
            self._try(does, what)
            self._came.popleft()  # only now, so that it's never between two jobs for whoever asks if it's working
        if not self._resting:
            now = self._clock()
            if now >= self._look_at:
                self._try(self._look_at_files)
            if not self._job:
                self._try(self._go_on)
            if now >= self._light_at:
                self._try(self._look_at_lights)
            self._try(self._look_for_copies)
            if self._step[1] == "waits" or self._step[2] == CLOSE_FIRST:
                self._try(self._look_at_daws)
        self._tell()

    def _try(self, work: Callable, *given) -> None:
        """Whatever goes wrong in one of them, the others go on."""
        try:
            work(*given)
            self._failing.discard(work.__name__)
        except Exception:
            if work.__name__ not in self._failing:  # not every two seconds
                log.exception("The plugin's %s went wrong", work.__name__)
            self._failing.add(work.__name__)

    def _tell(self) -> None:
        now = self._now()
        if now != self._said:
            self._said = now
            self.on_change()

    def _now(self) -> dict:
        what, step, why = self._step
        why = waits(self._open) if step == "waits" else first(self._open) if why == CLOSE_FIRST else why
        shown = sorted((each for each in self._copies if each.place != "early" or each is self._used), key=lambda each: (each is not self._used, each.number))[:MOST]
        return {"installed": self._installed, "asks": self._asks, "blocked": self._blocked, "what": what, "step": step, "why": why, "fl": self._lit[0], "live": self._lit[1],
                "copies": [{"name": each.name, "main": each.place == "main", "used": each is self._used} for each in shown]}

    # What's there

    def _look_at_files(self) -> None:
        self._look_at = self._clock() + SELDOM
        folder = self._windows.folder()
        there = self._windows.contents(folder / backend.BUNDLE)
        if there == FILES:
            self._installed = "yes"
        elif not there:
            self._installed = "gone" if self._put else ""
        else:
            version = self._windows.version_of(folder / backend.BUNDLE)
            self._installed = "yes" if is_older(VERSION, version) else "old" if is_older(version, VERSION) else "changed"  # a newer loader's stays as it is
        self._asks, self._blocked = self._windows.asks(folder), self._windows.blocked(SIGNED)

    def _look_at_lights(self) -> None:
        self._light_at = self._clock() + SELDOM
        self._lit = self._ask_lights(self._is_there())
        if self._is_there() and {"no", "unknown"} & set(self._lit):  # somebody may be waiting for it right now
            self._light_at = self._clock() + LIGHTS

    def _look_for_copies(self) -> None:
        daw, picked = self._sought
        self._copies = copies_in(shared(), lambda pid, started: is_the_daws(pid, started, daw[1]), *ticks(), self._copies) if daw else []
        self._used = chosen(self._copies, picked, self._used)

    def _is_there(self) -> bool:
        return self._installed not in ("", "gone")

    def _is_done(self, what: str) -> bool:
        return self._installed == "yes" if what == "add" else not self._is_there()

    def _outdated(self) -> bool:
        """Whether it can be brought up to date without a click."""
        return self._installed == "old" and not self._asks and not self._blocked

    def _both_closed(self) -> bool:
        return not self._sought[0] and not self._open_daws()

    def _look_at_daws(self) -> None:
        """Which DAWs are open: those that run, and the one that the meters know of."""
        found, known = self._open_daws(), NAMES.get(self._sought[0][0], "") if self._sought[0] else ""
        self._open = tuple(name for name in NAMES.values() if name in found or name == known)

    # What to do

    def _clicked(self, what: str) -> None:
        if self._resting or self._job:
            return
        self._try(self._look_at_files)
        if what == "add" and self._blocked:
            return
        if not self._is_done(what):
            return self._start(what, "click")
        waited = self._waits
        self._finish(what)
        if waited:  # it was to go, and stays
            self._step = "", "", ""

    def _go_on(self) -> None:
        """What waits, and an update that nobody has to ask for."""
        what, by = (self._waits, "wait") if self._waits else ("add", "itself")
        if by == "itself" and not (self._outdated() and self._clock() >= self._again and settled()) or not self._both_closed():
            return
        self._look_at_files()  # the last look was a while ago
        if by == "wait" and self._is_done(what):  # somebody else's loader was faster
            self._finish(what)
        elif by == "wait" or self._outdated():
            self._start(what, by)

    def _start(self, what: str, by: str) -> None:
        in_use = self._is_there() and not self._both_closed()
        if in_use and not self._asks:
            self._waits, self._step = what, (what, "waits", "")
            return self._note()
        self._waits = ""  # what runs isn't noted: if the computer goes off now, somebody clicks again
        self._note()
        if self._asks and (in_use or by != "click"):
            return self._fail(what, by, CLOSE_FIRST)
        log.info("The plugin: %s, by %s", what, by)
        self._job, self._before, self._step = (what, by), self._step, (what, "works", "")
        threading.Thread(target=self._work, args=(what, self._ask if by == "click" else None), name="dawqol's plugin job", daemon=True).start()

    def _work(self, what: str, ask: Optional[Callable[[], None]]) -> None:
        """On a thread of its own."""
        room = self._path.with_name("plugin")
        try:
            shutil.rmtree(room, ignore_errors=True)
            said = self._windows.put_in(stage(room), FILES, ask) if what == "add" else self._windows.take_out(ask)
        except Damaged as error:
            log.warning("The plugin in here is no good (%s)", error)
            said = "broken"
        except Exception:
            log.exception("The plugin: %s went wrong", what)
            said = "error"
        shutil.rmtree(room, ignore_errors=True)
        self._came.append((self._ended, said))
        self._bell.set()

    def _ended(self, said: str) -> None:
        (what, by), self._job = self._job, None
        log.info("The plugin: %s, %s", what, said)
        self._light_at = -1.0
        if said == "done":
            self._finish(what)
            if by == "wait":
                self._say(*DONE[what])
            return
        self._try(self._look_at_files)
        self._again = self._clock() + LATER
        if by == "itself":
            self._step = self._before
        elif said == "no" and by == "click":
            self._step = "", "", ""
        elif said == "used" and self._is_there() and not self._both_closed():  # one was opened right then
            self._start(what, by)
        else:
            self._fail(what, by, self._why(what, said))

    def _finish(self, what: str) -> None:
        self._put, self._waits, self._step = what == "add", "", (what, "done", "")
        self._note()
        self._try(self._look_at_files)

    def _fail(self, what: str, by: str, why: str) -> None:
        self._step = what, "failed", why
        if by == "wait":
            if why == CLOSE_FIRST:
                self._look_at_daws()
            self._say(FAILED[what], first(self._open) if why == CLOSE_FIRST else why)

    def _why(self, what: str, said: str) -> str:
        if said == "used":
            names = [name[:60] for name in dict.fromkeys(self._windows.users_of(self._windows.folder() / backend.BUNDLE / backend.LIBRARY) or ["A program"])][:3]
            who = " and ".join(filter(None, (", ".join(names[:-1]), names[-1])))
            return f"{who} still {'have' if names[1:] else 'has'} the plugin open. Close {'them' if names[1:] else 'it'}, then click again."
        if said.startswith("0x"):
            return f"Windows couldn’t {'copy it' if what == 'add' else 'take it out'} ({said}). Try again."
        return WHY.get(said, "That didn’t work. Try again.")

    # What's kept on this computer

    def _read(self) -> Tuple[bool, str]:
        try:
            found = json.loads(self._path.read_text(encoding="utf-8"))
            return found["put"] is True, found["waits"] if found["waits"] in ("add", "remove") else ""
        except (OSError, ValueError, LookupError, TypeError):
            return False, ""

    def _note(self) -> None:
        if (self._put, self._waits) != self._noted:
            try:
                write_json(self._path, {"put": self._put, "waits": self._waits})
                self._noted = self._put, self._waits
            except OSError as error:
                log.warning("Couldn't note how it is with the plugin (%s)", error)
