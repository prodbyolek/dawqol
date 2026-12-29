"""Audio Monitor's own process, `dawqol --monitor PIPE`: it hears, measures and draws. The loader starts it (monitor_host.py), tells it
what to show, and it's gone with the loader.

An error in here ends it. The loader then gives the DAW its space back and starts another one. The loader doesn't notice one that hangs without
ending: that one goes when the DAW closes, when Audio Monitor is switched off, or with the loader."""

from __future__ import annotations

import faulthandler
import functools
import logging
import logging.handlers
import math
import struct
import sys
import time
from dataclasses import dataclass, replace
from time import perf_counter, process_time
from typing import Any, Callable, Dict, List, Optional, Tuple

import psutil
from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QGuiApplication
from PySide6.QtNetwork import QLocalSocket

from . import __version__, dqm, monitor_slots
from .backends import monitor_windows as windows
from .config import data_dir
from .dqm import Dqm, Numbers
from .meters import measuring, value
from .monitor_hear import EVERYTHING, Ear, Words
from .monitor_layout import Screen, Spot, chosen, placed, screens, spots
from .monitor_look import look
from .monitor_paint import Readouts
from .monitor_readouts import EAR_REST, WHOLE, EarRest, Playbacks, streaming_words
from .monitor_shared import SLOT, SLOTS, read, slot_at
from .monitor_slots import LONGEST, Copy
from .monitor_song import Song, song_of, stretch
from .monitor_view import MonitorWindow
from .monitor_wire import Broken, Reader, pack
from .routes import Route, fl_route, live_route

log = logging.getLogger(__name__)

EACH, KEYS = 200, 33  # ms between two looks at the DAW, and at the keys that hold a ghost
TRIED = 3.0  # s that something counts which somebody only tries on the page
ROUTE = 2.0  # s between two looks at what the DAW noted about its driver
NAP = 10.0  # s without a look: the computer was asleep
WEIGHED = 10.0  # s over which it's measured how much work the pictures are
NOTED = (60.0, 600.0)  # s until that's written down the first time, and then each time
FADED = 500  # ms until it ends in any case, once it's told to

RATES, FASTEST = (30.0, 60.0), 250.0  # pictures a second for Light and Normal. Smooth has the screen's own, up to so many
HEAVY, PART, EASY = 4.0, .2, .8  # it may take so many ms for a picture, and this part of a core. There are only more of them when they'd take this part of both
TIRED, RESTED = 30.0, 60.0  # s of too much until there are fewer pictures, and s in which there could be more until there are
SILENT, SLOW = 60.0, 200  # s of silence until there are only a few, and the ms between two of those. By then every picture has scrolled empty
SONG = .1  # s between two looks at the song, while a copy of the plugin is followed
UNSAID = .5  # s after the plugin's last word that its song has stopped: the DAW no longer calls it (Smart disable, a slot switched off)
STILL = -60.0  # LUFS momentary: at or below it the sound has stopped, as dqm counts it (native/dqm/loudness.c)
EDGE = 30_000_000  # ns: dqm works sound that's older than this, so that's where the Waveform's newest column ends
NOTE = 20.0  # s that the ear-rest note stays
FRESH = 1.0  # s after sound came in which its loudness still counts for ear rest. Without any, the time counts as quiet


class Pace:
    """How many ms to the next picture. A screen shows a new one so many times a second, and ours come with every one of those, or with
    every second or third, so that they move evenly. When that's too much work, only as many fewer as it takes."""

    def __init__(self, refresh: float, wanted: int) -> None:
        """wanted: 0 Light, 1 Normal, 2 Smooth."""
        self._refresh = refresh if refresh > 1 else 60.0
        every = [max(1, round(self._refresh / rate)) for rate in RATES] + [math.ceil(self._refresh / FASTEST)]
        self._most, self._every, self._fewest = every[wanted], every[wanted], every[0]  # pictures of the screen for one of ours
        self._way, self._since = 0, 0.0  # whether there should be fewer (1) or could be more (-1), and since when

    def next(self, painting: float, cpu: float, silent: float, now: float) -> int:
        """painting: ms that nearly every picture takes. cpu: the part of a core that all of it takes. silent: for how many s."""
        if silent >= SILENT:
            self._way = 0  # so few of them say nothing about the time after it
            return SLOW
        wanted = max(self._fits(painting, cpu, 1), min(self._fits(painting, cpu, EASY), self._every))
        way = (wanted > self._every) - (wanted < self._every)
        if way != self._way:
            self._way, self._since = way, now
        elif way and now - self._since >= (TIRED if way > 0 else RESTED):
            self._every, self._since = wanted, now
        return int(1000 * self._every / self._refresh)

    def _fits(self, painting: float, cpu: float, part: float) -> int:
        """How many pictures of the screen for one of ours keep it within this part of what it may take. Half as many are half the work."""
        if painting > part * HEAVY:
            return self._fewest
        return min(max(math.ceil(self._every * cpu / (part * PART)), self._most), self._fewest)


@dataclass(frozen=True)
class Showing:
    visible: bool
    dock: bool  # it has a strip of the screen for itself


def showing(spot: Spot, settings: dict, shows: bool, front: bool, covered: bool, filled: bool) -> Showing:
    """shows: the DAW can be seen. front: somebody works in it. covered: a game or a film fills the window's screen. filled: the DAW itself does, as Live
    after F11. A bar at the edge would lie on its play button then, unless clicks go through it."""
    docked, keeps = spot.kind == "docked", not spot.ghost or value(settings, "open.keep_space_in_ghost") == 1
    hidden = covered or filled and docked and not spot.ghost
    return Showing(shows and not hidden and (front or value(settings, "open.only_over_daw") == 0), shows and docked and keeps)


def born(pid: int) -> float:
    """When this program was started. When nobody knows, nothing counts that it wrote down until now."""
    try:
        return psutil.Process(pid).create_time()
    except psutil.Error:
        return float("inf")


def open_page(address: str) -> None:
    QDesktopServices.openUrl(QUrl(address))


def _rows(value: Any) -> List[dict]:
    """The streaming table's rows, as the host sends them. One without an id and a name is left out."""
    return [row for row in value if isinstance(row, dict) and isinstance(row.get("id"), str) and isinstance(row.get("name"), str)] if isinstance(value, list) else []


def song_in(raw: Optional[bytes], copy: Copy, second: int, before: Optional[Song], now: Optional[int] = None) -> Optional[Song]:
    """The song that a copy of the plugin says, in what shared() has read: the one from before while it's being written. `second` is how
    often the plugin's clock ticks in a second, and dqm's is in ns. `now` is that clock (windows.ticks()[0]): a song whose last word is
    more than UNSAID old by then doesn't play, because the DAW no longer calls the plugin. Without `now`, the song is as it says."""
    if raw is None or len(raw) < slot_at(SLOTS):
        return None
    (owner, owned, _), (instance, which, _) = SLOT["owner"], SLOT["instance"]
    for number in range(SLOTS):
        start = slot_at(number)
        if struct.unpack_from("<" + owned, raw, start + owner)[0] == copy.owner and struct.unpack_from("<" + which, raw, start + instance)[0] == copy.instance:
            slot = read(raw[start:slot_at(number + 1)])
            if slot["seq"] % 2:
                return before
            song = song_of(slot, lambda ticks: ticks * 1_000_000_000 // second)
            return replace(song, playing=False) if song and now is not None and now - slot["at_time"] > UNSAID * second else song
    return None


class Meters(QObject):
    """What the loader says, and what's done about it."""

    ended = Signal()

    def __init__(self, pipe: str, clock: Callable[[], float] = time.monotonic):
        super().__init__()
        self.panes: Dict[str, MonitorWindow] = {}  # its windows: "main", and each meter that's popped out
        self.numbers: Optional[Numbers] = None
        self._clock, self._dqm = clock, None
        self._site, self._data, self._place, self._daw = "", {}, {}, {}
        self._tried: Optional[dict] = None  # what somebody only tries on the page
        self._until = 0.0  # and when that's over
        self._settings: dict = {}
        self._which, self._spots = "both", {}  # the layout that shows, and each window's place in it
        self._there: List[Screen] = []
        self._pulls = 0  # how often somebody has pulled at one of them
        self._waits = self._front = self._going = self._gone = False  # something new waits until a drag is over; the DAW is in front; it's told to go; it's gone
        self._hidden = self._ghost = False  # by Audio Monitor's own shortcuts, until the next press or until it ends: nothing of them is kept
        self._ear: Optional[Ear] = None
        self._words: Optional[Words] = None
        self._output = ""  # Windows' usual one, when it matters
        self._copies: List[Copy] = []  # of the plugin, in this DAW
        self._copy: Optional[Copy] = None  # the one that's followed
        self._everything = False  # that's what comes from Windows, instead of only the DAW's sound
        self._error = 0.0  # what Windows said the last time, when it wasn't heard
        self._route, self._born, self._asked = Route(), 0.0, 0.0
        self._rate, self._pace = (60.0, 1), Pace(60.0, 1)
        self._looked = self._came = 0.0  # when it looked the last time, and when there was new sound
        self._platforms: List[dict] = []  # the streaming table's rows
        self._row: Optional[dict] = None  # the one that the page chose
        self._streaming: Tuple[str, str] = ("", "")
        self._streamed: Optional[tuple] = None  # what those words are of
        self._playbacks, self._telling = Playbacks(), False  # whether the host was told of a line so far that runs
        self._song: Optional[Song] = None
        self._song_at = -math.inf
        self._start = 0  # where the song's stretch of play began (monitor_song.stretch)
        self._rest: Optional[EarRest] = None
        self._minutes = -1  # that ear rest has
        self._rested = clock()  # when it counted the last time
        self._note, self._note_at = "", 0.0
        self._times: List[float] = []
        self._painting = self._cpu = self._spent = self._weighed = self._noted = 0.0
        self._drawing = QTimer(self, timerType=Qt.PreciseTimer)
        self._drawing.timeout.connect(self.draw)
        self._looking = QTimer(self, interval=EACH)
        self._looking.timeout.connect(self.look)
        self._watching = QTimer(self, interval=KEYS)
        self._watching.timeout.connect(self._watch)
        self._reader = Reader()
        self._socket = QLocalSocket(self)
        self._socket.readyRead.connect(self._listen)
        self._socket.disconnected.connect(self.leave)
        self._socket.connectToServer(pipe)
        QTimer.singleShot(0, self._meet)

    # The host

    def _meet(self) -> None:
        if not self._socket.waitForConnected(5000):  # the loader is gone before it began
            log.warning("Nobody is at the other end (%s)", self._socket.errorString())
            self.leave()

    def say(self, message: dict) -> None:
        self._socket.write(pack(message))
        self._socket.flush()

    def _listen(self) -> None:
        try:
            for message in self._reader.feed(bytes(self._socket.readAll().data())):
                self._hear(message)
        except Broken as error:
            log.error("The loader talks nonsense (%s)", error)
            self.leave()

    def _hear(self, message: dict) -> None:
        do = message.get("do")
        if do == "quit":
            self._go()
        elif self._gone or self._going:
            pass
        elif do == "start" and not self._dqm:
            self._site, self._data, self._place = message["site"], message["data"], message["place"]
            self._platforms = _rows(message.get("platforms"))
            self._dqm = Dqm()
            self._noted = self._clock() + NOTED[0]
            self._follow(message["daw"])
            self._looking.start()
            self.say({"is": "ready"})
        elif not self._dqm:
            pass  # it begins with "start"
        elif do == "daw":
            self._follow(message["daw"])
        elif do == "data":
            self._tried, self._data = None, message["data"]
            if "platforms" in message:  # if not, the table is as it was
                self._platforms = _rows(message["platforms"])
            new = message["place"]
            if message["heard"] >= self._pulls:  # if not, the host said this before it heard of the last pull
                self._place = new
            else:
                self._place = {**self._place, "hear": new.get("hear")}  # no pull changes that
            self._arrange()
        elif do == "try":
            self._tried, self._until = message["data"], self._clock() + TRIED
            self._arrange()
        elif do == "key":
            self._press(message.get("what"))

    def _press(self, what: Any) -> None:
        """One of Audio Monitor's own shortcuts, while the DAW is in front: the windows go or come back, the main one is a ghost or
        isn't, the Spectrum's line is held or let go."""
        if what == "show":
            self._hidden = not self._hidden
            self.look()
        elif what == "ghost":
            self._ghost = not self._ghost
            self._arrange()
        elif what == "freeze":
            self._dqm.freeze(not any(pane.holds() for pane in self.panes.values()))
            self.draw()

    def _go(self) -> None:
        """Out it fades. The DAW has its space back at once."""
        self._last_line()
        self._going = True
        for pane in self.panes.values():
            pane.appear(False, False)
        if any(pane.isVisible() for pane in self.panes.values()):
            QTimer.singleShot(FADED, self.leave)
            self.draw()
        else:
            self.leave()

    def _last_line(self) -> None:
        """A playback whose sound has stopped, which dqm would end in a few seconds, leaves its line now: the child is going. One that
        still sounds leaves none, as when the DAW goes in the middle of it."""
        numbers = self.numbers
        if numbers is not None and numbers.playing and not numbers.momentary > STILL:
            line = self._playbacks.finish()
            if line:
                self.say({"is": "played", "line": line})

    def leave(self) -> None:
        if self._gone:
            return
        self._gone = True
        for timer in (self._drawing, self._looking, self._watching):
            timer.stop()
        for pane in self.panes.values():
            pane.leave()
        self._left, self.panes = self.panes, {}  # Qt may be in the middle of an event of one of them, so they stay in memory
        if self._dqm:
            self._dqm.close()
        self.ended.emit()

    # The DAW and its sound

    def _follow(self, daw: dict) -> None:
        before, self._daw = self._daw, daw
        if daw["pid"] != before.get("pid"):
            self._ear, self._born, self._asked = Ear(daw["key"]), born(daw["pid"]), -ROUTE
            self._playbacks.forget()  # what's heard from now on is another DAW's
            self._stop_telling()
            self._follow_copy(None)
            self._hear_everything(False)
            self._listen_to_it()
        self._arrange()

    def _listen_to_it(self) -> None:
        self._dqm.hear(self._daw["pid"])
        self._looked, self._weighed = self._clock(), 0.0

    def _follow_copy(self, copy: Optional[Copy]) -> None:
        """The library is only told when it's another one."""
        was, self._copy = self._copy, copy
        if (copy and (copy.owner, copy.instance)) != (was and (was.owner, was.instance)):
            self._dqm.follow(windows.MEMORY, copy.owner, copy.instance) if copy else self._dqm.follow()

    def _hear_everything(self, on: bool) -> None:
        if on != self._everything:
            self._everything = on
            self._dqm.everything(on)

    def _tell_hearing(self, now: float) -> None:
        daw, before = self._daw, (self._words, self._output)
        if now - self._asked >= ROUTE:
            self._asked, self._route = now, fl_route(daw["version"]) if daw["key"] == "fl" else live_route(daw["version"], self._born)
        everything, picked = monitor_slots.wanted(self._place, daw["key"])
        self._copies = monitor_slots.copies(windows.shared(), lambda pid, started: windows.is_the_daws(pid, started, daw["pid"]), *windows.ticks(), self._copies)
        self._follow_copy(monitor_slots.chosen(self._copies, picked, self._copy))
        heard, known = self._dqm.heard(), self._error
        self._error = heard.error
        if heard.error not in (0, known):
            log.warning("Windows says 0x%08X at step %d", int(heard.error), heard.step)
        output = self._dqm.device(True)[:LONGEST]
        self._words = words = self._ear.look(heard, self._route, self._front, now, self._copy, self._copies, output)
        self._hear_everything(everything and not self._ear.by_itself)
        self._output = output if heard.source == EVERYTHING or not (self._ear.by_itself or self._copy) else ""
        if (words, self._output) != before:
            log.info("%s", words.sentence)
            self.say({"is": "hearing", "state": words.state, "by": words.by, "sentence": words.sentence, "fix": words.fix, "output": self._output})

    # What shows where

    def _arrange(self) -> None:
        """Every window as it should be now. While somebody pulls at one, it waits."""
        self._waits = any(pane.pulled for pane in self.panes.values())
        if self._waits:
            return
        data = self._data if self._tried is None else self._tried
        settings, theme = data.get("settings"), data.get("theme")
        self._settings, its = settings if isinstance(settings, dict) else {}, look(theme if isinstance(theme, str) else "")
        for key, wanted in measuring(self._settings).items():
            self._dqm.set(key, wanted)
        self._there = screens(QGuiApplication.instance())
        self._which, _ = chosen(data, self._daw["key"])
        self._spots = {spot.key: spot for spot in spots(data, self._place, self._daw["key"], self._there)}
        if self._ghost and "main" in self._spots:
            self._spots["main"] = replace(self._spots["main"], ghost=not self._spots["main"].ghost)
        for key in [key for key in self.panes if key not in self._spots]:
            self.panes.pop(key).leave()
        for key, spot in self._spots.items():
            if key in self.panes:
                self.panes[key].become(spot, self._settings, its)
            else:
                self.panes[key] = self._made(key, spot, its)
        rate = max((spot.screen.refresh for spot in self._spots.values()), default=60.0), int(value(self._settings, "look.frames"))
        if rate != self._rate:
            self._rate, self._pace = rate, Pace(*rate)
        service = data.get("service", "spotify-normal")  # from before P3 there's none
        service = service if isinstance(service, str) else "spotify-normal"
        rows = {row.get("id"): row for row in self._platforms}
        self._row, self._streamed = (rows.get(service) or rows.get("spotify-normal")) if service != "" else None, None
        minutes = EAR_REST[min(max(int(value(self._settings, "readouts.ear_rest")), 0), len(EAR_REST) - 1)]
        if minutes != self._minutes:
            self._minutes, self._rest, self._rested = minutes, EarRest(minutes), self._clock()
            self._show_note("")
        self.look()
        self.draw()

    def _made(self, key: str, spot: Spot, its) -> MonitorWindow:
        pane = MonitorWindow(self._dqm, spot, self._settings, its)
        pane.moved.connect(functools.partial(self._moved, key))
        pane.wants.connect(lambda what: open_page(f"{self._site}/app/monitor#{what}"))
        pane.clicked.connect(lambda what: self._dqm.reset(1))
        pane.strip.connect(lambda number: self.say({"is": "appbar", "window": number}))
        pane.woke.connect(self.draw)
        pane.snoozed.connect(self._snoozed)
        pane.rest(self._note if key == "main" else "")
        return pane

    def _moved(self, key: str, spot: Spot) -> None:
        """Somebody has pulled at it and let go."""
        was, self._pulls = self._place, self._pulls + 1
        self._place, self._spots[key] = placed(was, self._which, self._spots[key], spot), spot
        self.say({"is": "place", "place": self._place, "was": was})

    def look(self) -> None:
        """Five times a second: what the DAW does, and what comes from it."""
        if self._gone or self._going or not self._dqm:
            return
        now, daw = self._clock(), self._daw
        if now - self._looked >= NAP:
            self._listen_to_it()
        self._looked = now
        if self._tried is not None and now >= self._until:
            self._tried, self._waits = None, True
        if self._waits or screens(QGuiApplication.instance()) != self._there:
            self._arrange()
            if not self._waits:
                return  # it has looked by itself
        shows, front, was_in_front = windows.shows(daw["window"]), windows.in_front(daw["pid"]), self._front
        self._front = front
        for pane in self.panes.values():
            left, top, right, bottom = pane.place
            x, y = (left + right) // 2, (top + bottom) // 2
            now_it = showing(pane.spot, self._settings, shows, front, windows.covered(x, y, daw["pid"]), windows.fills(daw["window"], x, y))
            pane.appear(now_it.visible and not self._hidden, now_it.dock and not self._hidden)
            if front and not was_in_front:
                windows.lift(pane.number)
        ghosts = any(pane.spot.ghost and pane.isVisible() for pane in self.panes.values())
        if ghosts != self._watching.isActive():
            self._watching.start() if ghosts else self._watching.stop()
        self._tell_hearing(now)
        self._weigh(now)
        if not self._drawing.isActive():
            self.draw()

    def _watch(self) -> None:
        for pane in self.panes.values():
            pane.watch_keys()

    # The pictures

    def draw(self) -> None:
        """One picture of everything, and then the next one in time. While nobody sees any, only the measuring goes on, as often as look() asks."""
        if self._gone or not self._dqm:
            return
        began, now, at = perf_counter(), self._clock(), dqm.now()
        before, self.numbers = self.numbers, self._dqm.frame(at)
        if not before or before.worked_seconds != self.numbers.worked_seconds:
            self._came = now
        readouts = self._readouts(now, at)
        for pane in self.panes.values():
            pane.draw(self.numbers, self._words.short if self._words else "", readouts)
        if not any(pane.isVisible() for pane in self.panes.values()):
            self._drawing.stop()
            if self._going:
                self.leave()
            return
        self._times.append(1000 * (perf_counter() - began))
        silent = 0.0 if any(pane.busy for pane in self.panes.values()) else max(self.numbers.silent_seconds, now - self._came)
        wait = self._pace.next(self._painting, self._cpu, silent, now)
        if wait != self._drawing.interval() or not self._drawing.isActive():
            self._drawing.start(wait)

    # The readouts

    def _readouts(self, now: float, at: int) -> Readouts:
        """The playback's lines to the host, ear rest, and what the bar shows besides the numbers. `at` is dqm's clock."""
        numbers = self.numbers
        if not self._copy:
            self._song, self._start = None, 0
        elif now - self._song_at >= SONG:
            ticks, second = windows.ticks()
            song = song_in(windows.shared(), self._copy, second, self._song, ticks)
            self._song_at, self._start, self._song = now, stretch(song, self._song, self._start), song
        finished, so_far = self._playbacks.see(numbers, at, self._song)
        if finished:
            self.say({"is": "played", "line": finished})
        if so_far:
            self._telling = True
            self.say({"is": "playing", "line": so_far})
        elif not (numbers.playing and numbers.playback_began > 0):
            self._stop_telling()
        self._count_rest(now, numbers)
        ended, part = not numbers.playing, not numbers.playback_seconds >= WHOLE or self._playbacks.looped
        streamed = (numbers.integrated, numbers.max_true_peak, ended, part)
        if streamed != self._streamed:
            self._streamed, self._streaming = streamed, streaming_words(numbers, self._row, ended, part)
        return Readouts(self._streaming, self._song, at - EDGE, start=self._start, service=self._row["id"] if self._row else "")

    def _stop_telling(self) -> None:
        """The host hears once that nothing plays any more, after lines so far."""
        if self._telling:
            self._telling = False
            self.say({"is": "playing", "line": None})

    def _count_rest(self, now: float, numbers: Numbers) -> None:
        """Ear rest counts by this clock. Time without sound counts as quiet, and so does a gap of NAP or more: the computer slept."""
        passed, self._rested = now - self._rested, now
        if self._note and now - self._note_at >= NOTE:
            self._show_note("")
        fresh = passed < NAP and now - self._came < FRESH
        words = self._rest.see(numbers.momentary if fresh else -math.inf, max(passed, 0.0)) if self._rest else ""
        if words:
            self._show_note(words)

    def _show_note(self, words: str) -> None:
        self._note, self._note_at = words, self._clock()
        main = self.panes.get("main")
        if main:
            main.rest(words)

    def _snoozed(self) -> None:
        self._note = ""
        if self._rest:
            self._rest.snooze()

    def _weigh(self, now: float) -> None:
        """How much work it was in the last ten seconds."""
        passed = now - self._weighed
        if passed < WEIGHED:
            return
        spent, times = process_time(), sorted(self._times)
        if self._weighed:
            self._cpu, self._painting = (spent - self._spent) / passed, times[int(.95 * len(times))] if times else 0.0
            if now >= self._noted:
                self._noted = now + NOTED[1]
                log.info("%.1f pictures a second, 95 %% of them in %.1f ms, %.0f %% of a core", len(times) / passed, self._painting, 100 * self._cpu)
        self._weighed, self._spent, self._times = now, spent, []


def keep_notes():
    """Its own log, and what's left of it after a crash. The file has to stay open as long as it runs."""
    data_dir().mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(data_dir() / "monitor-log.txt", maxBytes=512 * 1024, backupCount=1, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", handlers=[handler])
    crash = data_dir() / "monitor-crash.txt"
    if crash.exists() and crash.stat().st_size:
        log.warning("It ended like this the last time:\n%s", crash.read_text(encoding="utf-8", errors="replace"))
    file = open(crash, "w", encoding="utf-8")
    faulthandler.enable(file)
    return file


def fell(meters: Meters, *error) -> None:
    """Something in here went wrong."""
    log.critical("Audio Monitor ends because of an error", exc_info=error)
    try:
        meters.leave()
    finally:
        QGuiApplication.exit(1)


def run(pipe: str) -> int:
    windows.no_boxes()
    notes = None
    try:
        notes = keep_notes()
    except OSError:
        pass  # a full disk, say. It measures all the same
    log.info("dawqol %s, Audio Monitor starts", __version__)
    app = QGuiApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)
    meters = Meters(pipe)
    meters.ended.connect(app.quit)
    sys.excepthook = functools.partial(fell, meters)  # Qt's side calls it too, for whatever an event or a timer began
    code = app.exec()
    meters.leave()
    del meters
    log.info("Audio Monitor ends")
    if notes:
        faulthandler.disable()
        notes.close()
    return code
