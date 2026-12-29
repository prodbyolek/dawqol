"""What Audio Monitor's windows look like: a theme's colours, the ramps that its pictures are painted with, and its two fonts.

A ramp gets lighter by the same amount with every step, or darker in a light theme, and only then takes on the theme's colours. So a picture
can be read by its lightness alone, also by somebody who sees few colours."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any, List, Mapping, Optional, Sequence, Tuple

from PySide6.QtGui import QColor, QFont, QFontDatabase

from .meters import OPTIONS, THEMES, value

FONTS = Path(__file__).resolve().parent / "fonts"
DARK = .55  # OKLab lightness: a line that's darker gets a light glow in a ghost window, not a dark shadow
APART = .18  # of a ramp, between two of its colours at least
MOST = 215  # a ghost's opacity: what's below always shows
KINDS = (("panel", "second", "main", "ink"), ("panel", "low", "ink"), ("panel", "mid", "ink"), ("panel", "high", "ink"), ("panel", "ink"))
GREY = 4

Lab = Tuple[float, float, float]


class Look:
    """A theme: its colours by their names, as in api/meters.json."""

    back: QColor
    panel: QColor
    line: QColor
    ink: QColor
    soft: QColor
    main: QColor
    second: QColor
    low: QColor
    mid: QColor
    high: QColor

    def __init__(self, key: str) -> None:
        theme = THEMES[key]
        self.key, self.light = key, theme["light"]
        for name, colour in theme["colours"].items():
            setattr(self, name, QColor(colour))

    def glow(self, name: str) -> bool:
        return _lab(getattr(self, name))[0] < DARK


@lru_cache(maxsize=None)
def look(theme: str) -> Look:
    return Look(theme if theme in THEMES else next(iter(THEMES)))


@lru_cache(maxsize=None)
def ramp(theme: str, kind: int, ghost: bool) -> Tuple[int, ...]:
    """256 colours from silence to the loudest, as Qt's premultiplied ARGB. kind: 0 the theme's, 1 to 3 its low, mid and high, 4 grey."""
    its = look(theme)
    solid = _even([_lab(getattr(its, name)) for name in KINDS[kind]], its.light)
    if kind == GREY:
        solid = [(light, a * max(0.0, 1 - at / 40), b * max(0.0, 1 - at / 40)) for at, (light, a, b) in enumerate(solid)]
    if not ghost:
        colours = [_rgb(colour) for colour in solid]
        colours[0] = (its.panel.red(), its.panel.green(), its.panel.blue())
        return tuple(255 << 24 | red << 16 | green << 8 | blue for red, green, blue in colours)
    faded = []
    for at in range(256):  # the quiet parts are see-through, and tinted instead of dark
        alpha = round(MOST * (at / 255) ** 1.7)
        faded.append(alpha << 24 | sum(round(part * alpha / 255) << shift for part, shift in zip(_rgb(solid[64 + at * 191 // 255]), (16, 8, 0))))
    return tuple(faded)


def colour_of(settings: Mapping[str, Any], key: str, its: Optional[Look] = None) -> Optional[QColor]:
    """A colour option's colour: what somebody chose, else the theme's colour that the option names ("theme"), else None (its "unset")."""
    chosen = int(value(settings, key))
    if chosen >= 0:
        return QColor.fromRgb(chosen >> 16 & 255, chosen >> 8 & 255, chosen & 255)
    name = OPTIONS[key].get("theme")
    return getattr(its, name) if its is not None and name else None


@lru_cache(maxsize=64)
def gradient(stops: Tuple[int, ...], much: int = 255, premultiplied: bool = True) -> Tuple[int, ...]:
    """256 colours from the first 0xRRGGBB stop to the last, through each at an even place, by equal steps in OKLab, `much` opaque:
    premultiplied as dqm's pictures take them, or not, as its curves do. The ends are the stops themselves."""
    labs = [_lab(QColor.fromRgb(stop >> 16 & 255, stop >> 8 & 255, stop & 255)) for stop in stops]
    found = []
    for at in range(256):
        if at in (0, 255):
            stop = stops[0] if at == 0 else stops[-1]
            red, green, blue = stop >> 16 & 255, stop >> 8 & 255, stop & 255
        else:
            place = at / 255 * (len(labs) - 1)
            part = min(int(place), len(labs) - 2)
            red, green, blue = _rgb(tuple(one + (other - one) * (place - part) for one, other in zip(labs[part], labs[part + 1])))
        if premultiplied:
            red, green, blue = (round(each * much / 255) for each in (red, green, blue))
        found.append(much << 24 | red << 16 | green << 8 | blue)
    return tuple(found)


def _even(colours: Sequence[Lab], falls: bool) -> List[Lab]:
    """256 steps through these colours in the order of their lightness, which changes by the same amount each time."""
    first, *others = colours
    others = sorted(others, reverse=falls)
    span = others[-1][0] - first[0]
    places = [(light - first[0]) / span for light, _, _ in others]
    for at in range(len(others) - 2, -1, -1):
        places[at] = min(places[at], places[at + 1] - APART)
    places, others = [0.0, *places], [first, *others]
    steps = []
    for step in range(256):
        at = step / 255
        after = next(which for which in range(1, len(places)) if at <= places[which] or which == len(places) - 1)
        part = (at - places[after - 1]) / (places[after] - places[after - 1])
        steps.append((first[0] + at * span, *(others[after - 1][which] + part * (others[after][which] - others[after - 1][which]) for which in (1, 2))))
    return steps


# OKLab, by Björn Ottosson (bottosson.github.io/posts/oklab)

def _lab(colour: QColor) -> Lab:
    red, green, blue = (part / 12.92 if part <= .04045 else ((part + .055) / 1.055) ** 2.4 for part in (colour.redF(), colour.greenF(), colour.blueF()))
    long = (.4122214708 * red + .5363325363 * green + .0514459929 * blue) ** (1 / 3)
    middle = (.2119034982 * red + .6806995451 * green + .1073969566 * blue) ** (1 / 3)
    short = (.0883024619 * red + .2817188376 * green + .6299787005 * blue) ** (1 / 3)
    return (.2104542553 * long + .7936177850 * middle - .0040720468 * short, 1.9779984951 * long - 2.4285922050 * middle + .4505937099 * short,
            .0259040371 * long + .7827717662 * middle - .8086757660 * short)


def _rgb(colour: Lab) -> Tuple[int, int, int]:
    """The nearest colour that a screen has: just as light, and less colourful if it must be."""
    light, a, b = colour
    low, high = 0.0, 1.0
    for _ in range(12):
        middle = 1.0 if high == 1.0 and low == 0.0 else (low + high) / 2
        found = _linear(light, middle * a, middle * b)
        if all(-.0005 <= part <= 1.0005 for part in found):
            low = middle
            if middle == 1.0:
                break
        else:
            high = middle if middle < 1.0 else .999
    found = _linear(light, low * a, low * b)
    return tuple(round(255 * (12.92 * part if part <= .0031308 else 1.055 * part ** (1 / 2.4) - .055)) for part in (min(max(each, 0.0), 1.0) for each in found))


def _linear(light: float, a: float, b: float) -> Tuple[float, float, float]:
    long, middle, short = (light + .3963377774 * a + .2158037573 * b) ** 3, (light - .1055613458 * a - .0638541728 * b) ** 3, (light - .0894841775 * a - 1.2914855480 * b) ** 3
    return (4.0767416621 * long - 3.3077115913 * middle + .2309699292 * short, -1.2684380046 * long + 2.6097574011 * middle - .3413193965 * short,
            -.0041960863 * long - .7034186147 * middle + 1.7076147010 * short)


# Type

@lru_cache(maxsize=None)
def _family(name: str) -> str:
    families = QFontDatabase.applicationFontFamilies(QFontDatabase.addApplicationFont(str(FONTS / f"{name}.ttf")))
    return families[0] if families else ""


def _font(name: str, px: float) -> QFont:
    font = QFont(_family(name))
    font.setPixelSize(max(1, round(px)))
    font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
    font.setStyleStrategy(QFont.StyleStrategy.NoSubpixelAntialias)
    return font


def label(px: float) -> QFont:
    font = _font("label", px)
    font.setFeature(QFont.Tag("tnum"), 1)  # numbers beside a grid
    return font


def reading(px: float) -> QFont:
    return _font("reading", px)
