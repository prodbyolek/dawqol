"""Paints Audio Monitor's meters into a window's picture.

The library draws whatever has many points: the pictures, the curves with what's below them, and a ghost's shadow. Qt draws the rest. What
never moves in a cell is painted once, into one picture for below everything else and one for above it.

All of it is in the window's real pixels. `s` is how many of them one px has: 1.5 on a screen at 150 %."""

from __future__ import annotations

import math
from dataclasses import dataclass
from functools import lru_cache
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFontMetricsF, QImage, QPainter, QPainterPath, QPen, QPolygonF, QTransform

from .dqm import Dqm, Numbers, Sheet, View
from .meters import value
from .monitor_look import GREY, Look, colour_of, gradient, label, look, ramp, reading
from .monitor_readouts import SIGNS as MIX_LIGHTS
from .monitor_readouts import _tenths
from .monitor_song import Song, bars

LIGHTS = {False: (QColor("#ffcd7d"), QColor("#ff8fa0")), True: (QColor("#a86200"), QColor("#c4314b"))}  # careful, and too much: on dark, and on light
NAME, SMALL = 11, 10  # px, of the label font
CRISP = 10  # the number font's dots are a tenth of its size apart, so they're only sharp in these steps
BRIGHT = 1.2  # of the window's pixels: how much is added around the dots, which are so small that they'd look grey
PIXELS = {"0": (0x0E, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E), "1": (0x04, 0x0C, 0x04, 0x04, 0x04, 0x04, 0x0E), "2": (0x0E, 0x11, 0x01, 0x02, 0x04, 0x08, 0x1F),
          "3": (0x1F, 0x02, 0x04, 0x02, 0x01, 0x11, 0x0E), "4": (0x02, 0x06, 0x0A, 0x12, 0x1F, 0x02, 0x02), "5": (0x1F, 0x10, 0x1E, 0x01, 0x01, 0x11, 0x0E),
          "6": (0x06, 0x08, 0x10, 0x1E, 0x11, 0x11, 0x0E), "7": (0x1F, 0x01, 0x02, 0x04, 0x08, 0x08, 0x08), "8": (0x0E, 0x11, 0x11, 0x0E, 0x11, 0x11, 0x0E),
          "9": (0x0E, 0x11, 0x11, 0x0F, 0x01, 0x02, 0x0C), "−": (0, 0, 0, 0x1F, 0, 0, 0), "–": (0, 0, 0, 0x1F, 0, 0, 0), "+": (0, 0x04, 0x04, 0x1F, 0x04, 0x04, 0),
          ".": (0, 0, 0, 0, 0, 0x0C, 0x0C)}  # the Pixel style: 7 rows of 5 dots, 0x10 the left one
SEGMENTS = {"0": "abcdef", "1": "bc", "2": "abged", "3": "abgcd", "4": "fgbc", "5": "afgcd", "6": "afgedc", "7": "abc", "8": "abcdefg", "9": "abcdfg",
            "−": "g", "–": "g", "+": "gp", ".": "h"}  # the Segments style: a top, b c right, d bottom, e f left, g middle, p the plus's upright, h the point
NUMBER, BIGGEST = 16, 42  # px
TEXTS = 8  # times a second that numbers change: nobody reads faster
QUIET = -60  # dB: where the peak bars begin
READINGS = (("momentary", "Momentary", "M"), ("shortterm", "Short-term", "S"), ("integrated", "Integrated", "I"), ("max_true_peak", "True peak", "TP"),
            ("lra", "LRA", "LRA"), ("plr", "PLR", "PLR"), ("psr", "PSR", "PSR"), ("max_momentary", "Loudest moment", "M max"), ("max_shortterm", "Loudest 3 s", "S max"))
LINE = (13, 12, 11, 10)  # px: the line about hearing is as big as it can be
DIMMED = .4  # what's left of the meters below it
SIGNS = 5  # that many of a number have room
LEVELS = ("momentary", "shortterm", "integrated", "max_momentary", "max_shortterm")  # those that count from the target in LU
BANDS = ("low", "mid", "high")
NOTES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
MAJOR = ("C", "Db", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B")  # keys as they're usually spelled
MINOR = ("C", "C#", "D", "Eb", "E", "F", "F#", "G", "G#", "A", "Bb", "B")
SURE = ((.2, "Sure"), (.06, "Fairly sure"), (-math.inf, "Not quite sure"))  # of dqm's key_sure
ROW = 12  # px: the signs at the bottom of the Loudness meter
FEWEST = 40  # px that its numbers keep above them, or there are none
MOST_BARS = 48  # bars of lines in the Waveform at most
REST = 40  # px between the ear-rest note and the bar's right end, where the "⋯" is
LIGHT_WORDS = {"peak": "Peak: the true peak went over \u22121 dB", "phase": "Phase: left and right cancel out", "bass": "Bass: the lows are wide"}
SOLID_GLOW = True  # whether windows with a background glow too: work-in-progress/monitor/try/speed.py at 150 % stays within 8 ms, the gate there


@dataclass(frozen=True)
class Readouts:
    """What the bar shows besides one frame's numbers: the streaming line (short, long), the DAW's song while the plugin says it, dqm's clock at
    the Waveform's newest column, and a key that's held there: (key, sure, note in Hz)."""

    streaming: Tuple[str, str] = ("", "")
    song: Optional[Song] = None
    edge: int = 0
    held: Optional[Tuple[int, float, float]] = None
    start: int = 0  # where the song's stretch of play began, on dqm's clock: no bar line before it
    service: str = ""  # the streaming line's service, the page's row id: Spotify and YouTube get a mark


NO_READOUTS = Readouts()


# What the numbers say

def _signed(level: float, plus: bool) -> str:
    if not math.isfinite(level):
        return "–"
    text = _tenths(level)  # a half goes up, as on the page (site/monitor/readouts.js)
    return text if text == "0.0" else ("−" if level < 0 else "+" if plus else "") + text


def readings(numbers: Numbers, settings: dict) -> List[Tuple[str, str]]:
    """The loudness meter's numbers that are switched on, with their names."""
    from_target, found = value(settings, "loudness.unit") == 1, []
    for key, name, _ in READINGS:
        if value(settings, "loudness." + key):
            level = getattr(numbers, key)
            if key == "lra" and not numbers.lra_ready:
                level = -math.inf
            relative = from_target and key in LEVELS
            said = _signed(level - value(settings, "loudness.target") if relative else level, relative or key == "max_true_peak")
            found.append((name, said if len(said) <= SIGNS else "–"))  # below -99.9 there's nothing to hear any more
    return found


def needle(vu: float) -> float:
    """Where the VU's needle points, in degrees from the middle. Its way is even in voltage, as in the real ones."""
    return min(-45 + 90 * 10 ** ((vu - 3) / 20), 47)


def note(hz: float, short: bool = False) -> str:
    """"A4 +39 ct", or "A4 +39¢" where there's little room."""
    key = 69 + 12 * math.log2(hz / 440)
    near = math.floor(key + .5)
    cents = round(100 * (key - near))
    off = f"{'+' if cents > 0 else '−'}{abs(cents)}" + ("\u00a2" if short else " ct")
    return f"{NOTES[near % 12]}{near // 12 - 1}" + (f" {off}" if cents else "")


def key_name(key: float) -> str:
    """"A minor" for dqm's 21: 0 to 11 are major, 12 to 23 minor. "" for what's no key, as -1 while it listens."""
    if not isinstance(key, (int, float)) or not math.isfinite(key) or not 0 <= key < 24:
        return ""
    whole = int(key)
    return f"{MAJOR[whole]} major" if whole < 12 else f"{MINOR[whole - 12]} minor"


def key_words(key: float, sure: float) -> str:
    """"A minor, or its relative C major. Fairly sure": a key and its relative have the same notes, and only the music tells them apart."""
    name = key_name(key)
    if not name:
        return "Listening for the key"
    whole = int(key)
    relative = (whole + 9) % 12 + 12 if whole < 12 else (whole + 3) % 12
    known = isinstance(sure, (int, float)) and not math.isnan(sure)
    how = next(words for least, words in SURE if sure >= least) if known else SURE[-1][1]
    return f"{name}, or its relative {key_name(relative)}. {how}"


def _per_px(rate: float, speed: int) -> float:
    """ns of sound in one column of the Waveform: dqm's hop at that speed (native/dqm/spectrogram.c)."""
    return 1e9 * math.floor(rate / 187.5 + .5) * (4 >> min(max(int(speed), 0), 2)) / rate


def bar_lines(song: Optional[Song], edge: int, width: int, rate: float, speed: int, start: int = 0) -> List[Tuple[float, int]]:
    """Where bars begin in a Waveform that's `width` px wide, in px from its left, with each one's number. Its newest column ends at the
    right, which is `edge` on dqm's clock. None while the song doesn't play, none from before `start`, where its stretch of play began
    (monitor_song.stretch), none for a bar before the first, and MOST_BARS at most."""
    if not song or not song.playing or width <= 0 or not (isinstance(rate, (int, float)) and math.isfinite(rate) and rate > 0):
        return []
    per, bar = _per_px(rate, speed), song.beats * 4 / song.unit * 60e9 / song.tempo
    since = int(max(edge - width * per, edge - MOST_BARS * bar, start - 1_000_000))  # 1 ms early: a bar that begins with it counts
    return [(width - (edge - at) / per, number) for at, number in bars(song, since, edge) if at < edge and number >= 1]


def cursor(cell: "Cell", at: QPoint) -> str:
    """What lies under the pointer in a spectrum or a spectrogram. Nothing elsewhere."""
    if not cell.room.contains(at) or cell.meter not in ("spectrum", "spectrogram"):
        return ""
    x, y = at.x() - cell.room.x() + .5, at.y() - cell.room.y() + .5
    down = cell.meter == "spectrum" or value(cell.settings, "spectrogram.direction") == 1
    hz = cell.view.hz(x if down else y)
    said = [f"{hz / 1000:.{1 if hz >= 10000 else 2}f} kHz" if hz >= 1000 else f"{hz:.{0 if hz >= 100 else 1}f} Hz"]
    if cell.meter == "spectrum":
        height = next((point[1] for point in cell.view.points(0) if point[0] >= x), math.inf) / cell.room.height()
        top, bottom = value(cell.settings, "spectrum.ceiling"), value(cell.settings, "spectrum.floor")
        if height < 1:
            said.append(f"{_signed(top - height * max(top - bottom, 10), False)} dB")
    return " · ".join([*said, note(hz)])


# Text

def _words(p: QPainter, x: float, y: float, text: str, px: float, colour: QColor, halo: Optional[QColor] = None, thick: float = 0, font=label) -> None:
    """Text whose baseline begins at x, y, with something around it that keeps it readable over a picture."""
    path = QPainterPath()
    path.addText(QPointF(x, y), font(px), text)
    if halo:
        p.strokePath(path, QPen(halo, thick, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    p.fillPath(path, colour)


def _wide(text: str, px: float) -> float:
    return QFontMetricsF(label(px)).horizontalAdvance(text)


def _pixels(sign: str, px: int, left: int, wide: int, base: int) -> Tuple[List[QPainterPath], List[QPainterPath]]:
    """A sign of the Pixel style in the cell that begins at `left`, on the baseline `base`: a square a tenth of the size for each dot in
    PIXELS. Nothing is unlit."""
    pitch = max(1, round(px / 10))
    x, y = left + (wide - 5 * pitch) // 2, base - 7 * pitch
    dots = QPainterPath()
    for row, bits in enumerate(PIXELS[sign]):
        for column in range(5):
            if bits & (0x10 >> column):
                dots.addRect(x + column * pitch, y + row * pitch, pitch, pitch)
    return [dots], []


def _bar(t: float, at: float, start: float, end: float, upright: bool = False) -> QPainterPath:
    """A bar of the Segments style, t thick and pointed at both ends: across at the height `at` from x `start` to `end`, or upright at x `at`
    from y `start` to `end`."""
    half = t / 2
    points = ((start, at), (start + half, at - half), (end - half, at - half), (end, at), (end - half, at + half), (start + half, at + half))
    path = QPainterPath()
    path.addPolygon(QPolygonF([QPointF(y, x) if upright else QPointF(x, y) for x, y in points]))
    path.closeSubpath()
    return path


def _segments(sign: str, px: int, left: int, wide: int, base: int) -> Tuple[List[QPainterPath], List[QPainterPath]]:
    """A sign of the Segments style in the cell that begins at `left`, on the baseline `base`: the bars that SEGMENTS lights, and the unlit
    ones among a-g. The point has none, and "+" is a cross of its own: as wide as the sign, and as tall."""
    tall = round(.7 * px)
    broad = min(wide - max(1, round(px / 10)), round(.55 * tall))
    t = max(1.0, tall / 7)
    gap = t / 4
    x, y = left + (wide - broad) / 2, base - tall  # the sign's top left corner
    middle, ends = y + tall / 2, (x + t / 2 + gap, x + broad - t / 2 - gap)
    upper, lower = (y + t / 2 + gap, middle - gap), (middle + gap, y + tall - t / 2 - gap)
    across = (x, x + broad) if sign == "+" else ends  # with the digits' g and a shorter p, "+" was a diamond on "−"
    bars = {"a": _bar(t, y + t / 2, *ends), "g": _bar(t, middle, *across), "d": _bar(t, y + tall - t / 2, *ends),
            "f": _bar(t, x + t / 2, *upper, True), "b": _bar(t, x + broad - t / 2, *upper, True),
            "e": _bar(t, x + t / 2, *lower, True), "c": _bar(t, x + broad - t / 2, *lower, True),
            "p": _bar(t, x + broad / 2, middle - broad / 2, middle + broad / 2, True), "h": QPainterPath()}
    bars["h"].addRect(QRectF(x + broad / 2 - t / 2, y + tall - t, t, t))
    lit = SEGMENTS[sign]
    return [bars[bar] for bar in lit], [] if sign == "." else [bars[bar] for bar in "abcdefg" if bar not in lit]


@lru_cache(maxsize=64)
def _signs(px: int, colour: int, halo: int, thick: float, style: int = 0) -> Tuple[int, int, int, Dict[str, Tuple[Optional[QImage], QImage]]]:
    """Every sign of a number as a small picture, and one of what's around it: how wide each is, how high above its baseline it begins, how
    much there is around it. Text would cost ten times as much. Each style of look.numbers keeps the number font's cells: Dots is that font,
    Smooth the label font, and Pixel and Segments are drawn from PIXELS and SEGMENTS."""
    metrics = QFontMetricsF(reading(px))
    wide, up, around = round(metrics.horizontalAdvance("0")), math.ceil(metrics.ascent()), math.ceil((thick + BRIGHT) / 2) + 1

    def picture(sign: str, whole: bool) -> QImage:
        image = QImage(wide + 2 * around, up + math.ceil(metrics.descent()) + 2 * around, QImage.Format_ARGB32_Premultiplied)
        image.fill(0)
        p = QPainter(image)
        p.setRenderHint(QPainter.Antialiasing)
        ink = QColor.fromRgba(colour)
        if style == 1:  # Smooth, in the middle of its cell, without what makes the dots bright
            x = around + (wide - QFontMetricsF(label(px)).horizontalAdvance(sign)) / 2
            _words(p, x, around + up, sign, px, ink if whole else QColor(0, 0, 0, 0), None if whole else QColor.fromRgba(halo), thick + BRIGHT, label)
        elif style in (2, 3):  # Pixel and Segments
            lit, unlit = (_pixels if style == 2 else _segments)(sign, px, around, wide, around + up)
            if whole:
                if style == 2:
                    p.setRenderHint(QPainter.Antialiasing, False)  # square and sharp
                faint = _faded(ink, .12)
                for shape in () if halo else unlit:  # faintly, and only without a halo: in a window with a background
                    p.fillPath(shape, faint)
                for shape in lit:  # one at a time: in one path, where two cross would be left empty
                    p.fillPath(shape, ink)
            else:
                outline = QPainterPath()
                for shape in lit:
                    outline.addPath(shape)
                p.strokePath(outline, QPen(QColor.fromRgba(halo), thick + BRIGHT, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        else:  # Dots
            _words(p, around, around + up, sign, px, ink if whole else QColor(0, 0, 0, 0), ink if whole else QColor.fromRgba(halo), BRIGHT if whole else thick + BRIGHT, reading)
        p.end()
        return image

    return wide, up, around, {sign: (picture(sign, False) if halo else None, picture(sign, True)) for sign in "0123456789−+.–"}


def _number(p: QPainter, right: int, y: int, text: str, px: int, colour: QColor, halo: Optional[QColor], thick: float, style: int = 0) -> None:
    """A number that ends at `right`, with its baseline at y, in a style of look.numbers."""
    wide, up, around, signs = _signs(px, colour.rgba(), halo.rgba() if halo else 0, thick, style)
    left = right - wide * len(text)
    for layer in (0, 1) if halo else (1,):  # first what's around all of them, or it would lie on the sign before
        for at, sign in enumerate(text):
            p.drawImage(QPoint(left + at * wide - around, y - up - around), signs[sign][layer])


# The meters

def _faded(colour: QColor, much: float) -> QColor:
    colour = QColor(colour)
    colour.setAlphaF(much)
    return colour


class Face:
    """What one meter looks like: where everything is in its cell, what's below and above, and what moves."""

    name = ""
    full = False  # its picture fills the whole panel
    behind = False  # something can get behind its name

    def __init__(self, rect: QRect, settings: dict, its: Look, ghost: bool, s: float) -> None:
        gap = max(1, round(s))
        self.rect, self.settings, self.look, self.ghost, self.s = rect, settings, its, ghost, s
        self.panel = rect.adjusted(gap, gap, -gap, -gap)
        self.lines = not ghost or value(settings, "look.ghost_grid") == 1
        labels = value(settings, "look.labels") == 1
        self.names = self.lines and labels
        self.hair = _faded(its.soft, .3) if ghost else its.line
        self.halo = None if not ghost and not self.behind else _faded(its.panel, .7) if not ghost else _halo(its, colour_of(settings, "look.shadow_colour"))
        self.thick = 3 * s
        self.titled = labels and self.panel.height() >= 86 * s and self._fits(self.name)  # its name gets a line, also in a ghost that doesn't show it
        self.room = QRect()  # where the view goes, if there is one
        self.row = QRect()  # where the signs go in a Loudness meter
        self.signs: List[Tuple[str, QRect, str]] = []  # those of the last picture: what a click on one opens, where it is, its words
        self.key_box = QRect()  # where the last picture said the key
        self.glowing = value(settings, "look.glow") / 100 if ghost or SOLID_GLOW else 0.0  # how much its curves glow, 0 to 1
        self.glow_colour = colour_of(settings, "look.glow_colour")  # None: each line's own
        self.rows: Optional[Tuple[int, ...]] = None  # its curve's colours by height, top row first: a Scope's or a Spectrum's with Gradient
        self.arrange()

    def _fits(self, text: str) -> bool:
        return _wide(text, NAME * self.s) <= self.panel.width() - 11 * self.s

    def box(self, left: float, top: float, right: float, bottom: float) -> QRect:
        """What's left of the panel without so many px at each side."""
        s, panel = self.s, self.panel
        x, y = panel.x() + round(left * s), panel.y() + round(top * s)
        return QRect(x, y, max(panel.x() + panel.width() - round(right * s) - x, 0), max(panel.y() + panel.height() - round(bottom * s) - y, 0))

    def say(self, p: QPainter, x: float, y: float, text: str, px: float = SMALL, colour: Optional[QColor] = None) -> None:
        _words(p, x, y, text, px * self.s, colour or self.look.soft, self.halo, self.thick)

    def say_name(self, p: QPainter, more: str = "") -> None:
        s, panel = self.s, self.panel
        if self.names and self._fits(self.name) and panel.height() >= 40 * s:
            self.say(p, panel.x() + 8 * s, panel.y() + 15 * s, self.name, NAME)
            if more and self._fits(self.name + "  " + more):
                self.say(p, panel.x() + 8 * s + _wide(self.name + " ", NAME * s) + 2 * s, panel.y() + 15 * s, more, SMALL)

    def stroke(self, sheet: Sheet, view: View, part: int, thick: float, colour: QColor, rows: Optional[Sequence[int]] = None) -> None:
        """A curve at the room's corner, on its glow when it has one."""
        if self.glowing > 0:  # in its own colour, else the line's
            own = self.glow_colour is None
            view.glow(sheet, self.room.x(), self.room.y(), part, thick, self.glowing, colour if own else self.glow_colour, rows if own else None)
        view.draw(sheet, self.room.x(), self.room.y(), part, thick, colour, rows)

    def where(self, reading: str) -> QRect:
        """Where one of its numbers is, with its name. Empty when it doesn't show it."""
        return QRect()

    def arrange(self) -> None: ...
    def below(self, p: QPainter, view: Optional[View]) -> None: ...
    def above(self, p: QPainter, view: Optional[View]) -> None: self.say_name(p)
    def picture(self, p: QPainter, view: View) -> None: ...
    def curves(self, sheet: Sheet, view: View) -> None: ...
    def moving(self, p: QPainter, numbers: Numbers) -> None: ...
    def readout(self, p: QPainter, numbers: Numbers, readouts: Readouts) -> None: ...


class Ring(Face):
    """A picture that's written round and round. The newest part always shows at the right, or at the bottom when it runs down."""

    full = behind = True

    def arrange(self) -> None:
        self.room = self.panel

    def picture(self, p: QPainter, view: View) -> None:
        room, down = self.room, self.name == "Spectrogram" and value(self.settings, "spectrogram.direction") == 1
        wide, high = room.width(), room.height()
        length = high if down else wide
        first = (view.head() + 1) % length
        for start, end, at in ((first, length, 0), (0, first, length - first)):
            if end > start:  # Qt takes a part without a width for the whole picture
                part = QRect(0, start, wide, end - start) if down else QRect(start, 0, end - start, high)
                p.drawImage(room.topLeft() + (QPoint(0, at) if down else QPoint(at, 0)), view.picture, part)


class Spectrogram(Ring):
    name = "Spectrogram"

    def above(self, p: QPainter, view: Optional[View]) -> None:
        s, room, down = self.s, self.room, value(self.settings, "spectrogram.direction") == 1
        keys = round(9 * s) if value(self.settings, "spectrogram.piano") and view else 0

        def strip(first: float, last: float, thick: float) -> QRectF:  # along the axis, at its side
            return QRectF(room.x() + first, room.bottom() + 1 - thick, last - first, thick) if down else QRectF(room.x(), room.y() + first, thick, last - first)

        if keys:
            p.setClipRect(room)
            p.fillRect(strip(0, room.width() if down else room.height(), keys), _faded(self.look.soft, .75))
            for key in range(12, 140):
                ends = sorted(view.where(440 * 2 ** ((key + half - 69) / 12)) for half in (-.5, .5))
                if key % 12 in (1, 3, 6, 8, 10) and ends[1] - ends[0] >= 1.5:
                    p.fillRect(strip(*ends, .62 * keys), self.look.back)
                elif not key % 12:  # every C begins an octave
                    start = view.where(440 * 2 ** ((key - .5 - 69) / 12))
                    p.fillRect(strip(start - .5 * s, start + .5 * s, keys), self.look.back)
            p.setClipping(False)
        if self.names and view:
            end = room.width() + 4 * s
            for hz, text in ((10000, "10k"), (1000, "1k"), (100, "100")):
                at, half = view.where(hz), _wide(text, SMALL * s) / 2
                if down:
                    if at + half + 4 * s < end:  # a narrow one has no room for all of them
                        self.say(p, room.x() + at - half, room.bottom() - 5 * s - keys, text)
                        end = at - half
                elif at >= 30 * s:  # not where its name is
                    self.say(p, room.x() + 8 * s + keys, room.y() + at + 3.5 * s, text)
        self.say_name(p)


class Waveform(Ring):
    name = "Waveform"

    def below(self, p: QPainter, view: Optional[View]) -> None:
        if self.lines:
            p.fillRect(QRectF(self.room.x(), self.room.y() + (self.room.height() - self.s) / 2, self.room.width(), self.s), self.hair)

    def readout(self, p: QPainter, numbers: Numbers, readouts: Readouts) -> None:
        """A line where each bar begins while the DAW plays, stronger on bars 1, 5, 9 and so on, which have their numbers where there's room."""
        song, settings = readouts.song, self.settings
        if not song or not value(settings, "waveform.bars"):
            return
        speed = int(value(settings, "spectrogram.speed") if value(settings, "waveform.linked") else value(settings, "waveform.speed"))
        room, s = self.room, self.s
        lines = bar_lines(song, readouts.edge, room.width(), numbers.rate, speed, readouts.start)
        if not lines:
            return
        numbered = 4 * song.beats * 4 / song.unit * 60e9 / song.tempo / _per_px(numbers.rate, speed) >= 24 * s
        thin = max(1, round(s))
        for x, bar in lines:
            strong, column = bar % 4 == 1, room.x() + round(x - .5)
            p.fillRect(QRect(column, room.y(), thin, room.height()), _faded(self.look.soft, .75 if strong else .3))
            if strong and numbered and column + thin + 3 * s + _wide(str(bar), SMALL * s) <= room.x() + room.width():
                self.say(p, column + thin + 3 * s, room.y() + room.height() - 5 * s, str(bar))


class Scope(Face):
    name, behind = "Oscilloscope", True

    def arrange(self) -> None:
        self.room = self.box(0, 8, 0, 8)
        self.rows = _by_height(self.settings, "scope", self.look, True)

    def below(self, p: QPainter, view: Optional[View]) -> None:
        if self.lines:
            p.fillRect(QRectF(self.room.x(), self.room.y() + (self.room.height() - self.s) / 2, self.room.width(), self.s), self.hair)

    def curves(self, sheet: Sheet, view: View) -> None:
        self.stroke(sheet, view, 0, 1.5 * self.s, self.look.main, self.rows)


class Spectrum(Face):
    name, behind = "Spectrum", True

    def arrange(self) -> None:
        self.room = self.box(0, 4, 0, 0)
        self.rows = _by_height(self.settings, "spectrum", self.look, False)

    def below(self, p: QPainter, view: Optional[View]) -> None:
        if self.lines and view and value(self.settings, "spectrum.lines"):
            for hz in (50, 100, 200, 500, 1000, 2000, 5000, 10000):
                at = view.where(hz)
                if 0 < at < self.room.width():
                    faint = _faded(self.hair, self.hair.alphaF() * (1 if hz in (100, 1000, 10000) else .45))
                    p.fillRect(QRect(self.room.x() + math.floor(at), self.panel.y(), max(1, round(self.s)), self.panel.height()), faint)

    def above(self, p: QPainter, view: Optional[View]) -> None:
        if self.names and view and value(self.settings, "spectrum.lines"):
            gap, end = 4 * self.s, self.panel.right() + self.s
            for hz, text in ((10000, "10k"), (1000, "1k"), (100, "100")):
                where = view.where(hz)
                at = self.room.x() + math.floor(where) + gap
                if where >= 0 and at + _wide(text, SMALL * self.s) + gap < end:  # with a linear axis the lower ones lie close together
                    self.say(p, at, self.panel.bottom() - 5 * self.s, text)
                    end = at
        self.say_name(p)

    def curves(self, sheet: Sheet, view: View) -> None:
        x, y, fade = self.room.x(), self.room.y(), .3 if self.ghost else .5
        view.fill(sheet, x, y, 0, _faded(self.look.main, fade), None if self.rows is None else tuple(round(255 * fade) << 24 | each & 0xFFFFFF for each in self.rows))
        if value(self.settings, "spectrum.peak_hold"):
            self.stroke(sheet, view, 1, self.s, _faded(self.look.second, .85))
        if view.frozen:  # what Freeze holds: thinner, fainter, and never filled
            self.stroke(sheet, view, 2, self.s, _faded(self.look.main, .5))
        self.stroke(sheet, view, 0, 1.5 * self.s, self.look.main, self.rows)

    def where(self, reading: str) -> QRect:
        return self.key_box if reading == "key" else QRect()

    def readout(self, p: QPainter, numbers: Numbers, readouts: Readouts) -> None:
        """The key and the lowest note in the top left corner, after its name or below it. A key that's held has a lock before it."""
        self.key_box = QRect()
        if not value(self.settings, "spectrum.key"):
            return
        s, panel, px = self.s, self.panel, SMALL * self.s
        key, sure, hz = readouts.held or (numbers.key, numbers.key_sure, numbers.note_hz)
        name = key_name(key) or "Listening"
        low = note(hz, True) if isinstance(hz, (int, float)) and math.isfinite(hz) and hz > 0 else ""
        lock, start, end = (10 * s if readouts.held else 0), panel.x() + 8 * s, _freeze_at(panel, s).x() - 6 * s
        named = self.names and self._fits(self.name) and panel.height() >= 40 * s
        places = [(start + _wide(self.name, NAME * s) + 8 * s, panel.y() + 15 * s)] if named else [(start, panel.y() + 15 * s)]
        if named and panel.height() >= 64 * s:
            places.append((start, panel.y() + 29 * s))
        for said in ((name, low), (name, "")) if low else ((name, ""),):
            wide = lock + _wide(said[0], px) + (6 * s + _wide(said[1], px) if said[1] else 0)
            for x, y in places:
                if x + wide <= end:
                    if lock:
                        _lock(p, x, y, s, self.look.ink, self.halo)
                    self.say(p, x + lock, y, said[0], SMALL, self.look.ink)
                    if said[1]:
                        self.say(p, x + lock + _wide(said[0], px) + 6 * s, y, said[1])
                    self.key_box = QRectF(x, y - 10 * s, wide, 13 * s).toAlignedRect()
                    return


def _mark_path(service: str) -> Optional[QPainterPath]:
    """dawqol's own line mark of a service, in its 24 x 24 box (api/templates/marks.html): Spotify's and YouTube's, as asked."""
    path, kind = QPainterPath(), service.split("-")[0]
    if kind == "youtube":
        path.addRoundedRect(QRectF(3, 5, 18, 14), 2.5, 2.5)
        path.addPolygon(QPolygonF([QPointF(10, 9), QPointF(10, 15), QPointF(15, 12)]))
        path.closeSubpath()
    elif kind == "spotify":
        for (x, y), arc in (((4, 8.8), (9.3, 7.1, 15.2, 7.6, 20, 10.2)), ((5, 13), (9.5, 11.6, 14.2, 12, 18.2, 14.2)), ((6, 17), (9.6, 15.9, 13.2, 16.2, 16.4, 17.9))):
            path.moveTo(x, y)
            path.cubicTo(*arc)
    else:
        return None
    return path


def _mark(p: QPainter, x: float, y: float, side: float, path: QPainterPath, colour: QColor, halo: Optional[QColor], s: float) -> None:
    """A mark in a square of `side` px at x, y: its lines 1.2 s px thick, round, with a halo in a ghost as text has."""
    shown = QTransform().translate(x, y).scale(side / 24, side / 24).map(path)
    if halo is not None:
        p.strokePath(shown, QPen(halo, 4.2 * s, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    p.strokePath(shown, QPen(colour, 1.2 * s, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))


class Loudness(Face):
    name = "Loudness"

    def arrange(self) -> None:
        s = self.s
        inside = self.box(8, 23 if self.titled else 8, 8, 8)
        thick, apart = round(5 * s), round(2 * s)
        self.bars = [QRect(inside.x() + side * (thick + apart), inside.y(), thick, inside.height()) for side in (0, 1)]
        self.shown = [(name, short) for key, name, short in READINGS if value(self.settings, "loudness." + key)]
        self.said: List[str] = []
        self.when = None
        self.places: List[Tuple[int, int, int]] = []  # of each reading: where its name begins, where its number ends, and their baseline
        self.size, self.short, self.keyed, self.named = 0, False, False, True
        box = QRect(inside.x() + 2 * thick + apart + round(9 * s), inside.y(), max(inside.width() - 2 * thick - apart - round(9 * s), 0), inside.height())
        cut = round(10 * s)
        if box.height() - cut >= round(FEWEST * s):  # the signs' row is kept whether or not there are any, so that nothing jumps
            self.row = QRect(box.x(), box.y() + box.height() - cut, box.width(), round(ROW * s))
            box.setHeight(box.height() - cut)
        self._share(box)

    def _share(self, box: QRect) -> None:
        """Who gets how much of the room beside the bars: all the readings come first, then the past, then long names."""
        s, count = self.s, len(self.shown)
        past = value(self.settings, "loudness.history") == 1
        beside, under, gap = 56 * s, 44 * s, 10 * s
        if not count:
            self.room = box if past and box.width() >= beside and box.height() >= 24 * s else QRect()
            return
        for where in (("beside", "under", "") if past else ("",)):
            for columns in (1, 2, 3, 4):
                for short in (False, True):
                    rows = math.ceil(count / columns)
                    wide = box.width() - (beside + gap if where == "beside" else 0)
                    high = box.height() * .62 - gap if where == "under" else box.height()
                    if where == "under" and box.height() - high - gap < under:
                        continue
                    keyed = bool(where)
                    names = self._names(short, keyed)
                    size = min(high / rows / 1.12, ((wide - (columns - 1) * 14 * s) / columns - names) / 3, BIGGEST * s, max(box.height() / 3.4, 20 * s))
                    if size < NUMBER * s:
                        continue
                    crisp = int(size) // CRISP * CRISP
                    self._place(box, columns, rows, short, keyed, crisp if crisp >= NUMBER * s else int(size), names, high if where == "under" else box.height())
                    if where == "beside":
                        left = max(right for _, right, _ in self.places) + round(gap)
                        self.room = QRect(left, box.y(), box.x() + box.width() - left, box.height())
                    elif where == "under":
                        top = box.y() + round(high + gap)
                        self.room = QRect(box.x(), top, box.width(), box.y() + box.height() - top)
                    return
        rows, size = max(int(box.height() / (1.12 * NUMBER * s)), 1), max(int(NUMBER * s), 1)  # not all of them fit
        self.shown = self.shown[:rows]
        for names in (self._names(True, False), 0):
            if names + 3 * size <= box.width():
                self.named = bool(names)
                self._place(box, 1, rows, True, False, size, names, box.height())
                return

    def where(self, reading: str) -> QRect:
        name = next((name for key, name, _ in READINGS if key == reading), None)
        for (shown, _), (x, right, y) in zip(self.shown, self.places):
            if shown == name:
                return QRect(x, y - round(.85 * self.size), right - x, self.size)
        return QRect()

    def _names(self, short: bool, keyed: bool) -> float:
        """How much room they take, with what's between them and the numbers."""
        return max(_wide(names[short], NAME * self.s) for names in self.shown) + (9 * self.s if keyed else 0) + 7 * self.s

    def _place(self, box: QRect, columns: int, rows: int, short: bool, keyed: bool, size: int, names: float, high: float) -> None:
        self.size, self.short, self.keyed = size, short, keyed
        each = names + SIGNS * .6 * size  # each sign is .6 of its size wide
        for at in range(len(self.shown)):
            x, row = box.x() + (at // rows) * (each + 14 * self.s), at % rows
            self.places.append((round(x), round(x + each), round(box.y() + high * (row + .5) / rows + .35 * size)))

    def below(self, p: QPainter, view: Optional[View]) -> None:
        s = self.s
        if not self.ghost:
            for bar in self.bars:
                p.fillRect(bar, _faded(self.look.back, .8))
            if not self.room.isEmpty():
                p.setPen(Qt.NoPen)
                p.setBrush(_faded(self.look.back, .55))
                p.drawRoundedRect(self.room, 4 * s, 4 * s)
        if self.lines and not self.room.isEmpty():  # the target is always a third from the top: that's how the scale is made
            y = self.room.y() + round(self.room.height() / 3)
            p.setPen(QPen(_faded(self.look.soft, .8), max(1, round(s)), Qt.CustomDashLine, Qt.FlatCap))
            pen = p.pen()
            pen.setDashPattern([4, 3])
            p.setPen(pen)
            p.setRenderHint(QPainter.Antialiasing, False)
            p.drawLine(self.room.x(), y, self.room.right(), y)
            p.setRenderHint(QPainter.Antialiasing)

    def above(self, p: QPainter, view: Optional[View]) -> None:
        s = self.s
        if self.titled:
            self.say_name(p, "LU" if value(self.settings, "loudness.unit") else "LUFS")
        for (name, short), (x, _, y) in zip(self.shown, self.places):
            if self.keyed and name in ("Momentary", "Short-term"):  # its curve has the same colour
                p.setPen(Qt.NoPen)
                p.setBrush(self.look.second if name == "Momentary" else self.look.main)
                p.drawEllipse(QPointF(x + 2.5 * s, y - 3.5 * s), 2.5 * s, 2.5 * s)
            if self.named:
                self.say(p, x + (9 * s if self.keyed else 0), y, short if self.short else name, NAME)
        if self.names and self.room.width() > 60 * s and self.room.height() > 50 * s:
            target = value(self.settings, "loudness.target")
            text = "0" if value(self.settings, "loudness.unit") else f"−{abs(target):g}"
            self.say(p, self.room.x() + 5 * s, self.room.y() + self.room.height() / 3 - 4 * s, text)

    def curves(self, sheet: Sheet, view: View) -> None:
        x, y = self.room.x(), self.room.y()
        view.fill(sheet, x, y, 0, _faded(self.look.main, .25 if self.ghost else .4))
        self.stroke(sheet, view, 1, self.s, _faded(self.look.second, .7))
        self.stroke(sheet, view, 0, 1.5 * self.s, self.look.main)

    def moving(self, p: QPainter, numbers: Numbers) -> None:
        s, its = self.s, self.look
        speed, more = ("slow" if value(self.settings, "loudness.rms") else "fast"), 3 if value(self.settings, "loudness.rms_plus3") else 0
        for bar, side in zip(self.bars, "lr"):
            def height(level: float) -> int:
                return round(bar.height() * min(max(1 - level / QUIET, 0), 1))

            held, peak, rms = height(getattr(numbers, "held_" + side)), height(getattr(numbers, "peak_" + side)), height(getattr(numbers, f"rms_{speed}_{side}") + more)
            bottom = bar.y() + bar.height()
            p.fillRect(bar.x(), bottom - peak, bar.width(), peak, _faded(its.main, .45))
            p.fillRect(bar.x(), bottom - rms, bar.width(), rms, its.main)
            if held:
                p.fillRect(bar.x(), max(bottom - held, bar.y()), bar.width(), max(1, round(s)), its.ink)
            if getattr(numbers, "held_" + side) > 0:  # it was over full scale a moment ago
                p.fillRect(bar.x(), bar.y() - round(4 * s), bar.width(), round(3 * s), LIGHTS[its.light][1])
        when = int(numbers.worked_seconds * TEXTS)
        if when != self.when:
            self.when, self.said = when, [text for _, text in readings(numbers, self.settings)]
        style = int(value(self.settings, "look.numbers"))
        for text, (_, right, y) in zip(self.said, self.places):
            _number(p, right, y, text, self.size, its.ink, self.halo, self.thick, style)

    def readout(self, p: QPainter, numbers: Numbers, readouts: Readouts) -> None:
        """The mix lights that are on from the left, and the streaming line at the right. With less room the lights lose their words first, then
        the streaming line says only its number, and then there's nothing."""
        self.signs = []
        row, s = self.row, self.s
        lights = numbers.lights if value(self.settings, "readouts.lights") and math.isfinite(numbers.lights) else 0
        lit = [(name, word) for name, bit, word in MIX_LIGHTS if int(lights) & bit]
        short = readouts.streaming[0]
        if row.isEmpty() or not lit and not short:
            return
        px, side = SMALL * s, row.height()
        number = " ".join(short.split()[-2:]) if short.endswith(" dB") else "as is" if short.endswith(" as is") else short
        texts = [short, number] if short else [""]
        for words, text in ([(True, text) for text in texts[:1]] if lit else []) + [(False, text) for text in texts]:
            boxes, x = [], row.x()
            for name, word in lit:
                wide = side + (math.ceil(3 * s + _wide(word, px)) if words else 0)
                boxes.append(("light-" + name, QRect(x, row.y(), wide, side), word if words else ""))
                x += wide + round((6 if words else 2) * s)
            used = boxes[-1][1].right() + 1 - row.x() if boxes else 0
            wide = _wide(text, px) if text else 0
            if used + (10 * s if boxes and text else 0) + wide <= row.width():
                break
        else:
            return
        mark, room = _mark_path(readouts.service) if text else None, side + round(3 * s)
        if mark and used + (10 * s if boxes else 0) + wide + room > row.width():
            mark = None  # the mark goes before any words do
        middle, base = row.y() + side / 2, row.y() + side / 2 + 3.5 * s
        careful, much = LIGHTS[self.look.light]
        for (name, box, word), (key, _) in zip(boxes, lit):
            centre = QPointF(box.x() + side / 2, middle)
            if key in ("clipping", "phase"):
                p.setPen(Qt.NoPen)
                p.setBrush(much)
                p.drawEllipse(centre, 3 * s, 3 * s)
            else:  # a ring, for whoever can't tell the colours apart
                p.setPen(QPen(careful, 2 * s))
                p.setBrush(Qt.NoBrush)
                p.drawEllipse(centre, 2 * s, 2 * s)
            if word:
                self.say(p, box.x() + side + 3 * s, base, word, SMALL, self.look.ink)
        self.signs = boxes
        if text:
            left = row.x() + row.width() - wide - (room if mark else 0)
            if mark:
                _mark(p, left, row.y(), side, mark, self.look.ink if self.look.light else QColor("white"), self.halo, s)
            self.say(p, left + (room if mark else 0), base, text, SMALL, self.look.ink)
            self.signs.append(("streaming", QRect(math.floor(left), row.y(), row.x() + row.width() - math.floor(left), side), text))


def _track(p: QPainter, box: QRectF, s: float, colour: QColor, lines: bool) -> None:
    """The way that a correlation goes on, from -1 to 1, with its middle."""
    if lines:
        p.setPen(Qt.NoPen)
        p.setBrush(colour)
        p.drawRoundedRect(box, box.height() / 2, box.height() / 2)
        p.fillRect(QRectF(box.center().x() - s / 2, box.y() - 2 * s, s, box.height() + 4 * s), colour)


def _correlation(p: QPainter, box: QRectF, s: float, much: float, colour: QColor, its: Look) -> None:
    """From the middle to where it is now: to the right in its colour, and to the left, out of phase, in red."""
    middle, at = box.center().x(), box.center().x() + (box.width() - 2 * s) / 2 * much
    p.fillRect(QRectF(min(middle, at), box.y(), abs(at - middle), box.height()), colour if much >= 0 else LIGHTS[its.light][1])
    p.fillRect(QRectF(round(at - s), round(box.y() - 2 * s), round(2 * s), round(box.height() + 4 * s)), its.ink)


class Stereo(Face):
    name = "Stereometer"

    def arrange(self) -> None:
        s = self.s
        self.kind, self.whole = int(value(self.settings, "stereo.view")), int(value(self.settings, "stereo.correlation"))
        self.rows: List[Tuple[str, str]] = [("width", band) for band in BANDS] if value(self.settings, "stereo.width") else []
        self.rows += {0: [], 1: [("correlation", "")], 2: [("correlation", band) for band in BANDS]}[self.whole]
        if self.panel.height() < (50 + 8 * len(self.rows)) * s:
            self.rows = []
        inside = self.box(6, 20 if self.titled else 6, 6, 6 + (8 * len(self.rows) + 4 if self.rows else 0))
        wide, high = inside.width(), inside.height()
        if self.kind == 2:  # half a circle
            wide = min(wide, 2 * high - 1)
            high = min(high, (wide + 1) // 2)
        else:
            wide = high = min(wide, high)
        self.room = QRect(inside.x() + (inside.width() - wide) // 2, inside.y() + (inside.height() - high) // 2, max(wide, 0), max(high, 0))
        track = self.box(9, 0, 9, 0)
        self.tracks = [QRectF(track.x(), self.panel.y() + self.panel.height() - (8 * (len(self.rows) - at) + 1) * s, track.width(), 3 * s) for at in range(len(self.rows))]

    def below(self, p: QPainter, view: Optional[View]) -> None:
        s, w, h = self.s, self.room.width(), self.room.height()
        if self.lines and w > 24 * s:
            p.setPen(QPen(self.hair, s))
            p.setBrush(Qt.NoBrush)
            if self.kind == 2:
                reach = min((w - 1) // 2, h - 1)
                foot = QPointF(self.room.x() + w / 2, self.room.y() + (h - 1 + reach) // 2 + .5)
                p.drawArc(QRectF(foot.x() - reach, foot.y() - reach, 2 * reach, 2 * reach), 0, 180 * 16)
                p.drawLine(foot - QPointF(reach, 0), foot + QPointF(reach, 0))
                turns = (45, 90, 135)
            else:
                reach, foot = (min(w, h) - 1) / 2, QPointF(self.room.x() + w / 2, self.room.y() + h / 2)
                p.drawEllipse(foot, reach, reach)
                turns = (45, 90, 135, 225, 270, 315) if self.kind == 0 else (0, 45, 90, 180, 225, 270)
            for turn in turns:
                p.drawLine(foot, foot + QPointF(reach * math.cos(math.radians(turn)), -reach * math.sin(math.radians(turn))))
        for track in self.tracks:
            _track(p, track, s, self.hair, not self.ghost or self.lines)

    def above(self, p: QPainter, view: Optional[View]) -> None:
        if self.titled:
            self.say_name(p)

    def picture(self, p: QPainter, view: View) -> None:
        p.drawImage(self.room.topLeft(), view.picture)

    def moving(self, p: QPainter, numbers: Numbers) -> None:
        for (what, band), track in zip(self.rows, self.tracks):
            colour = getattr(self.look, band) if band else self.look.main
            if what == "correlation":
                _correlation(p, track, self.s, getattr(numbers, "correlation" + (band and "_" + band)), colour, self.look)
            else:  # how wide a band is, and to which side it leans
                wide, leans = getattr(numbers, "width_" + band), getattr(numbers, "balance_" + band)
                half = max(track.width() / 2 * wide, 1.5 * self.s)
                at = track.center().x() + (track.width() / 2 - half) * leans
                p.fillRect(QRectF(at - half, track.y(), 2 * half, track.height()), colour)


class Correlation(Face):
    name = "Correlation"

    def arrange(self) -> None:
        s = self.s
        bands = [("All", "")] + ([(band.capitalize(), band) for band in BANDS] if value(self.settings, "correlation.bands") else [])
        inside = self.box(9, 24 if self.titled else 6, 9, 17 if self.titled else 6)
        while len(bands) > 1 and inside.height() < 11 * s * len(bands):
            bands.pop()
        self.marked = value(self.settings, "look.labels") == 1 and inside.width() >= 100 * s  # there's room to say which band is which
        left = round(30 * s) if self.marked and len(bands) > 1 else 0
        self.rows, high = [], inside.height() / len(bands)
        for at, (name, band) in enumerate(bands):
            thick = (3 if band else 5) * s
            self.rows.append((name, band, QRectF(inside.x() + left, inside.y() + high * (at + .5) - thick / 2, max(inside.width() - left, 1), thick)))

    def below(self, p: QPainter, view: Optional[View]) -> None:
        for _, _, box in self.rows:
            _track(p, box, self.s, self.hair, not self.ghost or self.lines)

    def above(self, p: QPainter, view: Optional[View]) -> None:
        if self.names and self.marked and len(self.rows) > 1:
            for name, _, box in self.rows:
                self.say(p, self.panel.x() + 9 * self.s, box.center().y() + 3.5 * self.s, name)
        if self.names and self.titled:
            self.say_name(p)
            box = self.rows[-1][2]
            for text, at in (("−1", box.x()), ("0", box.center().x()), ("+1", box.right())):
                wide = _wide(text, SMALL * self.s)
                self.say(p, min(max(at - wide / 2, box.x()), box.right() - wide) if text != "0" else at - wide / 2, self.panel.bottom() - 6 * self.s, text)

    def moving(self, p: QPainter, numbers: Numbers) -> None:
        for _, band, box in self.rows:
            _correlation(p, box, self.s, getattr(numbers, "correlation" + (band and "_" + band)), getattr(self.look, band) if band else self.look.main, self.look)


class Vu(Face):
    name = "VU"
    marks = (0, 3, -20, -10, -5, -3, -7, 1, -1, 2, -2)  # those that matter most come first, and the others get a number if there's room

    def arrange(self) -> None:
        s, panel = self.s, self.panel
        over, foot = (27 if self.titled else 15) * s, 6 * s
        self.reach = max(min((panel.width() - 34 * s) / math.sqrt(2), panel.height() - over - foot), 1)
        top = panel.y() + over + max(panel.height() - over - foot - self.reach, 0) / 2
        self.pivot = QPointF(panel.x() + panel.width() / 2, top + self.reach)
        self.lamp = QPointF(panel.x() + panel.width() - 12 * s, panel.y() + (11 if self.titled else 8) * s)
        self.worded = panel.width() >= 150 * s
        self.numbers: List[Tuple[str, QRectF, bool]] = []
        light = (35 if self.worded else 7) * s
        taken = [QRectF(self.lamp.x() - light, panel.y(), light + 12 * s, self.lamp.y() + 5.5 * s - panel.y())] + ([QRectF(panel.x(), panel.y(), 26 * s, 17 * s)] if self.titled else [])
        for vu in self.marks:
            text, middle = str(abs(vu)), self.at(needle(vu), self.reach + 10 * s)
            wide = _wide(text, SMALL * s)
            box = QRectF(middle.x() - wide / 2, middle.y() - 3.5 * s, wide, 7 * s)
            if not any(box.adjusted(-2 * s, -s, 2 * s, s).intersects(other) for other in taken):
                self.numbers.append((text, box, vu > 0))
                taken.append(box)

    def at(self, degrees: float, reach: float) -> QPointF:
        turn = math.radians(degrees)
        return self.pivot + QPointF(reach * math.sin(turn), -reach * math.cos(turn))

    def below(self, p: QPainter, view: Optional[View]) -> None:
        s, reach, red = self.s, self.reach, LIGHTS[self.look.light][1]
        whole = QRectF(self.pivot.x() - reach, self.pivot.y() - reach, 2 * reach, 2 * reach)
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(self.look.soft, s, Qt.SolidLine, Qt.FlatCap))
        zero = needle(0)
        p.drawArc(whole, round(16 * (90 - zero)), round(16 * (zero + 45)))
        p.setPen(QPen(red, 2.5 * s, Qt.SolidLine, Qt.FlatCap))
        p.drawArc(whole, 16 * 45, round(16 * (45 - zero)))
        for vu in self.marks if len(self.numbers) > 6 else self.marks[:5]:
            p.setPen(QPen(red if vu > 0 else self.look.soft, s))
            p.drawLine(self.at(needle(vu), reach), self.at(needle(vu), reach + 4 * s))
        for text, box, over in self.numbers:
            _words(p, box.x(), box.bottom(), text, SMALL * s, red if over else self.look.soft, self.halo, self.thick)
        if not self.ghost:
            p.setPen(Qt.NoPen)
            p.setBrush(self.look.line)
            p.drawEllipse(self.lamp, 3 * s, 3 * s)

    def above(self, p: QPainter, view: Optional[View]) -> None:
        if self.titled:
            self.say_name(p)

    def moving(self, p: QPainter, numbers: Numbers) -> None:
        s, turn = self.s, needle(numbers.vu)
        aside = math.radians(turn + 90)
        across = QPointF(math.sin(aside), -math.cos(aside))
        foot, tip = self.at(turn, 0), self.at(turn, self.reach - 3 * s)
        p.setPen(Qt.NoPen)
        p.setBrush(self.look.main)
        p.drawPolygon(QPolygonF([foot - across * (1.6 * s), tip - across * (.7 * s), tip + across * (.7 * s), foot + across * (1.6 * s)]))
        p.setBrush(self.look.line if not self.ghost else self.look.main)
        p.drawPie(QRectF(self.pivot.x() - 6 * s, self.pivot.y() - 6 * s, 12 * s, 12 * s), 0, 180 * 16)
        if numbers.vu_peak >= value(self.settings, "vu.peak_light"):
            over = numbers.vu_peak >= 0
            colour, text = LIGHTS[self.look.light][over], "Clip" if over else "Peak"
            if over:
                p.setBrush(_faded(colour, .3))
                p.drawEllipse(self.lamp, 6 * s, 6 * s)
                p.setBrush(colour)
                p.drawEllipse(self.lamp, 3.5 * s, 3.5 * s)
            else:  # a ring, for whoever can't tell the colours apart
                p.setBrush(Qt.NoBrush)
                p.setPen(QPen(colour, 2 * s))
                p.drawEllipse(self.lamp, 4 * s, 4 * s)
            if self.worded:
                self.say(p, self.lamp.x() - 9 * s - _wide(text, SMALL * s), self.lamp.y() + 3.5 * s, text, SMALL, self.look.ink)


FACES = {"spectrogram": Spectrogram, "waveform": Waveform, "loudness": Loudness, "stereo": Stereo, "vu": Vu, "scope": Scope, "spectrum": Spectrum, "correlation": Correlation}


def room(meter: str, rect: QRect, settings: dict, scale: float) -> QRect:
    """Where the meter's picture or its curves go in a cell. Empty when it has none, or no room for them."""
    return FACES[meter](rect, settings, look("console"), False, scale).room


# What a window lays on top of its meters

def _halo(its: Look, chosen: Optional[QColor] = None) -> QColor:
    """What's around small signs in a ghost: the shadow's colour where somebody chose one, else the opposite of its lines, as in its shadow."""
    if chosen is not None:
        return QColor(chosen.red(), chosen.green(), chosen.blue(), 160)
    return QColor(255, 255, 255, 170) if its.glow("main") else QColor(0, 0, 0, 150)


def _rows(text: str, px: float, wide: float) -> List[str]:
    """The text in rows that aren't wider than that. None when a word doesn't fit."""
    rows: List[str] = []
    for word in text.split():
        if rows and _wide(f"{rows[-1]} {word}", px) <= wide:
            rows[-1] += " " + word
        elif _wide(word, px) <= wide:
            rows.append(word)
        else:
            return []
    return rows


@lru_cache(maxsize=16)
def _laid_out(text: str, wide: int, high: int, s: float) -> Tuple[float, List[str]]:
    """How big the line about hearing gets in a window of that size, and its rows. No rows: there's no room for it."""
    for px in LINE:
        room = wide - 24 * s
        rows = _rows(text, px * s, room)
        if rows and len(rows) * 1.35 * px * s <= high - 14 * s:
            while len(rows) > 1:  # as narrow as it gets without another row, so that no word stands alone
                room -= 4 * s
                narrower = _rows(text, px * s, room)
                if not narrower or len(narrower) > len(rows):
                    break
                rows = narrower
            return px * s, rows
    return 0.0, []


def _plate(p: QPainter, box: QRect, its: Look, s: float, line: QColor, fill: QColor) -> None:
    p.setPen(QPen(line, s))
    p.setBrush(fill)
    p.drawRoundedRect(QRectF(box).adjusted(s / 2, s / 2, -s / 2, -s / 2), 5 * s, 5 * s)


def say_across(p: QPainter, whole: QRect, text: str, its: Look, s: float, ghost: bool) -> None:
    """The meters get dim, and over them it says why there's nothing in them. Only if all of it fits."""
    if ghost:
        p.setCompositionMode(QPainter.CompositionMode_DestinationIn)
        p.fillRect(whole, QColor(0, 0, 0, round(255 * DIMMED)))
        p.setCompositionMode(QPainter.CompositionMode_SourceOver)
    else:
        p.fillRect(whole, _faded(its.panel, 1 - DIMMED))
    px, rows = _laid_out(text, whole.width(), whole.height(), s)
    if not rows:
        return
    step = 1.35 * px
    middle, top = whole.x() + whole.width() / 2, whole.y() + (whole.height() - len(rows) * step) / 2
    if not ghost:
        wide = max(_wide(row, px) for row in rows)
        _plate(p, QRectF(middle - wide / 2 - 9 * s, top - 5 * s, wide + 18 * s, len(rows) * step + 10 * s).toAlignedRect(), its, s, its.line, _faded(its.back, .94))
    for at, row in enumerate(rows):
        _words(p, middle - _wide(row, px) / 2, top + at * step + .97 * px, row, px, its.ink, _halo(its) if ghost else None, 3 * s)


def _corner(panel: QRect, s: float) -> QRect:
    wide, high, gap = round(26 * s), round(18 * s), round(4 * s)
    return QRect(panel.x() + panel.width() - wide - gap, panel.y() + gap, wide, high)


def _freeze_at(panel: QRect, s: float) -> QRect:
    more = _corner(panel, s)
    wide = math.ceil(_wide("Frozen", SMALL * s) + 14 * s)
    return QRect(more.x() - round(4 * s) - wide, more.y(), wide, more.height())


def _lock(p: QPainter, x: float, y: float, s: float, colour: QColor, halo: Optional[QColor]) -> None:
    """A small lock whose bottom is on the baseline y."""
    shackle = QPainterPath()
    shackle.moveTo(x + 1.8 * s, y - 5 * s)
    shackle.arcTo(QRectF(x + 1.8 * s, y - 10 * s, 3.4 * s, 6 * s), 180, -180)
    body = QPainterPath()
    body.addRoundedRect(QRectF(x, y - 5.5 * s, 7 * s, 5.5 * s), 1.2 * s, 1.2 * s)
    if halo:
        p.strokePath(body.united(shackle), QPen(halo, 3 * s, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    p.strokePath(shackle, QPen(colour, 1.3 * s))
    p.fillPath(body, colour)


def dots(cell: "Cell") -> QRect:
    """Where a meter's "⋯" is, which leads to its settings."""
    return _corner(cell.face.panel, cell.scale)


def freeze_box(cell: "Cell") -> QRect:
    """Where a Spectrum's "Freeze" is: left of its "⋯"."""
    return _freeze_at(cell.face.panel, cell.scale)


def say_freeze(p: QPainter, cell: "Cell", lit: bool, frozen: bool) -> None:
    """"Freeze", or "Frozen" while it holds a curve. `lit`: the pointer is on it."""
    s, its, at = cell.scale, cell.look, freeze_box(cell)
    _plate(p, at, its, s, its.soft if lit else its.line, its.line if lit else its.back)
    text = "Frozen" if frozen else "Freeze"
    _words(p, at.x() + (at.width() - _wide(text, SMALL * s)) / 2, at.y() + at.height() / 2 + 3.5 * s, text, SMALL * s, its.ink)


def say_rest(p: QPainter, whole: QRect, text: str, its: Look, s: float) -> QRect:
    """The ear-rest note at the right end of a bar, left of where the "⋯" is, with its Snooze, whose place it gives back. Nothing at all where
    it doesn't fit."""
    px, high, inner = NAME * s, round(32 * s), round(22 * s)
    button = math.ceil(_wide("Snooze", px) + 16 * s)
    wide = math.ceil(12 * s + _wide(text, px) + 10 * s) + button + round(5 * s)
    box = QRect(whole.x() + whole.width() - round(REST * s) - wide, whole.y() + (whole.height() - high) // 2, wide, high)
    if box.x() < whole.x() + round(8 * s) or high > whole.height() - round(8 * s):
        return QRect()
    _plate(p, box, its, s, its.line, _faded(its.back, .94))
    _words(p, box.x() + 12 * s, box.y() + high / 2 + 4 * s, text, px, its.ink)
    snooze = QRect(box.x() + box.width() - round(5 * s) - button, box.y() + (high - inner) // 2, button, inner)
    _plate(p, snooze, its, s, its.soft, its.line)
    _words(p, snooze.x() + (button - _wide("Snooze", px)) / 2, snooze.y() + 15 * s, "Snooze", px, its.ink)
    return snooze


def say_more(p: QPainter, cell: "Cell", lit: bool) -> None:
    """Paints it. `lit`: the pointer is on it."""
    s, its, at = cell.scale, cell.look, dots(cell)
    _plate(p, at, its, s, its.soft if lit else its.line, its.line if lit else its.back)
    p.setPen(Qt.NoPen)
    p.setBrush(its.ink)
    middle = QRectF(at).center()
    for step in (-6, 0, 6):
        p.drawEllipse(middle + QPointF(step * s, 0), 1.7 * s, 1.7 * s)


def box_for(text: str, s: float) -> QSize:
    """How big a small note is. In steps, so that it holds still while its numbers change."""
    step = 12 * s
    return QSize(math.ceil(math.ceil((_wide(text, NAME * s) + 14 * s) / step) * step), round(22 * s))


def say_in(p: QPainter, box: QRect, text: str, its: Look, s: float) -> None:
    _plate(p, box, its, s, its.line, its.back)
    _words(p, box.x() + (box.width() - _wide(text, NAME * s)) / 2, box.y() + 15 * s, text, NAME * s, its.ink)


def say_beside(p: QPainter, whole: QRect, at: QPoint, text: str, its: Look, s: float) -> None:
    """A note beside the pointer, or above or below it in a narrow window, and as much of it as there's room for."""
    while box_for(text, s).width() > whole.width() and " · " in text:
        text = text.rpartition(" · ")[0]
    size, near, below = box_for(text, s), round(10 * s), round(20 * s)  # the pointer itself hangs down from where it points
    box, last = QRect(at + QPoint(near, -near - size.height()), size), whole.x() + whole.width() - size.width()
    if box.x() > last:
        box.moveLeft(at.x() - near - size.width())
    if box.x() >= whole.x():
        if box.y() < whole.y():
            box.moveTop(min(max(at.y() - size.height() // 2, whole.y()), whole.y() + whole.height() - size.height()))
    else:
        box.moveTo(min(max(at.x() - size.width() // 2, whole.x()), last), max(box.y(), whole.y()))
        if box.y() + size.height() >= at.y():
            box.moveTop(at.y() + below)
    if whole.contains(box):
        say_in(p, box, text, its, s)


def cross(p: QPainter, cell: "Cell", at: QPoint) -> None:
    """A line through the pointer, along everything that has the same frequency."""
    room, thin = cell.room, max(1, round(cell.scale))
    if cell.meter == "spectrum" or value(cell.settings, "spectrogram.direction") == 1:
        p.fillRect(at.x(), room.y(), thin, room.height(), _faded(cell.look.soft, .6))
    else:
        p.fillRect(room.x(), at.y(), room.width(), thin, _faded(cell.look.soft, .6))


def outline(p: QPainter, whole: QRect, its: Look, s: float, filled: bool = False) -> None:
    """Shows where a window is, or where one would go."""
    p.setPen(QPen(_faded(its.main, .9), 2 * s))
    p.setBrush(_faded(its.main, .16) if filled else Qt.NoBrush)
    p.drawRoundedRect(QRectF(whole).adjusted(s, s, -s, -s), 6 * s, 6 * s)


def veil(sheet: Sheet, its: Look) -> None:
    """Lays a little of the panel's colour under a whole picture. Windows lets clicks through wherever there's nothing at all, so a ghost
    that's held couldn't be grabbed beside its lines."""
    p = QPainter(sheet.image)
    p.setCompositionMode(QPainter.CompositionMode_DestinationOver)
    p.fillRect(sheet.image.rect(), _faded(its.panel, .35))
    p.end()


# Windows of them

def _stops(settings: dict, meter: str, its: Look) -> Tuple[int, ...]:
    """A meter's gradient as 0xRRGGBB stops, quiet to loud: its middle one only where somebody chose one."""
    found = (colour_of(settings, f"{meter}.gradient_{end}", its) for end in ("low", "mid", "high"))
    return tuple(each.rgb() & 0xFFFFFF for each in found if each is not None)


def _by_height(settings: dict, meter: str, its: Look, mirrored: bool) -> Optional[Tuple[int, ...]]:
    """A curve's colours by height, its top row first (dqm_draw's table): from the quiet colour in the middle (the Scope) or at the
    bottom (the Spectrum) to the peak colour. None while the meter has one colour."""
    if value(settings, f"{meter}.colour") != 1:
        return None
    steps = gradient(_stops(settings, meter, its), 255, False)
    return tuple(steps[round(255 * abs(at - 127.5) / 127.5)] for at in range(256)) if mirrored else steps[::-1]


class Cell:
    """One meter in a window: where it is, what it looks like, and its view in the library. `before` is the same meter as it was, whose
    view is taken over: whatever is in its picture stays. The library must know the settings already."""

    def __init__(self, meters: Dqm, meter: str, rect: QRect, settings: dict, its: Look, ghost: bool = False, scale: float = 1.0, before: Optional["Cell"] = None) -> None:
        self.meter, self.rect, self.settings, self.look, self.ghost, self.scale = meter, rect, settings, its, ghost, scale
        self.face = FACES[meter](rect, settings, its, ghost, scale)
        self.room = self.face.room
        turned = before and value(before.settings, "spectrogram.direction") != value(settings, "spectrogram.direction")  # an old view turns only when it hears something
        if before and before.view and not turned and (before.view.width, before.view.height) == (self.room.width(), self.room.height()):
            self.view = before.view
        else:
            self.view = None if self.room.isEmpty() else meters.view(meter, self.room.width(), self.room.height())
            if before:
                before.drop()
        self._colour(meters)
        self._layers: Optional[Tuple[QImage, Optional[QImage]]] = None

    def drop(self) -> None:
        if self.view:
            self.view.drop()

    def _colour(self, meters: Dqm) -> None:
        """The colours of its picture."""
        its = self.look
        if self.meter == "spectrogram":
            for which, kind in enumerate(((0, 0, 0), (1, 2, 3), (GREY, GREY, GREY))[int(value(self.settings, "spectrogram.colormap"))]):
                meters.colours(self.meter, which, ramp(its.key, kind, self.ghost))
        elif self.meter in ("waveform", "stereo"):
            much = 215 if self.ghost else 255
            flat = {name: much << 24 | sum(round(part * much / 255) << shift for part, shift in zip(getattr(its, name).getRgb(), (16, 8, 0))) for name in (*BANDS, "main")}
            meters.colours(self.meter, 0, [flat[band] for band in BANDS])
            meters.colours(self.meter, 1, [flat["main"]])
            if self.meter == "waveform":  # the quiet parts are thin already, so they don't have to be dark too
                meters.colours(self.meter, 2, [ramp(its.key, 0, self.ghost)[90 + at * 165 // 255] for at in range(256)])
                meters.colours(self.meter, 3, gradient(_stops(self.settings, "waveform", its), much))

    def layers(self) -> Tuple[QImage, Optional[QImage]]:
        if not self._layers:
            self._layers = self._layer(True), self._layer(False)
        return self._layers

    def _layer(self, below: bool) -> QImage:
        image = QImage(self.rect.size(), QImage.Format_ARGB32_Premultiplied)
        image.fill(self.look.back if below and not self.ghost else 0)
        p = QPainter(image)
        p.setRenderHint(QPainter.Antialiasing)
        p.translate(-self.rect.topLeft())
        panel = QPainterPath()
        panel.addRoundedRect(self.face.panel, 6 * self.scale, 6 * self.scale)
        if below:
            if not self.ghost:
                p.fillPath(panel, self.look.panel)
                p.setClipPath(panel)
            self.face.below(p, self.view)
        else:
            self.face.above(p, self.view)
            if self.face.full and not self.ghost:  # its picture has corners, and the panel hasn't
                corners = QPainterPath()
                corners.addRect(self.rect)
                p.fillPath(corners.subtracted(panel), self.look.back)
        p.end()
        return image


def paint(sheet: Sheet, cells: Sequence[Cell], numbers: Numbers, meters: Dqm, more: Optional[Callable[[QPainter], None]] = None, readouts: Readouts = NO_READOUTS) -> None:
    """A whole window, whose cells fill it. `more` paints on top of them, and in a ghost window that gets a shadow as well."""
    p = QPainter(sheet.image)
    p.setCompositionMode(QPainter.CompositionMode_Source)
    for cell in cells:
        p.drawImage(cell.rect.topLeft(), cell.layers()[0])
    p.setCompositionMode(QPainter.CompositionMode_SourceOver)
    for cell in cells:
        if cell.view:
            cell.face.picture(p, cell.view)
    p.end()
    for cell in cells:
        if cell.view:
            cell.face.curves(sheet, cell.view)
    p.begin(sheet.image)
    p.setRenderHint(QPainter.Antialiasing)
    for cell in cells:
        cell.face.moving(p, numbers)
        cell.face.readout(p, numbers, readouts)
        p.drawImage(cell.rect.topLeft(), cell.layers()[1])
    if more:
        more(p)
    p.end()
    if cells and cells[0].ghost:
        first = cells[0]
        chosen = colour_of(first.settings, "look.shadow_colour")
        meters.shadow(sheet, value(first.settings, "look.shadow_size") * first.scale, value(first.settings, "look.shadow_strength") / 100,
                      chosen.rgb() & 0xFFFFFF if chosen is not None else 0xFFFFFF if first.look.glow("main") else 0x000000)
