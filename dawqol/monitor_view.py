"""Audio Monitor's windows: where they are, what's in their pictures, and what the mouse does to them.

Qt paints nothing here. It makes the windows and brings the mouse, and the pictures go to Windows directly. No window ever gets the keyboard, so
that it stays with the DAW, and that's why there are no menus either: what can be set is on dawqol.com.

A Spot is in Qt's pixels. Everything else here is in real ones: `s` of them are one px."""

from __future__ import annotations

import math
from ctypes import wintypes
from dataclasses import dataclass, replace
from time import perf_counter
from typing import List, NamedTuple, Optional, Tuple

from PySide6.QtCore import QEvent, QPoint, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication, QMouseEvent, QPainter, QSurfaceFormat, QWindow

from .backends import monitor_windows as windows
from .backends.monitor_sheet import SharedSheet
from .dqm import Dqm, Numbers
from .meters import value
from .monitor_layout import Grip, Screen, Spot, at_edge, border, cells, grip, screens, shifted, sized
from .monitor_look import Look
from .monitor_paint import LIGHT_WORDS, NO_READOUTS, Cell, Readouts, box_for, cross, cursor, dots, freeze_box, key_words, outline, paint, say_across, say_beside
from .monitor_paint import say_freeze, say_in, say_more, say_rest, veil

Place = Tuple[int, int, int, int]

FADE = .18  # s
FAR = 6  # px that the mouse may move while it only clicks
SOON = 600  # ms until a tip shows
AGAIN = 50  # ms: Explorer says several things at once when bars come and go
SHAPES = {"l": Qt.SizeHorCursor, "r": Qt.SizeHorCursor, "t": Qt.SizeVerCursor, "b": Qt.SizeVerCursor, "lt": Qt.SizeFDiagCursor, "rb": Qt.SizeFDiagCursor,
          "rt": Qt.SizeBDiagCursor, "lb": Qt.SizeBDiagCursor}


class Pane(QWindow):
    """A window that's nothing but a picture of ours."""

    def __init__(self) -> None:
        super().__init__()
        form = QSurfaceFormat()
        form.setAlphaBufferSize(8)
        self.setFormat(form)
        self.setFlags(Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.WindowDoesNotAcceptFocus)
        self.setProperty("_q_showWithoutActivating", True)
        self.create()
        self.number = int(self.winId())
        windows.harden(self.number)
        self.place: Place = (0, 0, 0, 0)
        self.sheet: Optional[SharedSheet] = None

    def go(self, place: Place) -> bool:
        """Where its next picture shows. True: that one has another size, and begins empty."""
        self.place = place
        width, height = place[2] - place[0], place[3] - place[1]
        if self.sheet and (self.sheet.width, self.sheet.height) == (width, height):
            return False
        if self.sheet:
            self.sheet.drop()
        self.sheet = SharedSheet(width, height)
        return True

    def leave(self) -> None:
        """For good."""
        if self.number:
            self.number = 0
            self.hide()
            self.destroy()
            if self.sheet:
                self.sheet.drop()
                self.sheet = None


class Hint(Pane):
    """A picture that's painted once and that clicks fall through: a tip, or the frame that shows where a bar would dock."""

    text = ""

    def __init__(self) -> None:
        super().__init__()
        windows.let_through(self.number, True)

    def tell(self, text: str, x: int, y: int, its: Look, s: float) -> None:
        """A few words below the pointer."""
        size, (left, _, right, bottom) = box_for(text, s), windows.whole(x, y)
        wide, high = size.width(), size.height()
        x, down = max(min(x - wide // 2, right - wide), left), y + round(24 * s)
        if down + high > bottom:
            down = y - round(10 * s) - high
        self.text = text
        self._paint((x, down, x + wide, down + high), lambda p, whole: say_in(p, whole, text, its, s))

    def frame(self, place: Place, its: Look, s: float) -> None:
        if place != self.place or not self.isVisible():
            self._paint(place, lambda p, whole: outline(p, whole, its, s, True))

    def _paint(self, place: Place, painted) -> None:
        self.go(place)
        self.sheet.image.fill(0)
        p = QPainter(self.sheet.image)
        p.setRenderHint(QPainter.Antialiasing)
        painted(p, QRect(0, 0, self.sheet.width, self.sheet.height))
        p.end()
        self.sheet.show(self.number, 255, place[:2])
        self.show()
        windows.lift(self.number)


class _Thing(NamedTuple):
    """What the pointer is on: "more", "hearing", "integrated", a "border", an edge to "size" the window with, a mix light ("light-clipping"),
    "streaming", "key", "freeze", "snooze", or nothing special."""

    what: str = ""
    meter: str = ""
    grip: Grip = Grip()


@dataclass
class _Pull:
    """What somebody does with the mouse button down."""

    on: _Thing
    start: Tuple[int, int]  # where the pointer was on the desktop
    inside: Tuple[float, float]  # and in the window, in px
    before: Spot
    border: int = 0  # where the border was
    going: bool = False  # it isn't a click any more
    to: Optional[Spot] = None


def _down(event: QMouseEvent) -> bool:
    return bool(event.buttons() & Qt.LeftButton)


class MonitorWindow(Pane):
    moved = Signal(object)  # the Spot as it is now, once, when somebody lets go of it
    wants = Signal(str)  # the page: a meter's key, "hearing", a mix light's "light-clipping" and so on, or "streaming"
    snoozed = Signal()  # the ear-rest note's Snooze
    clicked = Signal(str)  # "integrated"
    strip = Signal(int)  # its number when it takes a strip of the screen for itself, and 0 when it gives it back
    woke = Signal()  # the pointer came in: the next picture can't wait

    _dock = None  # Windows talks to a window before it's finished

    def __init__(self, meters: Dqm, spot: Spot, settings: dict, look: Look) -> None:
        super().__init__()
        self.spot, self.settings, self.look = spot, dict(settings), look
        self.cells: List[Cell] = []
        self.held = False  # a ghost that's held with the keys
        self.tip: Optional[Hint] = None
        self.frame: Optional[Hint] = None
        self._meters, self._line = meters, ""
        self.readouts = NO_READOUTS  # the last that came
        self.note, self.snooze = "", QRect()  # the ear-rest note, and where its Snooze was in the last picture
        self._numbers: Optional[Numbers] = None
        self._key: Optional[Tuple[int, float, float]] = None  # a key that a click holds here: key, how sure, the note in Hz
        self._visible, self._much, self._at = False, 0.0, 0.0  # whether it's to be seen, how much of it is, and when that was
        self._docks, self._stale = False, True
        self._here: Optional[QPoint] = None
        self._on, self._pull = _Thing(), None
        self._soon = QTimer(self, singleShot=True)
        self._soon.timeout.connect(self._tell)
        self._again = QTimer(self, singleShot=True, interval=AGAIN)
        self._again.timeout.connect(self.settle)
        self._dock = windows.Dock(self.number)
        windows.let_through(self.number, spot.ghost)
        self.settle()

    # Where it is and what it shows

    @property
    def s(self) -> float:
        return self.spot.screen.scale

    @property
    def pulled(self) -> bool:
        return bool(self._pull and self._pull.going)

    @property
    def busy(self) -> bool:
        """Somebody points at it, or it's just coming or going: its next picture must not take long."""
        return self._here is not None or self._pull is not None or self.isVisible() and self._much != self._visible

    def become(self, spot: Spot, settings: dict, look: Look) -> None:
        """The same window with something else in it, or elsewhere. The library must know the settings already."""
        if (spot, settings, look) == (self.spot, self.settings, self.look):
            return
        self._cancel()
        if spot.ghost != self.spot.ghost:
            self.held = False
            windows.let_through(self.number, spot.ghost)
        self.spot, self.settings, self.look, self._stale = spot, dict(settings), look, True
        self.settle()

    def appear(self, visible: bool, dock: bool) -> None:
        """Whether it's to be seen, and whether a bar has its strip of the screen to itself."""
        if dock != self._docks:
            self._docks = dock
            self.settle()
        if visible == self._visible:
            return
        self._visible, self._at = visible, perf_counter()
        if visible and not self.isVisible():
            self.show()
            windows.lift(self.number)
        elif not visible:
            self._cancel()
            self._look(None)

    def settle(self) -> None:
        """Goes where it belongs. Also for whenever something moved on the desktop."""
        spot, had = self.spot, self._dock.taken
        if spot.kind == "docked" and self._docks:
            place = self._dock.take(windows.whole(spot.screen.x, spot.screen.y), spot.edge, round(spot.h * self.s))
        else:
            self._dock.give_back()
            place = self._free_place(spot)
        if self._dock.taken != had:
            self.strip.emit(self.number if self._dock.taken else 0)
        if self.go(place):
            self._stale = True

    def _free_place(self, spot: Spot) -> Place:
        """Where it goes when it takes no space from anybody. A bar stays beside the taskbar."""
        s = spot.screen.scale
        if spot.kind == "docked":
            left, top, right, bottom = windows.free(spot.screen.x, spot.screen.y)
            high = round(spot.h * s)
            return (left, top, right, top + high) if spot.edge == "top" else (left, bottom - high, right, bottom)
        left, top, _, _ = windows.whole(spot.screen.x, spot.screen.y)
        x, y = left + round(spot.x * s), top + round(spot.y * s)
        return x, y, x + round(spot.w * s), y + round(spot.h * s)

    def rest(self, words: str) -> None:
        """The ear-rest note, which it shows until Snooze, or until "" comes."""
        self.note = words
        if not words:
            self.snooze = QRect()

    def draw(self, numbers: Numbers, line: str, readouts: Readouts = NO_READOUTS) -> None:
        """The next picture. `line` says that it can't hear, or nothing."""
        self._numbers, self.readouts = numbers, readouts
        if not self.isVisible():
            return
        if self._stale:
            self._arrange()
        if self._line != line:
            self._line = line
            self._look(self._here)
        paint(self.sheet, self.cells, numbers, self._meters, self._on_top, replace(readouts, held=self._key) if self._key else readouts)
        if self.held:
            veil(self.sheet, self.look)
        now = perf_counter()
        step, self._at = (now - self._at) / FADE, now
        self._much = min(self._much + step, 1.0) if self._visible else max(self._much - step, 0.0)
        self.sheet.show(self.number, round(255 * self._much), self.place[:2])
        if not self._visible and self._much < .001:
            self._much = 0.0
            self.hide()

    def _arrange(self) -> None:
        self._stale = False
        before = {cell.meter: cell for cell in self.cells}
        self.cells = [Cell(self._meters, meter, QRect(x, y, w, h), self.settings, self.look, self.spot.ghost, self.s, before.pop(meter, None))
                      for meter, x, y, w, h in cells(self.spot, self.sheet.width, self.sheet.height, self.s)]
        for cell in before.values():
            cell.drop()

    def _on_top(self, p: QPainter) -> None:
        whole, its, s, here = QRect(0, 0, self.sheet.width, self.sheet.height), self.look, self.s, self._here
        if self._line:
            say_across(p, whole, self._line, its, s, self.spot.ghost)
        if self.held:
            outline(p, whole, its, s)
        cell = self._cell(here)
        pointed = cell if cell and not self.pulled else None
        for each in self.cells:
            if each.meter == "spectrum" and each.view:
                frozen = each.view.frozen
                if frozen or each is pointed and not self._line:
                    say_freeze(p, each, each is pointed and self._on.what == "freeze", frozen)
        if pointed:
            said = "" if self._on.what else cursor(pointed, here)
            if said:
                cross(p, pointed, here)
                say_beside(p, whole, here, said, its, s)
            say_more(p, pointed, self._on.what == "more")
        self.snooze = say_rest(p, whole, self.note, its, s) if self.note else QRect()

    def leave(self) -> None:
        if not self.number:
            return
        self._cancel()
        self._look(None)
        self._again.stop()
        self._docks = False
        if self._dock.taken:
            self._dock.give_back()
            self.strip.emit(0)
        for cell in self.cells:
            cell.drop()
        self.cells = []
        for hint in (self.tip, self.frame):
            if hint:
                hint.leave()
        super().leave()

    def nativeEvent(self, kind, message):
        if self._dock:
            said = wintypes.MSG.from_address(int(message))
            if self._dock.heard(said.message, said.wParam, said.lParam) == "again" and not self._again.isActive():
                self._again.start()
        return False, 0

    # The keys that hold a ghost

    def watch_keys(self) -> None:
        """Clicks fall through a ghost, so nobody tells it about the mouse. It has to look for itself, thirty times a second."""
        if not self.spot.ghost or self._pull:
            return
        x, y = windows.pointer()
        left, top, right, bottom = self.place
        held = self.isVisible() and left <= x < right and top <= y < bottom and windows.held(int(value(self.settings, "open.hold_keys")))
        if held != self.held:
            self.held = held
            windows.let_through(self.number, not held)
        self._look(self._pointer() if held else None)

    # The mouse. Where it is, only Windows knows for sure: a window that's being moved gets old news

    def _pointer(self) -> QPoint:
        x, y = windows.pointer()
        return QPoint(x - self.place[0], y - self.place[1])

    def _cell(self, at: Optional[QPoint]) -> Optional[Cell]:
        return next((cell for cell in self.cells if at is not None and cell.rect.contains(at)), None)

    def _what(self, at: QPoint) -> _Thing:
        cell, s = self._cell(at), self.s
        meter = cell.meter if cell else ""
        if cell and dots(cell).adjusted(round(-4 * s), round(-5 * s) if self.spot.edge == "top" else 0, 0, round(4 * s)).contains(at):  # up to the screen's edge
            return _Thing("more", meter)
        if self.note and self.snooze.contains(at):
            return _Thing("snooze")
        found = grip(self.spot, self.sheet.width, self.sheet.height, at.x(), at.y(), s)
        if found.what:
            return _Thing(found.what, meter, found)
        if self._line:
            return _Thing("hearing")
        if not cell:
            return _Thing()
        if cell.meter == "spectrum" and cell.view and freeze_box(cell).contains(at):
            return _Thing("freeze", meter)
        sign = next((name for name, box, _ in cell.face.signs if box.contains(at)), "")
        if sign:
            return _Thing(sign, meter)
        for what in ("key", "integrated"):
            if cell.face.where(what).contains(at):
                return _Thing(what, meter)
        return _Thing()

    def _look(self, at: Optional[QPoint]) -> None:
        """The pointer is there now, or no longer in here."""
        if at is not None and not QRect(0, 0, self.sheet.width, self.sheet.height).contains(at):
            at = None
        came, self._here = self._here is None and at is not None, at
        on = self._what(at) if at is not None else _Thing()
        if on != self._on:
            self._change(on)
        if came:
            self.woke.emit()

    def _change(self, on: _Thing) -> None:
        self._on = on
        self._hush()
        if on.what == "size":
            shape = SHAPES[on.grip.sides]
        elif on.what == "border":
            shape = Qt.SizeVerCursor if self.spot.kind == "grid" and on.grip.border else Qt.SizeHorCursor
        else:
            shape = Qt.PointingHandCursor if on.what else Qt.ArrowCursor
        self.setCursor(shape)
        if self._tip():
            self._soon.start(SOON)

    def _tip(self) -> str:
        what = self._on.what
        if what == "integrated":
            return "It's kept. Click to change that" if value(self.settings, "loudness.keep") else "Click to start over"
        if what == "light-clipping":
            clips = int(self._numbers.clips) if self._numbers and math.isfinite(self._numbers.clips) else 0
            return f"Clipping: {({1: 'once', 2: 'twice'}).get(clips, f'{clips} times')}. Click for what helps"
        if what.startswith("light-"):
            return f"{LIGHT_WORDS.get(what[6:], what[6:])}. Click for what helps"
        if what == "streaming":
            return f"{self.readouts.streaming[1]}. Click for the whole table" if self.readouts.streaming[1] else ""
        if what == "key":
            key, sure, _ = self._shown_key()
            words = key_words(key, sure)
            return f"{words}. Held: click to let go" if self._key else f"{words}. Click to hold it" if 0 <= key < 24 else words
        if what == "freeze":
            return "Frozen. Click to let go" if self._frozen(self._on.meter) else "Hold the last 3 s, to compare. Click again to let go"
        return {"more": "Settings on dawqol.com", "hearing": "See what helps, on dawqol.com", "snooze": "Again after 15 minutes of sound"}.get(what, "")

    def _shown_key(self) -> Tuple[float, float, float]:
        numbers = self._numbers
        return self._key or ((numbers.key, numbers.key_sure, numbers.note_hz) if numbers else (-1.0, 0.0, 0.0))

    def holds(self) -> bool:
        """Whether its Spectrum holds a frozen line."""
        return self._frozen("spectrum")

    def _frozen(self, meter: str) -> bool:
        cell = next((cell for cell in self.cells if cell.meter == meter), None)
        return bool(cell and cell.view and cell.view.frozen)

    def _tell(self) -> None:
        if self._tip():
            self.tip = self.tip or Hint()
            self.tip.tell(self._tip(), *windows.pointer(), self.look, self.s)

    def _hush(self) -> None:
        self._soon.stop()
        if self.tip:
            self.tip.hide()

    def event(self, event: QEvent) -> bool:
        if event.type() in (QEvent.Enter, QEvent.Leave) and self._dock and not self._pull:
            self._look(self._pointer() if event.type() == QEvent.Enter else None)
        return super().event(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.LeftButton or self._pull:
            return
        at = self._pointer()
        self._look(at)
        self._hush()
        self._pull = _Pull(self._on, windows.pointer(), (at.x() / self.s, at.y() / self.s), self.spot)
        if self._on.what == "border":
            each = cells(self.spot, self.sheet.width, self.sheet.height, self.s)
            index = self._on.grip.border
            self._pull.border = each[index + 1][1] if self.spot.kind != "grid" else each[0][3 + index]

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if not self._pull:
            self._look(self._pointer())
        elif _down(event):
            self._follow()
        else:  # it was let go where nobody could tell
            self._let_go()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.LeftButton and self._pull:
            pull = self._pull
            self._let_go()
            if not pull.going and self._on == pull.on:
                self._click(pull.on)

    def _click(self, on: _Thing) -> None:
        if on.what == "more":
            self.wants.emit(on.meter)
        elif on.what == "hearing":
            self.wants.emit("hearing")
        elif on.what == "integrated" and value(self.settings, "loudness.keep"):
            self.wants.emit(on.meter)
        elif on.what == "integrated":
            self.clicked.emit("integrated")
        elif on.what.startswith("light-") or on.what == "streaming":
            self.wants.emit(on.what)
        elif on.what == "key":
            key, sure, hz = self._shown_key()
            self._key = None if self._key else (int(key), float(sure), float(hz)) if 0 <= key < 24 else None
        elif on.what == "freeze":
            self._meters.freeze(not self._frozen(on.meter))
        elif on.what == "snooze":
            self.rest("")
            self.snoozed.emit()

    def _follow(self) -> None:
        """The mouse moved with the button down."""
        pull, before, (x, y) = self._pull, self._pull.before, windows.pointer()
        what, s = pull.on.what, before.screen.scale
        right, down = x - pull.start[0], y - pull.start[1]
        if not pull.going:
            if what not in ("border", "size") and max(abs(right), abs(down)) < FAR * s:
                return
            pull.going = True
        if what == "border":
            index = pull.on.grip.border
            upright = before.kind == "grid" and index == 1
            to = pull.border + (down if upright else right)
            pull.to = replace(before, shares=border(before, self.sheet.height if upright else self.sheet.width, index, to, s))
        elif what == "size":
            pull.to = sized(before, pull.on.grip.sides, round(right / s), round(down / s))
        else:
            left, top, _, bottom = windows.whole(x, y)
            screen = next((each for each in screens(QGuiApplication.instance()) if (each.x, each.y) == (left, top)), before.screen)
            if before.kind == "docked":
                pull.to = at_edge(before, screen, "bottom" if 2 * y >= top + bottom else "top")
            else:
                pull.to = shifted(before, screen, *(round(way / screen.scale - inside) for way, inside in zip((x - left, y - top), pull.inside)))
        if before.kind == "docked" and what != "border":  # the bar stays until it's let go, because every window on the screen moves with it
            self.frame = self.frame or Hint()
            self.frame.frame(self._would_go(pull.to), self.look, pull.to.screen.scale)
        elif pull.to != self.spot:
            self.spot, self._stale = pull.to, True
            self.settle()

    def _would_go(self, to: Spot) -> Place:
        """Where the bar would be. Its own strip counts as taken as long as it's there."""
        if (to.screen, to.edge) != (self.spot.screen, self.spot.edge):
            return self._free_place(to)
        left, top, right, bottom = self.place
        high = round(to.h * self.s)
        return (left, top, right, top + high) if to.edge == "top" else (left, bottom - high, right, bottom)

    def _let_go(self) -> None:
        pull, self._pull = self._pull, None
        if self.frame:
            self.frame.hide()
        if pull.going and pull.to != pull.before:
            if self.spot != pull.to:
                self.spot, self._stale = pull.to, True
                self.settle()
            self.moved.emit(self.spot)
        self._look(self._pointer())

    def _cancel(self) -> None:
        """Whatever somebody is pulling at goes back."""
        pull, self._pull = self._pull, None
        if self.frame:
            self.frame.hide()
        if pull and self.spot != pull.before:
            self.spot, self._stale = pull.before, True
            self.settle()
