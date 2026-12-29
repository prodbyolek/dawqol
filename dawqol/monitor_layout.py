"""Where Audio Monitor's windows are, and how the meters share them. All of it is numbers: nothing here opens a window.

`data` is what follows the account (which meters, docked or not), `place` what belongs to this computer (screens, sizes, shares). Both
come from the page or from a file, so whatever can't be right counts as not said, and what nobody here knows stays in them.

A Spot is one window. Its pixels are Qt's own (at 150 % each of them is 1.5 real ones) and count from its screen's upper left corner."""

from __future__ import annotations

import copy
import hashlib
import math
from dataclasses import dataclass, field, replace
from fractions import Fraction
from typing import Dict, List, NamedTuple, Sequence, Tuple

from .meters import LIST, METERS

BAR = ("spectrogram", "waveform", "loudness", "stereo", "vu", "scope", "spectrum")
SMALLEST, TALLEST_BAR = 64, 400
FINEST = 10000  # the biggest share that a meter can have
SHARE, LEAST = ({meter["key"]: meter[what] for meter in LIST["meters"]} for what in ("share", "least"))
WINDOWS = {  # x, y, w, h, when nothing else was said
    "free": (200, 200, 1200, 160), "grid": (200, 200, 720, 480), "popout": (200, 200, 260, 160)}
APART = 40  # px between two windows that nobody has put anywhere yet
CROSS = {"across": 500, "down": 500}  # where the lines of 2 x 2 meet, in thousandths
NEAR, EDGE, CORNER = 4, 5, 14  # px: how close the pointer has to be to a border, to a window's edge and to its corner


@dataclass(frozen=True)
class Screen:
    id: str
    name: str
    x: int
    y: int
    width: int
    height: int
    main: bool
    scale: float = 1.0  # 1.5 at 150 %
    refresh: float = 60.0  # pictures a second


@dataclass(frozen=True)
class Spot:
    key: str  # "main", or the meter that's popped out
    kind: str  # "docked", "free", "grid" or "popout"
    screen: Screen
    x: int
    y: int
    w: int
    h: int
    edge: str  # "top" or "bottom", where it's docked
    ghost: bool
    meters: Tuple[str, ...]
    shares: Dict[str, int] = field(default_factory=dict, hash=False)


def screens(app) -> List[Screen]:
    """The screens of a QGuiApplication. One without a name, like many laptops' own, counts from the left: Qt gives Windows'
    number for it as its name, and that changes."""
    found = app.screens()
    names = ["" if each.name().startswith("\\\\.\\") else each.name() for each in found]
    ids = screen_ids([(name, each.serialNumber(), each.geometry().x()) for name, each in zip(names, found)])
    order = sorted(range(len(found)), key=lambda at: found[at].geometry().x())
    return [Screen(ids[at], names[at] or f"Screen {order.index(at) + 1}", *each.geometry().getRect(), each == app.primaryScreen(), each.devicePixelRatio(), each.refreshRate())
            for at, each in enumerate(found)]


def screen_ids(found: Sequence[Tuple[str, str, int]]) -> List[str]:
    """What each screen is called in `place`, from its name, its serial number and its x. Two that are the same count from the left.
    The website keeps these, so instead of the serial number there's only the beginning of its sum."""
    ids, seen = [""] * len(found), {}
    for at in sorted(range(len(found)), key=lambda at: found[at][2]):
        called, serial, _ = found[at]
        name = f"{called}|{hashlib.sha256(serial.encode()).hexdigest()[:8] if serial else ''}"
        seen[name] = seen.get(name, 0) + 1
        ids[at] = f"{name}#{seen[name]}" if seen[name] > 1 else name
    return ids


def _inside(what, *names) -> dict:
    """What's under these names, one in the other. Nothing where there's none."""
    for name in names:
        what = what.get(name) if isinstance(what, dict) else None
    return what if isinstance(what, dict) else {}


def _whole(given, low: int, high: int, default: int) -> int:
    if isinstance(given, bool) or not isinstance(given, (int, float)) or not math.isfinite(given):
        return default
    return int(min(max(given, low), high))


def chosen(data: dict, daw: str) -> Tuple[str, dict]:
    """The layout for this DAW, and whether it's its own ("fl", "live") or the one for "both"."""
    own = _inside(data, "layouts", daw)
    return (daw, own) if own else ("both", _inside(data, "layouts", "both"))


def spots(data: dict, place: dict, daw: str, there: Sequence[Screen]) -> List[Spot]:
    """Every window as it should be now, whole on a screen that's there."""
    if not there:
        return []
    which, layout = chosen(data, daw)
    first = next((screen for screen in there if screen.main), there[0])

    def told(*names: str) -> dict:
        """What's known of a window's place. A DAW's own layout is where the one for both is, in everything that nobody changed for it."""
        return {**_inside(place, "both", *names), **_inside(place, which, *names)}

    def at(said: dict) -> Screen:
        return next((screen for screen in there if screen.id == said.get("screen")), first)

    def window(key: str, kind: str, said: dict, ghost: bool, meters: Sequence[str], further: int = 0) -> Spot:
        screen, (x, y, w, h) = at(said), WINDOWS[kind]
        w = min(_whole(said.get("w"), SMALLEST, 8000, w), screen.width)
        h = min(_whole(said.get("h"), SMALLEST, 8000, h), screen.height)
        x = min(_whole(said.get("x"), 0, 20000, x + further), screen.width - w)
        y = min(_whole(said.get("y"), 0, 20000, y + further), screen.height - h)
        return Spot(key, kind, screen, x, y, w, h, "", ghost, tuple(meters), _inside(said, "shares"))

    found, main = [], _inside(layout, "main")
    listed = main.get("meters")
    meters = [meter for meter in dict.fromkeys(each for each in (listed if isinstance(listed, list) else BAR) if isinstance(each, str)) if meter in METERS]
    kind = main.get("kind") if main.get("kind") in ("free", "grid") else "docked"
    said, ghost = told(kind), main.get("ghost") is True
    if meters and kind == "docked":
        screen, edge = at(said), "bottom" if said.get("edge") == "bottom" else "top"
        height = min(_whole(said.get("height"), SMALLEST, TALLEST_BAR, 128), screen.height)
        found.append(Spot("main", kind, screen, 0, screen.height - height if edge == "bottom" else 0, screen.width, height, edge, ghost, tuple(meters), _inside(said, "shares")))
    elif meters:
        found.append(window("main", kind, said, ghost, meters))
    listed, new, taken = layout.get("popouts"), 0, set(meters)
    for each in listed if isinstance(listed, list) else []:
        meter = each.get("meter") if isinstance(each, dict) else None
        if not isinstance(meter, str) or meter not in METERS or meter in taken:
            continue
        said = told("popouts", meter)
        found.append(window(meter, "popout", said, each.get("ghost") is True, [meter], 0 if said else new * APART))
        new += not said
        taken.add(meter)
    return found


def _parts(spot: Spot) -> List[int]:
    return [_whole(spot.shares.get(meter), 1, FINEST, SHARE[meter]) for meter in spot.meters]


def _widths(spot: Spot, width: int, scale: float) -> List[Fraction]:
    """How wide each meter of a strip is. Each gets its share, but at least what it needs, as long as there's enough for all."""
    least = [math.ceil(LEAST[meter] * scale) for meter in spot.meters]
    if sum(least) >= width:
        return [Fraction(each * width, sum(least)) for each in least]
    parts = _parts(spot)
    tight: Dict[int, int] = {}
    while True:
        left, all_parts = width - sum(tight.values()), sum(part for i, part in enumerate(parts) if i not in tight)
        more = {i: least[i] for i, part in enumerate(parts) if i not in tight and part * left < least[i] * all_parts}
        if not more:
            return [Fraction(tight[i]) if i in tight else Fraction(part * left, all_parts) for i, part in enumerate(parts)]
        tight.update(more)


def _cross(spot: Spot, name: str, length: int) -> int:
    return length * _whole(spot.shares.get(name), 100, 900, CROSS[name]) // 1000


def cells(spot: Spot, width: int, height: int, scale: float = 1.0) -> List[Tuple[str, int, int, int, int]]:
    """Each meter with its x, y, width and height in a window that's this big in real pixels. Together they fill it."""
    if spot.kind != "grid":
        ends, end = [0], Fraction(0)
        for each in _widths(spot, width, scale):
            end += each
            ends.append(math.floor(end + Fraction(1, 2)))
        return [(meter, start, 0, end - start, height) for meter, start, end in zip(spot.meters, ends, ends[1:])]
    shown, x, y = spot.meters[:4], _cross(spot, "across", width), _cross(spot, "down", height)
    corners = {1: [(0, 0, width, height)], 2: [(0, 0, x, height), (x, 0, width - x, height)],
               3: [(0, 0, x, y), (x, 0, width - x, y), (0, y, width, height - y)],
               4: [(0, 0, x, y), (x, 0, width - x, y), (0, y, x, height - y), (x, y, width - x, height - y)]}
    return [(meter, *corner) for meter, corner in zip(shown, corners[len(shown)])]


def border(spot: Spot, length: int, index: int, to: int, scale: float = 1.0) -> Dict[str, int]:
    """The shares after somebody pulled a border to `to`, in a window that's this long in that direction. In a strip, border 0 is the
    one after the first meter, and only the two beside it change. In 2 x 2, border 0 goes up and down, and 1 across."""
    if spot.kind == "grid":
        name = "down" if index else "across"
        return {**spot.shares, name: min(max(round(1000 * to / length), 100), 900)}
    widths, least = _widths(spot, length, scale), [math.ceil(LEAST[meter] * scale) for meter in spot.meters]
    if sum(least) >= length:
        return dict(spot.shares)
    parts = _parts(spot)
    fits = all(part * length == wide * sum(parts) for part, wide in zip(parts, widths))  # else one is as small as it may get, and the others pay for it
    finer = max(1, FINEST // max(*parts, parts[index] + parts[index + 1]))  # so that it doesn't move in steps of several pixels
    parts = [part * finer for part in parts]
    both, pair = widths[index] + widths[index + 1], parts[index] + parts[index + 1]
    widths[index] = min(max(Fraction(to) - sum(widths[:index]), least[index]), both - least[index + 1])
    widths[index + 1] = both - widths[index]
    parts[index] = min(max(round(pair * widths[index] / both), 1), pair - 1)
    parts[index + 1] = pair - parts[index]
    if not fits or max(parts) > FINEST:  # then all of them say from now on what's to be seen
        parts = [max(1, round(FINEST * wide / max(widths))) for wide in widths]
    return {**spot.shares, **dict(zip(spot.meters, parts))}


class Grip(NamedTuple):
    """What somebody gets hold of: a "border" (which one, as in border()), the window's "size" (at which sides: l, r, t, b), or neither."""

    what: str = ""
    border: int = 0
    sides: str = ""


def grip(spot: Spot, width: int, height: int, x: int, y: int, scale: float = 1.0) -> Grip:
    """At this place in a window that's this big, all in real pixels."""
    away = {"l": x, "r": width - 1 - x, "t": y, "b": height - 1 - y}
    if spot.kind == "docked":  # the others are the screen's
        away = {side: far for side, far in away.items() if side == ("b" if spot.edge == "top" else "t")}
    if min(away.values()) < EDGE * scale:
        return Grip("size", sides="".join(side for side, far in away.items() if far < CORNER * scale))
    found, near = cells(spot, width, height, scale), NEAR * scale
    if spot.kind != "grid":
        if sum(math.ceil(LEAST[meter] * scale) for meter in spot.meters) < width:
            for index, (_, left, *_) in enumerate(found[1:]):
                if abs(x - left) <= near:
                    return Grip("border", index)
    elif found:
        _, _, _, across, down = found[0]
        if len(found) > 1 and abs(x - across) <= near and (len(found) != 3 or y < down):  # with three, the last one has the lower half to itself
            return Grip("border", 0)
        if len(found) > 2 and abs(y - down) <= near:
            return Grip("border", 1)
    return Grip()


def sized(spot: Spot, sides: str, right: int, down: int) -> Spot:
    """The window after somebody pulled these sides so many px to the right and down. The others stay, and it stays on its screen."""
    screen, left, top, end, foot = spot.screen, spot.x, spot.y, spot.x + spot.w, spot.y + spot.h
    tallest = TALLEST_BAR if spot.kind == "docked" else screen.height
    if "l" in sides:
        left = min(max(left + right, 0), end - SMALLEST)
    if "r" in sides:
        end = max(min(end + right, screen.width), left + SMALLEST)
    if "t" in sides:
        top = min(max(top + down, 0, foot - tallest), foot - SMALLEST)
    if "b" in sides:
        foot = max(min(foot + down, screen.height, top + tallest), top + SMALLEST)
    return replace(spot, x=left, y=top, w=end - left, h=foot - top)


def shifted(spot: Spot, screen: Screen, x: int, y: int) -> Spot:
    """The window with its corner there, but whole on that screen."""
    w, h = min(spot.w, screen.width), min(spot.h, screen.height)
    return replace(spot, screen=screen, x=min(max(x, 0), screen.width - w), y=min(max(y, 0), screen.height - h), w=w, h=h)


def at_edge(spot: Spot, screen: Screen, edge: str) -> Spot:
    """The bar at the "top" or "bottom" of that screen."""
    h = min(spot.h, screen.height)
    return replace(spot, screen=screen, edge=edge, x=0, y=screen.height - h if edge == "bottom" else 0, w=screen.width, h=h)


def merged(was: dict, ours: dict, theirs: dict) -> dict:
    """Two have changed a place at once: theirs, with what's different between `was` and ours on top. The page does it like this, too (words.js)."""
    both = dict(theirs)
    for name in {**was, **ours}:
        if name not in ours:
            both.pop(name, None)
        elif name not in was or was[name] != ours[name]:
            deeper = isinstance(ours[name], dict) and isinstance(theirs.get(name), dict)
            both[name] = merged(was[name] if isinstance(was.get(name), dict) else {}, ours[name], theirs[name]) if deeper else ours[name]
    return both


def placed(place: dict, which: str, before: Spot, after: Spot) -> dict:
    """`place` after somebody pulled at this window of the layout `which`. Only what they changed is written down: a window that shows here
    because its own screen isn't there goes back to that one, unless it was moved."""
    place = copy.deepcopy(place) if isinstance(place, dict) else {}
    at = place
    for name in (which, "popouts", before.key) if before.kind == "popout" else (which, before.kind):
        if not isinstance(at.get(name), dict):
            at[name] = {}
        at = at[name]
    if before.kind == "docked":
        if (before.screen.id, before.edge) != (after.screen.id, after.edge):
            at["screen"], at["edge"] = after.screen.id, after.edge
        if before.h != after.h:
            at["height"] = after.h
    else:
        if (before.screen.id, before.x, before.y) != (after.screen.id, after.x, after.y):
            at["screen"], at["x"], at["y"] = after.screen.id, after.x, after.y
        for name in ("w", "h"):
            if getattr(before, name) != getattr(after, name):
                at[name] = getattr(after, name)
    if before.shares != after.shares:
        at["shares"] = dict(after.shares)
    return place
