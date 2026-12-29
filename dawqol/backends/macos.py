"""The DAWs' windows on a Mac.

Everyone may know where windows are, but accessibility tells what they're called, once somebody has allowed it (see mac.py). Without it an
open DAW is still found. Live also writes down which set it opens, so only FL's project and the plugins stay unknown then.

The DAW has to stop for a moment for each answer, and a Mac shows a sign while somebody uses accessibility. So a DAW is only asked again when
its windows have changed, and else every few seconds, because another project can be in the same window.

FL draws everything of its own inside its main window, where nobody can tell the Piano roll from the Mixer, and doesn't say which plugin a
window has. Those say "Shaping a sound".
"""

from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

import psutil

from ..daws import DAWS, LIVES_FOLDER, DawSpec, recognise
from . import Window, mac
from .mac import Box

IN_FRONT, BEHIND, BUSY = 5.0, 15.0, 2.0  # seconds after which a DAW is asked again though its windows are the same. BUSY: when it didn't answer
MENUS = 8  # menus, tips and the like are on this layer and above
SMALLEST = 100  # points. FL has tiny windows for things that nobody sees
OTHER = "window"  # the class of windows that are neither the main one nor a plugin's
LIVES_NOTES = Path.home() / "Library" / "Preferences" / "Ableton"
OPENED = re.compile(rb'^(\S{19}).*?(Going to load|Loading document) "(.+)"', re.M)
MOST_NOTES = 8 * 1024 ** 2  # how much of Live's notes to go through for the last set
# Live's own settings, in the languages it speaks. They can be the only window that's there while Live is on another desktop
SETTINGS = {"settings", "preferences", "einstellungen", "voreinstellungen", "réglages", "préférences", "paramètres", "ajustes", "preferencias",
            "configuración", "impostazioni", "preferenze", "設定", "環境設定", "设置", "偏好设置", "首选项"}
EXPORT = re.compile(r"audio ?/ ?v[ií]d[eé]o|オーディオ/ビデオ|音频/视频", re.I)  # Live's window for that isn't a plugin called "Export Audio"


@dataclass(frozen=True)
class Seen:
    """Another program's window."""
    title: str
    place: Optional[Box]
    layer: Optional[int]  # None when it's not on the screen


def near(one: Optional[Box], other: Optional[Box]) -> bool:
    """Whether it's the same place. macOS rounds one of them now and then."""
    return bool(one and other) and all(abs(a - b) <= 2 for a, b in zip(one, other))


def holds(place: Optional[Box], point: Tuple[float, float]) -> bool:
    return bool(place) and place[0] <= point[0] < place[0] + place[2] and place[1] <= point[1] < place[1] + place[3]


def size(window: Seen) -> int:
    return int(window.place[2] * window.place[3]) if window.place else 0


def visible(pids: Iterable[int]) -> Dict[int, List[Seen]]:
    """Every window of these programs that can be seen, front to back, but none of their menus and tips. Mostly nobody says what they're called."""
    found: Dict[int, List[Seen]] = {}
    for pid, layer, place, name in mac.on_screen(pids):
        if layer < MENUS and min(place[2:]) >= SMALLEST:
            found.setdefault(pid, []).append(Seen(name.strip(), place, layer))
    return found


def named(pid: int, shown: List[Seen]) -> List[Seen]:
    """The same with their titles, and behind them the ones that can't be seen. Raises NoAnswer."""
    program, known = mac.program(pid), []

    def add(window: mac.Element) -> None:
        known.append((str(mac.ask(window, "AXTitle") or "").strip(), mac.place(window)))

    for window in mac.ask(program, "AXWindows") or ():
        add(window)
    if not any(title for title, _ in known):  # some apps leave out windows there that they do have
        for which in ("AXMainWindow", "AXFocusedWindow"):
            window = mac.ask(program, which)
            if window is not None:
                add(window)
    windows = [Seen(next((title for title, place in known if title and near(place, each.place)), each.title), each.place, each.layer) for each in shown]
    return windows + [Seen(title, place, None) for title, place in known if not any(near(place, each.place) for each in shown)]


def is_plugin(spec: DawSpec, window: Seen) -> bool:
    """Live names a plugin's window after the plugin and its track. FL's plugins are in windows that float, with nothing written on them."""
    if spec.plugin_title:
        return window.layer != 0 and bool(spec.plugin_title.match(window.title)) and not EXPORT.search(window.title)
    return bool(window.layer)


def main_window(spec: DawSpec, windows: List[Seen]) -> Optional[Seen]:
    """The one with the project's name."""
    own = [each for each in windows if each.title and not each.layer and not is_plugin(spec, each)]
    if spec.key == "fl":
        return next((each for each in own if spec.title_suffix.search(each.title)), None)
    return max((each for each in own if each.title.lower() not in SETTINGS), key=size, default=None)


# ---------- What Live writes down ----------

class LivesNotes:
    """Live's Log.txt, which says what it opens. It goes on in the same file every time that Live is started."""

    def __init__(self):
        self._path: Optional[Path] = None
        self._read = 0
        self._template = b""
        self._title = ""

    def open_set(self, version: str, since: float) -> str:
        """The name of the set that was opened last, but not before "since". Empty for a new one, and when nobody knows. It isn't written
        down when somebody saves it under another name."""
        try:
            found = max(((path.stat().st_mtime, path) for path in LIVES_NOTES.glob(f"Live {version}*/Log.txt")), default=None)
            if not found:
                return ""
            path, length = found[1], found[1].stat().st_size
            if path != self._path or length < self._read:
                self._path, self._read, self._template, self._title = path, max(0, length - MOST_NOTES), b"", ""
            if length > self._read:
                with open(path, "rb") as file:
                    file.seek(self._read)
                    new = file.read(length - self._read)
                new = new[:new.rfind(b"\n") + 1]  # the last line may still be on its way
                self._read += len(new)
                self._go_through(new, since)
        except OSError:
            pass
        return self._title

    def _go_through(self, lines: bytes, since: float) -> None:
        for when, what, which in OPENED.findall(lines):
            if what == b"Going to load":
                self._template = which  # Live opens this file next, but for a new set
                continue
            is_new = which == self._template or self._is_older(when, since)
            self._title = "" if is_new else os.path.splitext(os.path.basename(which.decode("utf-8", "replace")))[0]
            self._template = b""

    @staticmethod
    def _is_older(when: bytes, since: float) -> bool:
        try:
            return datetime.fromisoformat(when.decode("ascii")).timestamp() < since - 5
        except (ValueError, OSError, OverflowError):
            return False


# ---------- Each open DAW ----------

class _Daw:
    def __init__(self, pid: int, exe: str, spec: DawSpec, version: str):
        self.pid, self.exe, self.spec, self.version = pid, exe, spec, version
        self._title: Optional[str] = None  # of the main window, as the DAW said the last time
        self._area = 0
        self._shown: Optional[Tuple[List[Seen], bool]] = None  # what was there when the DAW was asked, and whether it was in front
        self._ask_again = 0.0
        self._windows: List[Seen] = []  # all but the main one, front to back
        self._used: Optional[Seen] = None  # one of those
        self._asked_for = False
        self._notes = LivesNotes()
        try:
            self._started = psutil.Process(pid).create_time()
        except psutil.Error:
            self._started = 0.0

    def windows(self, shown: List[Seen], in_front: bool) -> List[Window]:
        now, new = time.monotonic(), None
        if (shown, in_front) != self._shown or now >= self._ask_again:
            self._shown, self._ask_again = (shown, in_front), now + (IN_FRONT if in_front else BEHIND)
            try:
                new = self._look(shown, in_front)
            except mac.NoAnswer:
                self._ask_again = now + BUSY  # until then everything is as it was
        if in_front:
            self._used = new or self._in_use(shown)
        title = self._title
        if title is None:
            title = self._notes.open_set(self.version, self._started) if self.spec.key == "live" else ""
        found = [Window(self.pid, title, self.exe, self.spec.main_class, in_front and not self._used, self._area)]
        for each in self._windows:
            kind = (self.spec.sound_class or min(self.spec.plugin_classes)) if is_plugin(self.spec, each) else OTHER
            found.append(Window(self.pid, each.title, self.exe, kind, in_front and each == self._used, size(each)))
        return found

    def _look(self, shown: List[Seen], in_front: bool) -> Optional[Seen]:
        """What the windows are called and which ones are there. Returns a plugin that wasn't there before."""
        windows, may_ask = shown, mac.may_ask(self.spec.bundle)
        if may_ask:
            windows = named(self.pid, shown)
        elif in_front and not self._asked_for and mac.allowed():  # only for other apps so far, or somebody wants to be asked each time
            self._asked_for = True
            mac.ask_to_allow(self.spec.bundle)
        main = main_window(self.spec, windows)
        if main:
            self._title, self._area = main.title, size(main)
            if self.spec.key == "live" and self.version.isdigit() and int(self.version) < 12:
                self._title = LIVES_FOLDER.sub(r"\1", main.title)  # "Song  [Song Project]". Later ones only say "Song"
        elif not may_ask:
            self._title = None  # or else Live is on another desktop, and has the same project as before
        if not in_front:
            return None  # a DAW hides its plugins while another app is in front, but they're still open
        before = self._windows
        self._windows = [each for each in windows if each.layer is not None and each != main and (each.title or is_plugin(self.spec, each))]
        return next((each for each in self._windows if is_plugin(self.spec, each) and not any(
            each.title == old.title and (each.title or near(each.place, old.place)) for old in before)), None)

    def _in_use(self, shown: List[Seen]) -> Optional[Seen]:
        """The main window keeps the keyboard while somebody turns a plugin's knobs, so a plugin is in use while the mouse is on it."""
        point = mac.pointer()
        under = next((each for each in shown if holds(each.place, point)), None)
        used = next((each for each in self._windows if near(each.place, under.place)), None) if under else self._used
        if used in self._windows and is_plugin(self.spec, used):
            return used
        first = next((each for each in shown if not each.layer), None)  # like a detached Mixer
        return next((each for each in self._windows if first and near(each.place, first.place)), None)


class _Lister:
    """The engine asks every second, and the Cleaner before it looks for what nobody needs any more."""

    def __init__(self):
        self._lock = threading.Lock()
        self._open: Dict[int, _Daw] = {}

    def __call__(self) -> List[Window]:
        with self._lock:
            before, self._open = self._open, {}
            for pid, exe in mac.open_apps(*(spec.bundle for spec in DAWS)):
                daw, known = before.get(pid), recognise(exe)
                if daw and daw.exe == exe:
                    self._open[pid] = daw
                elif known:
                    self._open[pid] = _Daw(pid, exe, *known)
            shown, front = visible(self._open) if self._open else {}, mac.front() if self._open else 0
            order = sorted([*shown, *(pid for pid in self._open if pid not in shown)], key=lambda pid: pid != front)
            return [window for pid in order for window in self._open[pid].windows(shown.get(pid, []), pid == front)]


list_windows = _Lister()
