"""Picks a theme in Ableton Live on a Mac, the same way as live_windows.py: opens its Settings, chooses from the list there, and closes them.

Live's controls can be used through accessibility, once somebody has allowed it (see mac.py). Its list of themes closes when another app comes
in front. So Live is there for a second or two, and then the app that you were in is back.

The themes are inside of the app, and a Mac lets no other one write in there. Its owner can allow that in System Settings, but it's hard to find.
Whatever somebody picks in the Mac's own window for choosing folders is open to us as well, so that's what let_in() shows.
"""

from __future__ import annotations

import functools
import logging
import re
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Container, Iterator, List, Optional, Tuple

from ..daws import about_app, recognise
from ..skins import DEFAULT, LIVES_OWN
from . import mac
from .macos import LIVES_NOTES, SETTINGS, visible

log = logging.getLogger(__name__)

LIVE = "com.ableton.live"
PATIENCE = 6.0
MOST = 5000  # things in one window. Live's main one has some hundreds
TAB, CHOOSER = "ThemeColorsTabButton", "ThemeColors.ThemeChooser"  # what Live calls them, in every language
TICK = "\u2714 "  # in front of the one that Live wears
ASKS = True  # somebody has to let us into its folder of themes first


class Busy(Exception):
    """Not now, but worth another try later."""


class Unable(Exception):
    """This Live doesn't have the controls, or nobody has allowed us to use them. Someone has to pick the theme by hand."""


# ---------- Its themes ----------

def theme_folders() -> List[Path]:
    """Where each installed Live keeps its themes."""
    return sorted(_themes_in(app) for app in _installed(int(time.monotonic() // 30)) if _was_opened(app) and _themes_in(app).is_dir())


@functools.lru_cache(maxsize=1)
def _installed(_half_minute: int) -> List[Path]:
    """Not one that was never opened: a Mac looks through an app the first time, and calls it damaged when there's a file more in it."""
    return [Path(app) for app in mac.installed(LIVE)]


def _was_opened(app: Path) -> bool:
    """Every version makes a folder for its settings then, like "Live 12.4.17", or "Live 12.4" for 12.4.0."""
    number = about_app(str(app))[1].partition(" ")[0]
    for each in {number, re.sub(r"\.0$", "", number)}:
        try:  # Live writes into its Log.txt each time that it's open, so this very copy wrote it when it was there before
            if (LIVES_NOTES / f"Live {each}" / "Log.txt").stat().st_mtime >= (app / "Contents" / "Info.plist").stat().st_ctime:
                return True
        except OSError:
            pass
    return False


def _themes_in(app: Path) -> Path:
    return app / "Contents" / "App-Resources" / "Themes"


def themes_of(program: str) -> Path:
    return _themes_in(Path(program).parents[2])


def name_of(folder: Path) -> str:
    """Whose themes these are: "Live 12 Suite"."""
    return folder.parents[2].stem.replace("Ableton ", "")


def let_in(folder: Path) -> bool:
    """Asks whether we may write into it, and waits for the answer."""
    return mac.pick_folder(str(folder), f"Click Allow, so dawqol can put your themes into {name_of(folder)}.", "Allow")


# ---------- Its controls ----------

def running() -> List[Tuple[int, str]]:
    """Every open Live: its process, and its program file."""
    return mac.open_apps(LIVE)


def _too_old(pid: int) -> bool:
    """Before version 12 Live shows nobody its controls."""
    version = next((recognise(exe)[1] for each, exe in running() if each == pid and recognise(exe)), "")
    return version.isdigit() and int(version) < 12


def busy(pid: int) -> str:
    """Why Live can't change its theme right now, if that's so."""
    if not visible([pid]):
        return "hidden"  # or on another desktop
    if not mac.may_ask(LIVE):
        return "" if _too_old(pid) else "denied"
    try:
        ready = any(mac.ask(window, "AXSubrole") == "AXStandardWindow" for window in _windows(pid)) and not _asks(pid)
    except mac.NoAnswer:
        return "busy"
    return "" if ready else "busy"  # while it starts, or asks something, it only has a dialog


def _windows(pid: int) -> List[mac.Element]:
    return list(mac.ask(mac.program(pid), "AXWindows") or ())


def _inside(element: mac.Element) -> Iterator[mac.Element]:
    """Everything in it, from the top on."""
    waiting = deque([element])
    for _ in range(MOST):
        if not waiting:
            return
        each = waiting.popleft()
        yield each
        waiting.extend(mac.ask(each, "AXChildren") or ())


def _all(role: str, element: mac.Element) -> List[mac.Element]:
    return [each for each in _inside(element) if mac.ask(each, "AXRole") == role]


def _named(name: str, elements: List[mac.Element]) -> Optional[mac.Element]:
    return next((each for each in elements if mac.ask(each, "AXIdentifier") == name), None)


def _settings_entry(pid: int) -> Optional[mac.Element]:
    """The one with Command and a comma, in every language."""
    menus = mac.ask(mac.program(pid), "AXMenuBar")
    return next((each for each in (_inside(menus) if menus is not None else ())
                 if mac.ask(each, "AXMenuItemCmdChar") == "," and mac.ask(each, "AXMenuItemCmdModifiers") == 0), None)


def _asks(pid: int) -> bool:
    """Whether a question is open in Live: its menu is grey then."""
    entry = _settings_entry(pid)
    return entry is not None and not mac.ask(entry, "AXEnabled")


def _wait(check: Callable[[], Any], seconds: float = PATIENCE) -> Any:
    """While Live is too busy to answer, that's only "not yet"."""
    end = time.monotonic() + seconds
    while True:
        try:
            result = check()
        except mac.NoAnswer:
            result = None
        if result or time.monotonic() > end:
            return result
        time.sleep(0.05)


class Chooser:
    """The list of themes in Live's Settings. Use it in a "with" block, which closes them again if they weren't open.

    When something doesn't happen in time, that's a TimeoutError, which is an OSError like NoAnswer.
    """

    def __init__(self, pid: int):
        self._pid = pid
        self._front = mac.front()  # the app that you're in
        self._open = self._leave_open = self._chooser = None
        self._before: List[mac.Element] = []  # windows that were there already
        self._offered: List[str] = []  # what was in the list the last time it was open

    def __enter__(self) -> "Chooser":
        if _too_old(self._pid):
            raise Unable("before version 12 Live shows nobody its controls")
        if not mac.may_ask(LIVE):
            raise Unable("nobody has allowed us to use Live's controls")
        entry = _settings_entry(self._pid)
        if not entry:
            raise Unable("no Settings in the menu")
        if not mac.ask(entry, "AXEnabled"):
            raise Busy  # Live is asking something
        try:
            self._come_forward()
            self._before = _windows(self._pid)
            self._leave_open = self._settings()
            if self._leave_open:  # its list is as old as the window
                self._close(self._leave_open)
            mac.press(entry)
            self._open = _wait(self._settings)
            if not self._open:
                raise TimeoutError("the Settings didn't open")
            self._chooser = self._turn_to_themes()
            if not self._chooser:
                raise Unable("no list of themes in the Settings")
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_error) -> None:
        self._chooser = None
        try:
            if self._open and not self._leave_open:
                self._close(self._open)
        except mac.NoAnswer as error:
            log.info("Live's Settings may still be open (%s)", error)
        finally:
            if self._front not in (0, self._pid):
                mac.come_to_front(self._front)

    def _come_forward(self) -> None:
        if mac.front() != self._pid:
            mac.come_to_front(self._pid)
            if not _wait(lambda: mac.front() == self._pid, 2):
                raise TimeoutError("Live didn't come to the front")
            time.sleep(0.3)  # it's in front a little earlier than it can be used

    def _settings(self) -> Optional[mac.Element]:
        for window in _windows(self._pid):
            title = str(mac.ask(window, "AXTitle") or "").lower()
            if title in SETTINGS or title and "/" not in title and not any(mac.same(window, each) for each in self._before):
                return window
        return None

    def _turn_to_themes(self) -> Optional[mac.Element]:
        pages = _wait(lambda: _all("AXRadioButton", self._open))
        page = _named(TAB, pages) or (pages[1] if len(pages) > 1 else None)  # it's the second one
        if page is None:
            return None
        mac.press(page)
        return _wait(lambda: _named(CHOOSER, _all("AXPopUpButton", self._open)), 2) or next(iter(_all("AXPopUpButton", self._open)), None)

    def _close(self, window: mac.Element) -> None:
        button = _wait(lambda: mac.ask(window, "AXCloseButton"), 2)
        if button is not None:
            mac.press(button)
            _wait(lambda: not any(mac.same(window, each) for each in _windows(self._pid)), 2)

    @property
    def current(self) -> str:
        return str(mac.ask(self._chooser, "AXValue") or "").replace(TICK, "")

    def choose(self, name: str) -> None:
        """Returns once Live has really changed. Closing the Settings before that would undo it."""
        for last in (False, False, True):
            try:
                if self._pick(name):
                    return
            except OSError:
                if last:
                    raise
        raise TimeoutError(f"still {self.current}")

    def _pick(self, name: str) -> bool:
        """Says whether it worked. The list closes by itself when another app comes in front right then."""
        if self.current == name:
            return True
        self._come_forward()
        self._before = _windows(self._pid)
        mac.press(self._chooser)
        entries = _wait(self._entries, 1)
        if not entries:
            return False
        self._offered = [str(mac.ask(each, "AXTitle") or "").replace(TICK, "") for each in entries]
        at = self._where(name)
        if at is None:
            mac.press(self._chooser)  # that closes it
            raise Unable(f"{name} isn't in the list")
        mac.press(entries[at])
        return _wait(lambda: self.current == self._offered[at], 2)  # it's another one when that's Live's default theme, in another language

    def _entries(self) -> List[mac.Element]:
        """Live opens its lists as a window without a name."""
        new = [window for window in _windows(self._pid) if not any(mac.same(window, each) for each in self._before)]
        return [each for place in (*new, self._chooser) for each in _all("AXMenuItem", place)]

    def has(self, name: str) -> bool:
        return self._where(name) is not None

    def _where(self, name: str) -> Optional[int]:
        """The place of a theme in the list. The first one is Live's default theme, whatever it's called in the language
        that Live speaks now. The files come after it, and one of them can have the same name."""
        places = [at for at, each in enumerate(self._offered) if each == name]
        return places[-1] if places else 0 if name in DEFAULT and any(map(LIVES_OWN.fullmatch, self._offered)) else None


def wear(pid: int, name: str, spare: str = "", leave: Container[str] = ()) -> str:
    """Makes Live wear one of the themes in its list, unless it wears one that's to be left alone. Returns the name
    of the one it wore before, or nothing if that isn't in the list any more.

    Live only reads a theme's file when it changes to it. So when it already wears this one, it changes to
    the spare first, a second copy of the same theme.
    """
    with Chooser(pid) as chooser:
        before = chooser.current
        if before in leave:
            return before
        if before == name and spare:
            chooser.choose(spare)
        if chooser.current != name:
            chooser.choose(name)
        return before if before == name or chooser.has(before) else ""
